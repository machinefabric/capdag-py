"""Unified Fabric Registry — caps, media defs, aliases and dims.

Replaces the previous split between `cap.registry.FabricRegistry` (cap
definitions) and `media.registry.FabricRegistry` (media defs). Holds
one HTTP client, one disk cache folder, an in-memory dict per domain, and
the fabric's file types: which media definitions a file extension names
(:meth:`FabricRegistry.file_media_for_extension`), loaded from the whole
pinned manifest when a file's type is first asked.

On disk, under the folder of the manifest version the registry is pinned at
(``<os cache>/capdag/<charter slug>/v<N>/``), each definition is at
``<kind>/<sha256>/<defver>.json``, beside ``manifest.json``. Entries are
replaced whole and a corrupt one is an error naming its file: see
:mod:`capdag.fabric.cache`.

Atomic cap fetch: a cap is only cached after every media URN it
references has also been successfully fetched. If any referenced media
URN cannot be resolved, the cap is NOT cached, NOT persisted to disk,
and the caller sees the error.

A cap or media def is likewise cached only once every dim it names
(`dims`) is cached, at the version the manifest pins, with the value it
names. So a reader holding a cached definition can always read the
documentation of the dims it was built from (`get_cached_dim`).
"""

import asyncio
import functools
import errno
import hashlib
import json
from http import HTTPStatus
import logging
import os
import re
import shutil
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

try:
    import httpx
    HTTPX_AVAILABLE = True
except ImportError:
    HTTPX_AVAILABLE = False

from capdag.bifaci.charter import (
    CHARTER_FORMAT,
    Charter,
    CharterError,
    CharterFetchError,
    RegistryKind,
    fetch_charter,
    store_charter,
    stored_charter_for,
)
from capdag.cap.definition import Cap
from capdag.cap.validation import ValidationError as CapDefinitionError, validate_cap_definition
from capdag.fabric import cache
from capdag.fabric.dim import (
    DimError,
    DimRef,
    StoredDim,
    check_dim_refs,
    dim_refs_from_list,
    is_dim_name,
)
from capdag.urn.cap_urn import CapUrn
from capdag.urn.media_urn import MediaUrn


#: The anchor of MachineFabric's production fabric, used when nothing names
#: another. Only the anchor: where its objects are is read from its charter.
DEFAULT_FABRIC_ANCHOR = "https://fabric.capdag.com"

_log = logging.getLogger(__name__)


# =============================================================================
# Errors
# =============================================================================



def _in_structural_order(defs: List["StoredMediaDef"]) -> List["StoredMediaDef"]:
    """An extension's file media definitions in the structural order of their
    URNs (``MediaUrn.structural_cmp``), each kept once up to equivalence: the
    order a file's candidates are judged in, so which of two equally specific
    types a host that cannot ask takes is decided by what their URNs say, never
    by how they are spelled. A definition whose URN does not parse is a
    ParseError naming it."""
    parsed: List[Tuple[MediaUrn, "StoredMediaDef"]] = []
    for definition in defs:
        try:
            parsed.append((MediaUrn.from_string(definition.urn), definition))
        except Exception as e:
            raise ParseError(
                f"the media definition '{definition.urn}' is not a media URN: {e}"
            ) from e
    parsed.sort(key=functools.cmp_to_key(lambda a, b: a[0].structural_cmp(b[0])))
    kept: List[Tuple[MediaUrn, "StoredMediaDef"]] = []
    for urn, definition in parsed:
        if not (kept and kept[-1][0].is_equivalent(urn)):
            kept.append((urn, definition))
    return [definition for _, definition in kept]

class FabricRegistryError(Exception):
    """Base exception for fabric registry errors."""


class HttpError(FabricRegistryError):
    """HTTP request error."""


class NetworkBlockedError(FabricRegistryError):
    """Network access was explicitly blocked by offline mode."""


class NotFoundError(FabricRegistryError):
    """The registry's answer is that it does not hold the definition: the
    pinned manifest does not name it, or the registry answered 404 (or 410)
    for it. Nothing else is reported as a missing definition."""


#: Why a fetch from the registry brought back no body: the registry answered
#: with a status that is neither a success nor an answer that the object is
#: absent (404, 410).
FETCH_CAUSE_STATUS = "status"
#: The registry did not answer before the HTTP client's timeout.
FETCH_CAUSE_TIMED_OUT = "timed_out"
#: The request could not be made or its answer could not be read: the
#: connection was refused or broke off.
FETCH_CAUSE_TRANSPORT = "transport"


@dataclass(frozen=True)
class FetchCause:
    """Why a fetch from the registry brought back no body: ``kind`` is one of
    the ``FETCH_CAUSE_*`` values, with the HTTP ``status`` for a status and
    the ``detail`` of what happened on the connection for a transport
    failure."""

    kind: str
    status: Optional[int] = None
    detail: Optional[str] = None


class FetchFailedError(FabricRegistryError):
    """A fetch from the registry brought back no body: the registry refused
    it, or did not answer. The definition may well exist; what is known is
    only that this fetch failed, and the failure says what was fetched, from
    where, for which fabric manifest, and why."""

    def __init__(self, what: str, url: str, manifest_version: int, cause: FetchCause):
        self.what = what
        self.url = url
        self.manifest_version = manifest_version
        self.cause = cause
        super().__init__(self._describe())

    def _describe(self) -> str:
        what, url, version, cause = self.what, self.url, self.manifest_version, self.cause
        if cause.kind == FETCH_CAUSE_STATUS:
            try:
                reason = " " + HTTPStatus(cause.status).phrase
            except ValueError:
                reason = ""
            return (
                f"the registry refused the fetch of {what} for fabric manifest v{version}: "
                f"HTTP {cause.status}{reason} from {url}"
            )
        if cause.kind == FETCH_CAUSE_TIMED_OUT:
            return (
                f"the registry did not answer the fetch of {what} for fabric manifest "
                f"v{version}: the request to {url} timed out"
            )
        if cause.kind == FETCH_CAUSE_TRANSPORT:
            return (
                f"the fetch of {what} for fabric manifest v{version} from {url} failed: "
                f"{cause.detail}"
            )
        raise ValueError(f"unknown fetch cause kind {cause.kind!r}")


class PendingError(FabricRegistryError):
    """The pinned manifest names the definition, it is not in memory, and it
    has not been fetched: it is not at hand yet. Only a synchronous lookup,
    which never touches the network, says this."""


class ParseError(FabricRegistryError):
    """Failed to parse registry response."""


class FabricCharterError(FabricRegistryError):
    """The registry's charter could not be had, or was refused. Nothing the
    registry serves is used without it."""


class CacheError(FabricRegistryError):
    """Cache operation error."""


class ValidationError(FabricRegistryError):
    """Validation error."""


def checked_cap_definition(body: bytes, normalized_urn: str, defver: int) -> Cap:
    """Read a definition a registry served for the cap ``normalized_urn`` at
    ``defver``, check it is that cap at that version, and hold it to the
    definition rules (RULE1-RULE22) before it is cached or returned: a
    definition is held to them by the side that receives it as well as the
    side that sends it. One that does not parse, or is another cap or another
    version, is a ParseError; one that breaks a rule is a ValidationError
    naming the cap and the rule."""
    try:
        cap = Cap.from_dict(json.loads(body))
    except (ValueError, KeyError, TypeError) as e:
        raise ParseError(f"Failed to parse registry response for cap '{normalized_urn}': {e}")
    if normalize_cap_urn(cap.urn_string()) != normalized_urn:
        raise ParseError(
            f"cap object URN '{cap.urn_string()}' does not match requested URN '{normalized_urn}'"
        )
    if cap.version != defver:
        raise ParseError(
            f"cap '{normalized_urn}' object reports version {cap.version} but manifest pins defver {defver}"
        )
    try:
        validate_cap_definition(cap)
    except CapDefinitionError as e:
        raise ValidationError(
            f"the registry's definition of cap '{normalized_urn}' breaks a definition rule: {e}"
        )
    return cap


def checked_media_def(body: bytes, normalized_urn: str, defver: int) -> "StoredMediaDef":
    """Read a media definition a registry served for the media URN
    ``normalized_urn`` at ``defver`` and check it is that definition at that
    version: one that does not parse, or is another definition or another
    version, is a ParseError."""
    try:
        spec = StoredMediaDef.from_dict(json.loads(body))
    except (ValueError, KeyError, TypeError) as e:
        raise ParseError(f"Failed to parse registry response for media '{normalized_urn}': {e}")
    if normalize_media_urn(spec.urn) != normalized_urn:
        raise ParseError(
            f"media def object URN '{spec.urn}' does not match requested URN '{normalized_urn}'"
        )
    if spec.version != defver:
        raise ParseError(
            f"media def '{normalized_urn}' object reports version {spec.version} but manifest pins defver {defver}"
        )
    return spec


def check_manifest_defvers(manifest: "Manifest") -> None:
    """Refuse a manifest that pins a cap, media def, alias or dim at defver 0:
    every definition a registry serves is at version 1 or later, so a 0 names
    nothing a reader could fetch."""
    for pins in (manifest.caps, manifest.media, manifest.aliases, manifest.dims):
        for name, defver in pins.items():
            if defver == 0:
                raise ParseError(
                    f"manifest v{manifest.version} pins '{name}' at 0, which is no definition version"
                )


class FileTypesError(FabricRegistryError):
    """The fabric's file media types could not be told: a manifest entry
    that is no media URN, or file media definitions that could not all be
    loaded. The message names each."""


class CapsError(FabricRegistryError):
    """The caps the pinned manifest names could not all be loaded. The
    message names each one and why."""


# =============================================================================
# URN normalization
# =============================================================================


def normalize_cap_urn(urn: str) -> str:
    """Normalize a Cap URN to its canonical string form.

    A URN that fails to parse is malformed; this raises ``ParseError``
    rather than passing the raw string through. Swallowing the parse
    error here lets the lookup proceed and the failure resurfaces
    downstream as a misleading "not part of manifest" instead of the
    truth ("malformed cap URN: <parse error>"). The error is a normal,
    catchable ``FabricRegistryError`` — callers handle it gracefully
    (propagate on resolution paths, log + degrade on cache lookups and
    hydration); it must never escape uncaught and crash the app.
    """
    try:
        return CapUrn.from_string(urn).to_string()
    except Exception as e:
        raise ParseError(f"malformed cap URN '{urn}': {e}")


def normalize_media_urn(urn: str) -> str:
    """The key the registry holds a media definition under: the canonical
    string of the URN's ``reference_base``. A published definition writes no
    tag that lets its key be absent, so it is its own key. A reference's base
    is what its shapes are cut from, not a definition: a reference is looked
    up by each shape of its base (``splits``), each its own key, and a base
    naming a set of values (``media:enc=utf8;text=prose|pip-requirements``)
    is the key of no definition.

    A URN that fails to parse is malformed; this raises ``ParseError``
    rather than passing the raw string through (see
    :func:`normalize_cap_urn` for the rationale). The error is a normal,
    catchable ``FabricRegistryError`` that callers handle gracefully; it
    must never escape uncaught and crash the app.
    """
    try:
        return MediaUrn.from_string(urn).reference_base().to_string()
    except Exception as e:
        raise ParseError(f"malformed media URN '{urn}': {e}")


# =============================================================================
# Cache entries
# =============================================================================


@dataclass
class CacheEntry:
    """On-disk cache entry for a Cap definition."""

    definition: Cap

    def to_dict(self) -> Dict:
        return {"definition": self.definition.to_dict()}

    @classmethod
    def from_dict(cls, data: Dict) -> "CacheEntry":
        return cls(definition=Cap.from_dict(data["definition"]))


class StoredMediaDef:
    """Stored media def format (matches registry API response)."""

    def __init__(
        self,
        urn: str,
        media_type: str,
        title: str,
        version: int = 0,
        profile_uri: Optional[str] = None,
        schema: Optional[Any] = None,
        description: Optional[str] = None,
        documentation: Optional[str] = None,
        validation: Optional[Dict] = None,
        metadata: Optional[Any] = None,
        extensions: Optional[List[str]] = None,
        dims: Optional[List[DimRef]] = None,
    ):
        self.urn = urn
        # Per-definition version. 0 ⇒ v0 (frozen flat-path); >= 1 ⇒ pinned at
        # media/<sha256-of-urn>/<version>.json and referenced by a manifest.
        self.version = version
        self.media_type = media_type
        self.title = title
        self.profile_uri = profile_uri
        self.schema = schema
        self.description = description
        self.documentation = documentation
        self.validation = validation
        self.metadata = metadata
        self.extensions = extensions or []
        # The dims this media def was built from (see ``MediaDef.dims``).
        self.dims: List[DimRef] = list(dims or [])

    def is_bookend(self) -> bool:
        """Whether a value of this media can begin or end a planned machine (a
        strand bookend): its definition lists a file extension, so it can be
        read from a file or saved as one. The one rule every planner graph
        marks its bookends by."""
        return bool(self.extensions)

    def to_dict(self) -> Dict:
        result: Dict[str, Any] = {
            "urn": self.urn,
            "media_type": self.media_type,
            "title": self.title,
        }
        if self.version != 0:
            result["version"] = self.version
        if self.profile_uri is not None:
            result["profile_uri"] = self.profile_uri
        if self.schema is not None:
            result["schema"] = self.schema
        if self.description is not None:
            result["description"] = self.description
        if self.documentation is not None:
            result["documentation"] = self.documentation
        if self.dims:
            result["dims"] = [r.to_dict() for r in self.dims]
        if self.validation is not None:
            result["validation"] = self.validation
        if self.metadata is not None:
            result["metadata"] = self.metadata
        if self.extensions:
            result["extensions"] = self.extensions
        return result

    @classmethod
    def from_dict(cls, data: Dict) -> "StoredMediaDef":
        return cls(
            dims=dim_refs_from_list(data.get("dims", []), f"media def '{data['urn']}'"),
            urn=data["urn"],
            media_type=data["media_type"],
            title=data["title"],
            version=int(data.get("version", 0)),
            profile_uri=data.get("profile_uri"),
            schema=data.get("schema"),
            description=data.get("description"),
            documentation=data.get("documentation"),
            validation=data.get("validation"),
            metadata=data.get("metadata"),
            extensions=data.get("extensions", []),
        )


class MediaCacheEntry:
    """On-disk cache entry for a media def."""

    def __init__(self, spec: StoredMediaDef):
        self.spec = spec

    def to_dict(self) -> Dict:
        return {"spec": self.spec.to_dict()}

    @classmethod
    def from_dict(cls, data: Dict) -> "MediaCacheEntry":
        return cls(spec=StoredMediaDef.from_dict(data["spec"]))


# =============================================================================
# Aliases
# =============================================================================


# Alias target kinds. An alias resolves to exactly one cap or media URN.
ALIAS_TARGET_CAP = "cap"
ALIAS_TARGET_MEDIA = "media"

_ALIAS_NAME_RE = re.compile(r"^[a-z0-9._-]+$")


def token_is_urn(token: str) -> bool:
    """A contiguous token "looks like a URN" iff it contains a colon. Every
    tagged URN has the shape ``prefix:...``; the presence of ':' is the
    unambiguous discriminator between a URN and an alias name."""
    return ":" in token


def is_alias_token(token: str) -> bool:
    """Complement of :func:`token_is_urn` — a colon-free token is an alias
    candidate (still subject to :func:`normalize_alias_name` validation)."""
    return not token_is_urn(token)


#: The Unicode White_Space code points (Rust's ``char::is_whitespace``): the
#: set every capdag implementation refuses in an alias name. ``str.isspace``
#: differs from it (it holds U+001C-U+001F).
_WHITE_SPACE = frozenset(
    [0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x20, 0x85, 0xA0, 0x1680]
    + list(range(0x2000, 0x200B))
    + [0x2028, 0x2029, 0x202F, 0x205F, 0x3000]
)


def normalize_alias_name(name: str) -> str:
    """Normalize and validate an alias name. Requires it to be non-empty,
    contain no ':' (so it can never look like a tagged URN) and no Unicode
    White_Space, then lowercases ``A``-``Z`` (and no other character: Unicode
    case mapping would turn a non-ASCII letter such as KELVIN SIGN into an
    ASCII one) and requires it to match ``[a-z0-9._-]+``. Returns the
    canonical lowercased name or raises ``ValueError`` — no lenient path.
    """
    if not name:
        raise ValueError("alias name is empty")
    if ":" in name:
        raise ValueError(
            f"alias name '{name}' contains ':' — aliases must never look like a tagged URN"
        )
    if any(ord(ch) in _WHITE_SPACE for ch in name):
        raise ValueError(f"alias name '{name}' contains whitespace")
    lowered = "".join(chr(ord(ch) + 32) if "A" <= ch <= "Z" else ch for ch in name)
    if not _ALIAS_NAME_RE.match(lowered):
        raise ValueError(
            f"alias name '{name}' contains invalid characters; "
            f"allowed: lowercase letters, digits, '.', '_', '-'"
        )
    return lowered


def select_display_alias(names: Iterable[str]) -> Optional[str]:
    """Pick the display alias from a set of alias names that all target the
    same URN: the SHORTEST name, ties broken alphabetically. Returns ``None``
    for an empty set.

    The ordering is total and deterministic: ``(len, name)`` lexicographic. So
    ``png`` beats ``png-image`` (shorter), and between equal-length ``a16`` /
    ``a09`` the alphabetical-smaller ``a09`` wins. Stable across processes for a
    given alias set, which is what makes aliased UI/notation reproducible.
    """
    best: Optional[str] = None
    for name in names:
        if best is None or (len(name), name) < (len(best), best):
            best = name
    return best


def classify_alias_target(target: str) -> Optional[str]:
    """Classify an alias target URN by prefix. Returns ALIAS_TARGET_CAP,
    ALIAS_TARGET_MEDIA, or None (not a cap/media URN)."""
    try:
        CapUrn.from_string(target)
        return ALIAS_TARGET_CAP
    except Exception:
        pass
    try:
        MediaUrn.from_string(target)
        return ALIAS_TARGET_MEDIA
    except Exception:
        pass
    return None


class StoredAlias:
    """Stored alias definition. Mirrors ``fabric/alias.schema.json`` on the
    wire and is the body cached at ``aliases/<sha256-of-name>/<defver>.json``.
    """

    def __init__(self, name: str, target: str, version: int):
        self.name = name
        self.target = target
        self.version = version

    def to_dict(self) -> Dict:
        return {"name": self.name, "target": self.target, "version": self.version}

    @classmethod
    def from_dict(cls, data: Dict) -> "StoredAlias":
        return cls(
            name=data["name"],
            target=data["target"],
            version=data["version"],
        )

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, StoredAlias)
            and self.name == other.name
            and self.target == other.target
            and self.version == other.version
        )


class AliasCacheEntry:
    """On-disk cache entry for an alias."""

    def __init__(self, alias: StoredAlias):
        self.alias = alias

    def to_dict(self) -> Dict:
        return {"alias": self.alias.to_dict()}

    @classmethod
    def from_dict(cls, data: Dict) -> "AliasCacheEntry":
        return cls(alias=StoredAlias.from_dict(data["alias"]))


# =============================================================================
# Dims
# =============================================================================


class DimCacheEntry:
    """On-disk cache entry for a dim."""

    def __init__(self, dim: StoredDim):
        self.dim = dim

    def to_dict(self) -> Dict:
        return {"dim": self.dim.to_dict()}

    @classmethod
    def from_dict(cls, data: Dict) -> "DimCacheEntry":
        return cls(dim=StoredDim.from_dict(data["dim"]))


# =============================================================================
# Manifest (registry snapshot)
# =============================================================================


@dataclass
class Manifest:
    """A versioned registry snapshot. Mirrors ``fabric/manifest.schema.json``
    on the wire. v0 (the implicit pre-versioning state) has no manifest
    object; manifests at version >= 1 name every cap URN, media URN, alias
    name and dim name in the snapshot paired with its per-definition
    version.

    ``dims`` maps a dim name to its per-definition version; the body (the
    dim's title, documentation and values) lives at
    ``dims/<sha256-of-name>/<defver>.json``. Every dim a cap or media def of
    the snapshot names is there. Required on the wire: a manifest without it
    is not one this library reads."""

    version: int
    previous: int
    caps: Dict[str, int] = field(default_factory=dict)
    media: Dict[str, int] = field(default_factory=dict)
    aliases: Dict[str, int] = field(default_factory=dict)
    dims: Dict[str, int] = field(default_factory=dict)

    @classmethod
    def empty(cls, version: int) -> "Manifest":
        return cls(version=version, previous=max(0, version - 1))

    def to_dict(self) -> Dict:
        return {
            "version": self.version,
            "previous": self.previous,
            "caps": dict(self.caps),
            "media": dict(self.media),
            "aliases": dict(self.aliases),
            "dims": dict(self.dims),
        }

    @classmethod
    def from_dict(cls, data: Dict) -> "Manifest":
        if "dims" not in data:
            raise ValueError(
                f"manifest v{data.get('version')} is missing field `dims`: every manifest "
                f"this library reads names the dims of its snapshot"
            )
        dims = data["dims"]
        if not isinstance(dims, dict):
            raise ValueError(f"manifest field `dims` is not an object: {dims!r}")
        return cls(
            version=data["version"],
            previous=data["previous"],
            caps=dict(data.get("caps", {})),
            media=dict(data.get("media", {})),
            aliases=dict(data.get("aliases", {})),
            dims=dict(dims),
        )


# =============================================================================
# Configuration
# =============================================================================


class RegistryConfig:
    """What a fabric registry client is asked to use.

    The ANCHOR names the registry and is all a client is told; where its
    manifest and definitions are, and the folder its cache lives in, come from
    the registry's charter (:class:`FabricLocations`). Sources, in priority
    order: the constructor argument or :meth:`with_anchor`, then
    ``CDG_FABRIC_REGISTRY_URL``, then MachineFabric's production fabric.
    """

    def __init__(self, anchor: Optional[str] = None):
        if anchor is None:
            anchor = os.getenv("CDG_FABRIC_REGISTRY_URL") or DEFAULT_FABRIC_ANCHOR
        self.anchor = anchor

    def with_anchor(self, anchor: str) -> "RegistryConfig":
        self.anchor = anchor
        return self


class FabricLocations:
    """Where a fabric registry's objects are, as its charter states them.

    Built once from a charter whose shape check guarantees each template uses
    exactly the placeholders filled here — so filling one cannot fail, and
    nothing in the client composes a fabric URL any other way."""

    def __init__(self, manifest: str, definition: str):
        self._manifest = manifest
        self._definition = definition

    @classmethod
    def from_charter(cls, charter: Charter) -> "FabricLocations":
        if charter.kind is not RegistryKind.FABRIC:
            raise FabricCharterError(
                f"{charter.anchor} is chartered as a {charter.kind.value} registry, not a fabric"
            )
        for name in ("manifest", "definition"):
            if name not in charter.locations:
                raise FabricCharterError(
                    f"the fabric charter of {charter.anchor} declares no '{name}' location"
                )
        return cls(charter.locations["manifest"], charter.locations["definition"])

    def manifest(self, version: int) -> str:
        """The URL of manifest ``version``."""
        return self._manifest.replace("{manifest_version}", str(version))

    def definition(self, kind: str, urn_hash: str, version: int) -> str:
        """The URL of one definition: ``kind`` is caps, media, aliases or dims."""
        return (
            self._definition.replace("{kind}", kind)
            .replace("{urn_hash}", urn_hash)
            .replace("{version}", str(version))
        )


def publisher_layout_charter(anchor: str) -> Charter:
    """The charter of a fabric published at ``anchor`` the way the publisher
    lays a fabric out (``fabric/src/fabric.js``). For a registry that is never
    fetched: the test constructors, and tests of where things are."""
    return Charter(
        format=CHARTER_FORMAT,
        anchor=anchor,
        kind=RegistryKind.FABRIC,
        slug="test-fabric",
        environment="prod",
        locations={
            "manifest": f"{anchor}/manifest/{{manifest_version}}.json",
            "latest": f"{anchor}/manifest/latest.json",
            "definition": f"{anchor}/{{kind}}/{{urn_hash}}/{{version}}.json",
        },
        issued_at=0,
        not_after=None,
    )


def _definition_url_and_cache_path(
    cache_dir: Path, locations: FabricLocations, kind: str, key: str, defver: int
) -> Tuple[str, Path]:
    """The URL of one definition at ``defver``, from the charter's
    ``definition`` location, and the cache file it is kept in. Used by both
    the fetch path and the on-disk cache-path resolver so the two never drift
    apart. ``key`` is what the kind hashes: the normalized URN for caps and
    media, the name for aliases and dims."""
    return (
        locations.definition(kind, cache.key_hash(key), defver),
        cache.entry_path(cache_dir, kind, key, defver),
    )


async def _resolve_charter(
    client: Optional["httpx.AsyncClient"], capdag_cache: Path, anchor: str
) -> Charter:
    """The charter of the fabric registry at ``anchor``.

    A fabric's contents carry no signature, so no content environment is
    expected of its charter: any chartered fabric can be resolved against,
    and what keeps one client's registries on one fabric is each cartridge
    registry's charter naming it.

    The stored one, when a folder under ``capdag_cache`` holds a charter for
    this anchor — so an offline client keeps its fabric. Else the charter is
    fetched from the anchor and stored in the folder its slug names. Mirrors
    Rust ``resolve_charter`` (which also verifies the signature; see
    ``bifaci/charter.py``)."""
    found = stored_charter_for(capdag_cache, anchor, RegistryKind.FABRIC)
    if found is not None:
        return found[1]
    if client is None:
        raise HttpError("httpx not available - cannot fetch the fabric charter")
    try:
        fetched = await fetch_charter(client, anchor, RegistryKind.FABRIC)
    except CharterFetchError as e:
        raise FabricCharterError(
            f"the fabric registry {anchor} has no charter this client can use: {e}"
        ) from e
    folder = capdag_cache / fetched.charter.slug
    try:
        store_charter(fetched, folder)
    except (OSError, CharterError) as e:
        raise CacheError(f"Failed to store the charter of {anchor} in {folder}: {e}") from e
    return fetched.charter


def checked_dim(body: bytes, name: str, defver: int) -> StoredDim:
    """A dim body as a registry served it, for the dim ``name`` at
    ``defver``: parsed (unknown fields refused), named and versioned as
    requested, and holding (:meth:`StoredDim.validate`). A body that does not
    parse, or names another dim or version, is a ParseError; one that does
    not hold is a ValidationError."""
    try:
        dim = StoredDim.from_dict(json.loads(body))
    except (ValueError, KeyError, TypeError) as e:
        raise ParseError(f"Failed to parse dim '{name}': {e}")
    if dim.name != name:
        raise ParseError(
            f"dim object name '{dim.name}' does not match requested name '{name}'"
        )
    if dim.version != defver:
        raise ParseError(
            f"dim '{dim.name}' object reports version {dim.version} but manifest pins defver {defver}"
        )
    try:
        dim.validate()
    except DimError as e:
        raise ValidationError(str(e))
    return dim


def _dims_resolve_in(dims: List[DimRef], cached: Dict[str, StoredDim]) -> bool:
    """Whether every dim ``dims`` names is in ``cached`` with the value it
    names."""
    for r in dims:
        dim = cached.get(r.dim)
        if dim is None or dim.value(r.value) is None:
            return False
    return True


def _retain_pinned(
    manifest: "Manifest",
    caps: Dict[str, Cap],
    specs: Dict[str, StoredMediaDef],
    aliases: Dict[str, StoredAlias],
    dims: Dict[str, StoredDim],
) -> None:
    """Keep, of what was loaded from the disk cache, only what the pinned
    manifest names at the version it names, and only definitions whose dims
    all survive with them.

    A definition whose dims did not survive is dropped here and fetched
    again, with its dims, when it is next asked for — so a cached definition
    always has its dims cached. The dicts are filtered in place."""

    def keep_only(d: Dict[str, Any], keep) -> None:
        for key in [k for k, v in d.items() if not keep(k, v)]:
            del d[key]

    keep_only(caps, lambda urn, cap: manifest.caps.get(urn, 0) == cap.version)
    keep_only(specs, lambda urn, spec: manifest.media.get(urn, 0) == spec.version)
    keep_only(aliases, lambda name, alias: manifest.aliases.get(name, 0) == alias.version)
    keep_only(dims, lambda name, dim: manifest.dims.get(name, 0) == dim.version)
    keep_only(caps, lambda _urn, cap: _dims_resolve_in(cap.dims, dims))
    keep_only(specs, lambda _urn, spec: _dims_resolve_in(spec.dims, dims))


def _validate_fetched_alias(alias: "StoredAlias", expected_name: str, expected_defver: int) -> None:
    """An alias body is the alias ``expected_name`` at ``expected_defver``,
    and its target is a cap or media URN. A body that names another alias or
    version is a ParseError; a target that is neither kind of URN is a
    ValidationError."""
    if alias.name != expected_name:
        raise ParseError(
            f"alias object name '{alias.name}' does not match requested name "
            f"'{expected_name}'"
        )
    if alias.version != expected_defver:
        raise ParseError(
            f"alias '{alias.name}' object reports version {alias.version} "
            f"but manifest pins defver {expected_defver}"
        )
    if classify_alias_target(alias.target) is None:
        raise ValidationError(
            f"alias '{alias.name}' target '{alias.target}' is neither a cap nor a media URN"
        )


# =============================================================================
# Disk cache: clearing
# =============================================================================


def clear_cache_folder(version_folder: Path) -> None:
    """Empty the cache folder of one manifest version, ``version_folder``, and
    remove the folders the layout before per-version folders kept beside it.

    The cache is SHARED, and the processes that clear it run at the same time:
    a test run starts many cartridge builds within milliseconds of each other
    and every one of them refreshes this folder. Removing the tree and putting
    it back is not safe between peers — one process deleting an ancestor while
    another is creating into it is how a build fails with ``No such file or
    directory`` on a path it had just made.

    So a kind's folder is never removed, only its contents, and every step
    tolerates a peer having done the same thing first. The end state is the
    same — an empty cache — and no peer is ever left with the tree missing
    underneath it. The manifest, and any temporary file a killed writer left,
    are removed from the version's folder; other versions' folders and the
    stored charter are left as they are."""
    for kind in cache.KIND_FOLDERS:
        directory = version_folder / kind
        try:
            directory.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise CacheError(f"Failed to create cache directory {directory}: {e}") from e
        _remove_contents(directory)
    # What is left at the top of the version's folder: the manifest, and
    # temporary files. The kinds' folders themselves stay.
    try:
        top = list(version_folder.iterdir())
    except FileNotFoundError:
        return
    except OSError as e:
        raise CacheError(f"Failed to read cache directory {version_folder}: {e}") from e
    for path in top:
        if not path.is_dir():
            _remove_shared(path)
    registry_folder = version_folder.parent
    for legacy in cache.LEGACY_FOLDERS:
        path = registry_folder / legacy
        if path.is_dir():
            _remove_shared(path)


def _remove_contents(directory: Path) -> None:
    """Remove everything in ``directory``, which peers are clearing and
    filling at the same time (:func:`_remove_shared`)."""
    try:
        entries = list(directory.iterdir())
    # A peer removed it between the create and the read. It is empty by any
    # reading, which is what was wanted.
    except FileNotFoundError:
        return
    except OSError as e:
        raise CacheError(f"Failed to read cache directory {directory}: {e}") from e
    for entry in entries:
        _remove_shared(entry)


def _remove_shared(path: Path) -> None:
    """Remove one file or folder of the shared cache, which a peer may be
    removing or refilling at the same moment."""
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    # Already gone: a peer clearing the same cache got there first, which is
    # the outcome either way.
    except FileNotFoundError:
        pass
    except OSError as e:
        # Refilled underneath us, or deleted by a peer at this moment: neither
        # is a failure of this clear. The entries now there were put there by
        # a peer that has just refreshed them, so they are exactly what a
        # refresh was for.
        if _is_busy(e) or _deleted_by_a_peer(path, e):
            return
        raise CacheError(f"Failed to remove {path}: {e}") from e


def _is_busy(error: OSError) -> bool:
    """Whether an error means "somebody else is using this right now".

    One process removing a directory another is writing into is answered
    differently by each platform — ``ENOTEMPTY`` or ``EBUSY`` on Unix,
    ``ERROR_DIR_NOT_EMPTY`` (145) or ``ERROR_SHARING_VIOLATION`` (32) on
    Windows — and none says the clear failed."""
    if error.errno in (errno.ENOTEMPTY, errno.EBUSY):
        return True
    return getattr(error, "winerror", None) in (145, 32)


def _deleted_by_a_peer(path: Path, error: OSError) -> bool:
    """Whether a removal refused with "access denied" was a PEER deleting the
    same entry.

    Windows answers every open of a file that is being deleted — a second
    delete included — with access denied until the deleting process's last
    handle closes; Unix reports the same race as "not found". Access denied
    is also what a genuine permission problem says, so the entry is asked for
    afterwards: gone within a short bound means a peer took it, still there
    means it really cannot be removed and that is reported."""
    if sys.platform != "win32" or not isinstance(error, PermissionError):
        return False
    for _ in range(50):
        if not os.path.lexists(path):
            return True
        time.sleep(0.01)
    return False


# =============================================================================
# Disk cache: loading
# =============================================================================


@dataclass
class PinnedEntries:
    """The definitions a manifest version's cache folder holds at the versions
    its manifest pins, keyed as the registry keys them in memory."""

    caps: Dict[str, Cap] = field(default_factory=dict)
    media: Dict[str, "StoredMediaDef"] = field(default_factory=dict)
    aliases: Dict[str, "StoredAlias"] = field(default_factory=dict)
    dims: Dict[str, StoredDim] = field(default_factory=dict)


def _identity_mismatch(found: str, found_defver: int, key: str, defver: int) -> str:
    return (
        f"it holds '{found}' at defver {found_defver}, "
        f"where '{key}' at defver {defver} belongs"
    )


def load_pinned_entries(cache_dir: Path, manifest: "Manifest") -> PinnedEntries:
    """Read, from the cache folder ``cache_dir`` of manifest ``manifest``,
    every definition the manifest pins that is cached: each from the one file
    its key and pinned defver name, so nothing at another defver, and nothing
    another manifest version cached, is ever read. Each kind's folder is
    listed once, and only the pins it holds an entry for are opened: a
    manifest pins far more definitions than a cache holds.

    An entry that is not there is not cached. One that is there and cannot be
    read, does not parse, or is not the definition and defver its path names
    is corrupt, and a CacheError naming the file. Two rules drop an entry and
    leave it to be fetched anew, naming its file in the log:

    - a defver-0 cap or media def older than its time to live (defver 0 is
      the flat, mutable regime);
    - a cap or dim that breaks the definition rules was written by a capdag
      with other rules (``capdag/docs/10-validation-rules.md``)."""
    entries = PinnedEntries()
    held = cache.HeldEntries(cache_dir, "caps")
    for urn, defver in manifest.caps.items():
        path = held.entry_path(urn, defver)
        if path is None:
            continue
        cap_entry = cache.read_entry(path, "cap", CacheEntry.from_dict)
        if cap_entry is None:
            continue
        try:
            cached_urn = normalize_cap_urn(cap_entry.definition.urn_string())
        except ParseError as e:
            raise cache.corrupt(path, "cap", str(e)) from e
        if cached_urn != urn or cap_entry.definition.version != defver:
            raise cache.corrupt(
                path,
                "cap",
                _identity_mismatch(cached_urn, cap_entry.definition.version, urn, defver),
            )
        try:
            validate_cap_definition(cap_entry.definition)
        except CapDefinitionError as e:
            _log.warning("dropping the cached cap %s: %s", path, e)
            path.unlink(missing_ok=True)
            continue
        entries.caps[cached_urn] = cap_entry.definition
    held = cache.HeldEntries(cache_dir, "media")
    for urn, defver in manifest.media.items():
        path = held.entry_path(urn, defver)
        if path is None:
            continue
        media_entry = cache.read_entry(path, "media def", MediaCacheEntry.from_dict)
        if media_entry is None:
            continue
        try:
            cached_urn = normalize_media_urn(media_entry.spec.urn)
        except ParseError as e:
            raise cache.corrupt(path, "media def", str(e)) from e
        if cached_urn != urn or media_entry.spec.version != defver:
            raise cache.corrupt(
                path,
                "media def",
                _identity_mismatch(cached_urn, media_entry.spec.version, urn, defver),
            )
        entries.media[cached_urn] = media_entry.spec
    held = cache.HeldEntries(cache_dir, "aliases")
    for name, defver in manifest.aliases.items():
        path = held.entry_path(name, defver)
        if path is None:
            continue
        alias_entry = cache.read_entry(path, "alias", AliasCacheEntry.from_dict)
        if alias_entry is None:
            continue
        try:
            _validate_fetched_alias(alias_entry.alias, name, defver)
        except FabricRegistryError as e:
            raise cache.corrupt(path, "alias", str(e)) from e
        entries.aliases[alias_entry.alias.name] = alias_entry.alias
    held = cache.HeldEntries(cache_dir, "dims")
    for name, defver in manifest.dims.items():
        path = held.entry_path(name, defver)
        if path is None:
            continue
        dim_entry = cache.read_entry(path, "dim", DimCacheEntry.from_dict)
        if dim_entry is None:
            continue
        if dim_entry.dim.name != name or dim_entry.dim.version != defver:
            raise cache.corrupt(
                path,
                "dim",
                _identity_mismatch(dim_entry.dim.name, dim_entry.dim.version, name, defver),
            )
        try:
            dim_entry.dim.validate()
        except DimError as e:
            _log.warning("dropping the cached dim %s: %s", path, e)
            path.unlink(missing_ok=True)
            continue
        entries.dims[dim_entry.dim.name] = dim_entry.dim
    return entries


# =============================================================================
# File types
# =============================================================================


#: How many file media definitions are fetched at once when the file media
#: index loads on a cold cache.
FILE_MEDIA_FETCHES_AT_ONCE = 16


@dataclass(frozen=True)
class MediaIndex:
    """What the media definitions of a manifest are, worked out from their
    URNs: its file types (definitions whose URN carries the ``ext=`` file-type
    tag) and its live feeds (definitions in the live reference family, whose
    URN carries the ``live`` marker), each a definition's URN with its pinned
    defver, in URN order. A definition is a file type when it lists
    extensions, and every definition that lists extensions carries an ``ext``
    value, so reading only these drops none. No cap names a live feed, so only
    the manifest can say which they are. Mirrors Rust ``MediaIndex``."""

    file_types: List[Tuple[str, int]]
    live_feeds: List[Tuple[str, int]]


def derive_media_index(manifest: Manifest) -> MediaIndex:
    """The :class:`MediaIndex` of ``manifest``, worked out by parsing every
    media URN it names, once each. A manifest entry that is no media URN is a
    ParseError naming the manifest version and the entry: neither list could
    be told without it. Mirrors Rust ``derive_media_index``."""
    file_types: List[Tuple[str, int]] = []
    live_feeds: List[Tuple[str, int]] = []
    for urn, defver in manifest.media.items():
        try:
            parsed = MediaUrn.from_string(urn)
        except Exception as e:
            raise ParseError(
                f"manifest v{manifest.version} names '{urn}' as a media definition, "
                f"and it is no media URN: {e}"
            ) from e
        if parsed.get_tag("ext") is not None:
            file_types.append((urn, defver))
        if parsed.is_live_feed():
            live_feeds.append((urn, defver))
    file_types.sort()
    live_feeds.sort()
    return MediaIndex(file_types=file_types, live_feeds=live_feeds)


def _pairs(data: Dict[str, Any], field: str) -> List[Tuple[str, int]]:
    """The ``[URN, defver]`` pairs of ``field`` of a kept media index."""
    pairs = data[field]
    if not isinstance(pairs, list):
        raise ValueError(f"field `{field}` is not an array: {pairs!r}")
    out: List[Tuple[str, int]] = []
    for pair in pairs:
        if (
            not isinstance(pair, list)
            or len(pair) != 2
            or not isinstance(pair[0], str)
            or not isinstance(pair[1], int)
            or isinstance(pair[1], bool)
            or pair[1] < 0
        ):
            raise ValueError(f"field `{field}` holds {pair!r}, which is no [URN, defver] pair")
        out.append((pair[0], pair[1]))
    return out


@dataclass(frozen=True)
class KeptMediaIndex:
    """The media index of a manifest, as it is kept beside it
    (:data:`cache.MEDIA_INDEX_FILE`): worked out from the manifest file whose
    bytes hash to ``manifest_sha256``. On disk ``file_types`` and
    ``live_feeds`` are lists of ``[URN, defver]`` pairs. Mirrors Rust
    ``KeptMediaIndex``."""

    manifest_sha256: str
    index: MediaIndex

    def to_dict(self) -> Dict[str, Any]:
        return {
            "manifest_sha256": self.manifest_sha256,
            "file_types": [[urn, defver] for urn, defver in self.index.file_types],
            "live_feeds": [[urn, defver] for urn, defver in self.index.live_feeds],
        }

    @classmethod
    def from_dict(cls, data: Any) -> "KeptMediaIndex":
        if not isinstance(data, dict):
            raise ValueError(f"a kept media index is not an object: {data!r}")
        manifest_sha256 = data["manifest_sha256"]
        if not isinstance(manifest_sha256, str):
            raise ValueError(f"field `manifest_sha256` is not a string: {manifest_sha256!r}")
        return cls(
            manifest_sha256=manifest_sha256,
            index=MediaIndex(file_types=_pairs(data, "file_types"), live_feeds=_pairs(data, "live_feeds")),
        )


def media_index_of(
    cache_dir: Path, manifest_file: Optional[Path], manifest: Manifest
) -> MediaIndex:
    """The media index of ``manifest`` (:class:`MediaIndex`), in the cache
    folder ``cache_dir`` of its version. ``manifest_file`` is the cached
    manifest file ``manifest`` was read from, ``None`` for a manifest made in
    memory.

    Working it out parses every media URN the manifest names (32,933 in
    manifest 19), which a command that reads a file or plans from a live feed
    would otherwise pay on every run. So it is kept beside the manifest file,
    with the hash of its bytes, and read back while that file is unchanged; a
    manifest fetched again has other bytes and its index is worked out afresh.
    A kept index that cannot be read is a CacheError naming its file. A
    manifest with no file keeps nothing. Mirrors Rust ``media_index_of``."""
    if manifest_file is None:
        return derive_media_index(manifest)
    manifest_sha256 = _manifest_file_sha256(manifest_file)
    kept_file = cache_dir / cache.MEDIA_INDEX_FILE
    kept = cache.read_entry(kept_file, "media index", KeptMediaIndex.from_dict)
    if kept is not None and kept.manifest_sha256 == manifest_sha256:
        return kept.index
    index = derive_media_index(manifest)
    cache.store_entry(
        kept_file,
        KeptMediaIndex(manifest_sha256=manifest_sha256, index=index).to_dict(),
        "media index",
    )
    return index


def _manifest_file_sha256(manifest_file: Path) -> str:
    """The hash a manifest file's bytes are kept under: what the media index
    and the ends-on answers kept beside it were worked out from."""
    try:
        data = manifest_file.read_bytes()
    except OSError as e:
        raise CacheError(f"the cached manifest {manifest_file} cannot be read: {e}") from e
    return hashlib.sha256(data).hexdigest()


def published_media(manifest: Manifest) -> List[MediaUrn]:
    """The media ``manifest`` publishes that a node may end on: every one it
    names but ``media:``, which takes anything and names no definition, in
    structural order, the order the proved ``endsOn`` takes the first match
    in. A manifest entry that is no media URN is a ParseError naming it.
    Mirrors Rust ``published_media``."""
    published: List[MediaUrn] = []
    for urn in manifest.media:
        try:
            parsed = MediaUrn.from_string(urn)
        except Exception as e:
            raise ParseError(
                f"manifest v{manifest.version} names '{urn}' as a media definition, "
                f"and it is no media URN: {e}"
            ) from e
        if not parsed.is_top():
            published.append(parsed)
    published.sort(key=MediaUrn.ordering_key)
    return published


@dataclass
class PublishedEnds:
    """What the proved ``endsOn`` answered for the graph nodes asked about,
    against the media a manifest publishes (:func:`published_media`): for
    each node, the published definition it ends on for each of its parts, or
    ``None`` when one of its parts is no published definition. One registry
    holds them for the manifest it is pinned at. Mirrors Rust
    ``PublishedEnds``."""

    #: The file the answers are kept in and the hash of the manifest file
    #: they are worked out from; ``None`` for a manifest made in memory,
    #: whose answers are kept nowhere.
    kept: Optional[Tuple[Path, str]]
    answers: Dict[MediaUrn, Optional[List[MediaUrn]]]
    #: The manifest's published media, once a node not answered yet needed
    #: them.
    published: Optional[List[MediaUrn]] = None


def _kept_ends_on(data: Any) -> Tuple[str, Dict[MediaUrn, Optional[List[MediaUrn]]]]:
    """The manifest hash and the answers of kept ends-on answers
    (:data:`cache.ENDS_ON_FILE`): ``manifest_sha256``, and ``ends_on``
    mapping each node's URN to the URNs it ends on, or ``null`` when it ends
    on nothing. Mirrors Rust ``KeptEndsOn``."""
    if not isinstance(data, dict):
        raise ValueError(f"kept ends-on answers are not an object: {data!r}")
    manifest_sha256 = data["manifest_sha256"]
    if not isinstance(manifest_sha256, str):
        raise ValueError(f"field `manifest_sha256` is not a string: {manifest_sha256!r}")
    ends_on = data["ends_on"]
    if not isinstance(ends_on, dict):
        raise ValueError(f"field `ends_on` is not an object: {ends_on!r}")
    answers: Dict[MediaUrn, Optional[List[MediaUrn]]] = {}
    for node, ends in ends_on.items():
        if ends is None:
            answers[MediaUrn.from_string(node)] = None
            continue
        if not isinstance(ends, list) or not all(isinstance(end, str) for end in ends):
            raise ValueError(f"the answer for '{node}' is no list of URNs: {ends!r}")
        answers[MediaUrn.from_string(node)] = [MediaUrn.from_string(end) for end in ends]
    return manifest_sha256, answers


def kept_published_ends(cache_dir: Path, manifest_file: Optional[Path]) -> PublishedEnds:
    """The ends-on answers kept for the manifest file ``manifest_file``, in
    the cache folder ``cache_dir`` of its version: those kept for its bytes,
    or none when nothing is kept for them (none kept yet, or kept for a
    manifest fetched before). Kept answers that cannot be read, or that name
    what is no media URN, are a CacheError naming their file. A manifest with
    no file keeps nothing. Mirrors Rust ``kept_published_ends``."""
    if manifest_file is None:
        return PublishedEnds(kept=None, answers={})
    manifest_sha256 = _manifest_file_sha256(manifest_file)
    kept_file = cache_dir / cache.ENDS_ON_FILE
    kept = cache.read_entry(kept_file, "ends-on answers", _kept_ends_on)
    answers: Dict[MediaUrn, Optional[List[MediaUrn]]] = {}
    if kept is not None and kept[0] == manifest_sha256:
        answers = kept[1]
    return PublishedEnds(kept=(kept_file, manifest_sha256), answers=answers)


def published_ends_of(
    cache_dir: Path,
    manifest_file: Optional[Path],
    manifest: Manifest,
    held: Optional[PublishedEnds],
    nodes: Iterable[MediaUrn],
) -> Tuple[PublishedEnds, Dict[MediaUrn, List[MediaUrn]]]:
    """Each of ``nodes`` that ends on the media ``manifest`` publishes, with
    what the proved ``endsOn`` answers for it, as
    :meth:`FabricRegistry.nodes_ending_on_published` gives them, and the
    answers held after. ``held`` is what the registry holds of the answers,
    ``None`` until they are read from the cache folder ``cache_dir``
    (:func:`kept_published_ends`); ``manifest_file`` is the cached manifest
    file ``manifest`` was read from.

    A node with no answer yet (none was asked about before, or a cartridge
    installed since brings it) is answered by the model against the
    manifest's published media, parsed once, and every answer is then kept
    beside the manifest file, replacing the file whole: a reader sees the
    answers before or after, never part of them. Two commands keeping answers
    at once may each keep only their own: a node whose answer is lost is
    worked out again when it is next asked about. Working answers out parses
    every media URN the manifest names (32,874 in manifest 21) and matches
    each node's parts against them, which a command that builds a graph would
    otherwise pay on every run. Mirrors Rust ``published_ends_of``."""
    if held is None:
        held = kept_published_ends(cache_dir, manifest_file)
    nodes = list(nodes)
    answered_now = False
    for node in nodes:
        if node in held.answers:
            continue
        if held.published is None:
            held.published = published_media(manifest)
        held.answers[node] = node.ends_on(held.published)
        answered_now = True
    if answered_now and held.kept is not None:
        kept_file, manifest_sha256 = held.kept
        cache.store_entry(
            kept_file,
            {
                "manifest_sha256": manifest_sha256,
                "ends_on": {
                    str(node): None if ends is None else [str(end) for end in ends]
                    for node, ends in sorted(held.answers.items(), key=lambda item: str(item[0]))
                },
            },
            "ends-on answers",
        )
    return held, {node: held.answers[node] for node in nodes if held.answers[node] is not None}


# =============================================================================
# Unified registry
# =============================================================================


#: How many caps are fetched at once when the manifest's caps load on a cold
#: cache (:meth:`FabricRegistry.manifest_caps`).
CAP_FETCHES_AT_ONCE = 16


async def _fetch_object(
    client: Optional["httpx.AsyncClient"], url: str, what: str, manifest_version: int
) -> bytes:
    """The body of one registry object — ``what`` at ``url``, fetched for
    fabric manifest ``manifest_version``.

    A success is the body. 404 or 410 is the registry's answer that it does
    not hold the object, and only that is a NotFoundError. Any other status,
    and a fetch that got no answer, is a FetchFailedError saying the URL, the
    status or what happened on the connection, and the manifest version: a
    refused fetch is never reported as a missing definition."""
    if not HTTPX_AVAILABLE or client is None:
        raise HttpError(f"httpx not available - cannot fetch {what}")
    try:
        response = await client.get(url)
        body = response.content
    except httpx.TimeoutException:
        raise FetchFailedError(what, url, manifest_version, FetchCause(FETCH_CAUSE_TIMED_OUT))
    except httpx.HTTPError as e:
        detail = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
        raise FetchFailedError(
            what, url, manifest_version, FetchCause(FETCH_CAUSE_TRANSPORT, detail=detail)
        )
    if response.is_success:
        return body
    if response.status_code in (404, 410):
        raise NotFoundError(
            f"the registry has no {what} for fabric manifest v{manifest_version} "
            f"(HTTP {response.status_code} from {url})"
        )
    raise FetchFailedError(
        what, url, manifest_version, FetchCause(FETCH_CAUSE_STATUS, status=response.status_code)
    )


class FabricRegistry:
    """Unified registry for cap definitions and media defs.

    Holds an in-memory cache per domain, and the index of the fabric's file
    types by extension once a file's type has been asked
    (:meth:`file_media_for_extension`). On disk it keeps the cache folder of
    the manifest version it is pinned at (:mod:`capdag.fabric.cache`).

    Atomic cap fetch: `get_cap` only caches a cap after every media
    URN it references has also been successfully fetched. If any
    referenced media URN cannot be resolved, the cap is NOT cached,
    NOT persisted to disk, and the error propagates to the caller.
    """

    def __init__(
        self,
        cache_dir: Path,
        config: RegistryConfig,
        charter: Charter,
        client: Optional["httpx.AsyncClient"] = None,
        manifest_version: int = 1,
        manifest: Optional[Manifest] = None,
        manifest_file: Optional[Path] = None,
    ):
        if not HTTPX_AVAILABLE and client is None:
            raise ImportError(
                "httpx is required for registry operations. Install with: pip install httpx"
            )

        #: The cache folder of the manifest version this registry is pinned
        #: at, ``<os cache>/capdag/<charter slug>/v<N>``. Definitions live at
        #: ``<kind>/<sha>/<defver>.json`` and the manifest at
        #: ``manifest.json`` (:mod:`capdag.fabric.cache`).
        self.cache_dir = cache_dir
        self.config = config
        #: The registry's charter: its slug names the registry's folder, and
        #: its locations are where every object is fetched from.
        self.charter = charter
        self.locations = FabricLocations.from_charter(charter)
        self.client = client

        self.cached_caps: Dict[str, Cap] = {}
        self.cached_specs: Dict[str, StoredMediaDef] = {}
        self.cached_aliases: Dict[str, StoredAlias] = {}
        # Dim name -> StoredDim, filtered to the pinned manifest's defvers.
        self.cached_dims: Dict[str, StoredDim] = {}
        #: Lower-case extension -> the file media definitions that list it,
        #: in the structural order of their URNs; loaded from the whole manifest when a file's type
        #: is first asked (:meth:`file_media_for_extension`).
        self._file_media: Optional[Dict[str, List[StoredMediaDef]]] = None
        #: Held while the file media index loads, so it loads once.
        self._file_media_loading = asyncio.Lock()

        # Manifest pin, >= 1: every URN lookup resolves to a (urn, defver)
        # pair via the manifest before fetching.
        self.manifest_version = manifest_version
        self.manifest = manifest if manifest is not None else Manifest.empty(manifest_version)
        #: The cached manifest file ``manifest`` was read from: its media
        #: index is kept beside it (:func:`media_index_of`). ``None`` for a
        #: manifest made in memory, and once a test helper has changed
        #: ``manifest``'s media.
        self.manifest_file = manifest_file
        #: ``manifest``'s media index (its file types and its live feeds),
        #: once it has been read: it is read once for the manifest this
        #: registry is pinned at, and forgotten only when a test helper
        #: changes that manifest's media. Guarded by ``cache_lock``.
        self._media_index: Optional[MediaIndex] = None
        #: How many times ``_media_index`` was read from the manifest: what a
        #: test counts to tell that the manifest's media are read once.
        self.media_index_reads = 0
        #: What the proved ``endsOn`` answered for each graph node asked
        #: about, against ``manifest``'s published media
        #: (:class:`PublishedEnds`), once it has been read: kept beside the
        #: manifest file (:func:`published_ends_of`), and forgotten only when a
        #: test helper changes that manifest's media. Guarded by
        #: ``cache_lock``.
        self._published_ends: Optional[PublishedEnds] = None

        self.cache_lock = threading.Lock()
        self._offline = False
        #: What the last failed fetch of each definition came to, keyed by
        #: (kind, name, defver), until a fetch of it succeeds. A synchronous
        #: lookup says this rather than "not fetched yet" when the registry
        #: already answered.
        self._fetch_failures: Dict[Tuple[str, str, int], FabricRegistryError] = {}

    # -------------------------------------------------------------------------
    # Constructors
    # -------------------------------------------------------------------------

    @staticmethod
    def _baked_manifest_version() -> int:
        """The workspace-pinned fabric manifest version. Mirrors Rust's
        compile-time-baked ``capdag::FABRIC_MANIFEST_VERSION``; in Python it
        is read from ``MFR_FABRIC_MANIFEST_VERSION`` (the same env var the
        build exports). Its absence is a hard failure: there is no version
        to fall back to."""
        raw = os.getenv("MFR_FABRIC_MANIFEST_VERSION")
        if raw is None or raw == "":
            raise ValidationError(
                "the fabric manifest version is not set. A workspace build reads "
                "MFR_FABRIC_MANIFEST_VERSION, which the workspace build tool exports "
                "from fabric/manifest-version.txt"
            )
        try:
            return int(raw)
        except ValueError:
            raise FabricRegistryError(
                f"MFR_FABRIC_MANIFEST_VERSION must be an integer, got {raw!r}"
            )

    @classmethod
    async def new(cls) -> "FabricRegistry":
        """Create a new FabricRegistry with default configuration, pinned at
        the workspace-baked manifest version."""
        return await cls.with_config(RegistryConfig())

    @classmethod
    async def with_config(cls, config: RegistryConfig) -> "FabricRegistry":
        """Create a new FabricRegistry with custom configuration, pinned at
        the workspace-baked manifest version."""
        return await cls.with_config_and_manifest_version(
            config, cls._baked_manifest_version()
        )

    @classmethod
    async def with_config_and_manifest_version(
        cls, config: RegistryConfig, manifest_version: int
    ) -> "FabricRegistry":
        """Full constructor: custom config + explicit pinned manifest version.

        The registry's charter is resolved first — the one stored in the cache
        when one is stored for this anchor, else fetched from the anchor — and
        everything after it is read from the charter: the registry's folder is
        its slug, the cache is that folder's ``v<manifest_version>``, and the
        manifest is fetched from its location. The constructor
        blocks on the network when either is not cached. A version below 1
        names no manifest and is refused.
        """
        if manifest_version < 1:
            raise ValidationError(
                f"fabric manifest version {manifest_version} names no manifest; "
                "a registry is pinned at 1 or later"
            )
        client = httpx.AsyncClient(timeout=10.0) if HTTPX_AVAILABLE else None
        capdag_cache = cls._capdag_cache_root()
        charter = await _resolve_charter(client, capdag_cache, config.anchor)
        locations = FabricLocations.from_charter(charter)
        cache_dir = cache.version_dir(capdag_cache / charter.slug, manifest_version)
        for kind in cache.KIND_FOLDERS:
            directory = cache_dir / kind
            try:
                directory.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                raise CacheError(f"Failed to create cache directory {directory}: {e}") from e

        manifest = await cls._load_or_fetch_manifest(
            cache_dir, client, locations, manifest_version
        )

        registry = cls(
            cache_dir,
            config,
            charter,
            client,
            manifest_version,
            manifest,
            manifest_file=cache_dir / cache.MANIFEST_FILE,
        )
        # Only what the manifest pins is read; keep, of that, only definitions
        # whose dims survive with them.
        pinned = load_pinned_entries(cache_dir, manifest)
        with registry.cache_lock:
            registry.cached_caps = pinned.caps
            registry.cached_specs = pinned.media
            registry.cached_aliases = pinned.aliases
            registry.cached_dims = pinned.dims
            _retain_pinned(
                manifest,
                registry.cached_caps,
                registry.cached_specs,
                registry.cached_aliases,
                registry.cached_dims,
            )
        registry.ensure_identity_cap()
        return registry

    @staticmethod
    async def _load_or_fetch_manifest(
        cache_dir: Path,
        client: Optional["httpx.AsyncClient"],
        locations: FabricLocations,
        version: int,
    ) -> Manifest:
        """Manifest bootstrap, in the cache folder ``cache_dir`` of manifest
        ``version``. Tries the cached manifest first; falls back to a network
        GET. A cached manifest that does not parse, or is another version's,
        is corrupt: a CacheError naming its file, never refetched over. A
        manifest, cached or fetched, that pins anything at defver 0 is refused
        (:func:`check_manifest_defvers`)."""
        cache_file = cache_dir / cache.MANIFEST_FILE
        m = cache.read_entry(cache_file, "manifest", Manifest.from_dict)
        if m is not None:
            if m.version != version:
                raise cache.corrupt(
                    cache_file,
                    "manifest",
                    f"it is manifest {m.version}, in the folder of manifest {version}",
                )
            check_manifest_defvers(m)
            return m

        url = locations.manifest(version)
        body = (await _fetch_object(client, url, f"manifest v{version}", version)).decode("utf-8")
        try:
            manifest = Manifest.from_dict(json.loads(body))
        except (ValueError, KeyError) as e:
            raise ParseError(f"Failed to parse manifest v{version}: {e}")
        if manifest.version != version:
            raise ParseError(
                f"Manifest fetched as v{version} reports version {manifest.version}"
            )
        check_manifest_defvers(manifest)
        cache.write_atomically(cache_file, body.encode("utf-8"))
        return manifest

    @staticmethod
    def _capdag_cache_root() -> Path:
        """The directory every registry's cache folder lives under:
        ``<os-cache>/capdag``. A registry's own folder is its charter's slug,
        so two registries never share one, whatever their URLs look like — a
        cache populated from one fabric can never satisfy lookups against
        another, which serves DIFFERENT bytes for the same URN and version."""
        if os.name == "nt":
            cache_base = Path(os.getenv("LOCALAPPDATA", os.path.expanduser("~/.cache")))
        elif os.name == "posix":
            cache_base = Path(os.getenv("XDG_CACHE_HOME", os.path.expanduser("~/.cache")))
        else:
            cache_base = Path.home() / ".cache"
        return cache_base / "capdag"

    # -------------------------------------------------------------------------
    # Disk-cache writers
    # -------------------------------------------------------------------------

    def _cap_cache_file_path(self, urn: str, defver: int) -> Path:
        _, cache_file = _definition_url_and_cache_path(
            self.cache_dir, self.locations, "caps", normalize_cap_urn(urn), defver
        )
        return cache_file

    def _media_cache_file_path(self, urn: str, defver: int) -> Path:
        _, cache_file = _definition_url_and_cache_path(
            self.cache_dir, self.locations, "media", normalize_media_urn(urn), defver
        )
        return cache_file

    def _alias_cache_file_path(self, normalized_name: str, defver: int) -> Path:
        _, cache_file = _definition_url_and_cache_path(
            self.cache_dir, self.locations, "aliases", normalized_name, defver
        )
        return cache_file

    def _save_cap_to_cache(self, cap: Cap) -> None:
        cache_file = self._cap_cache_file_path(cap.urn_string(), cap.version)
        entry = CacheEntry(definition=cap)
        cache.store_entry(cache_file, entry.to_dict(), "cap")

    def _save_media_def_to_cache(self, spec: StoredMediaDef) -> None:
        cache_file = self._media_cache_file_path(spec.urn, spec.version)
        entry = MediaCacheEntry(spec=spec)
        cache.store_entry(cache_file, entry.to_dict(), "media def")

    def _save_alias_to_cache(self, alias: StoredAlias) -> None:
        cache_file = self._alias_cache_file_path(alias.name, alias.version)
        entry = AliasCacheEntry(alias=alias)
        cache.store_entry(cache_file, entry.to_dict(), "alias")

    def _save_dim_to_cache(self, dim: StoredDim) -> None:
        _, cache_file = _definition_url_and_cache_path(
            self.cache_dir, self.locations, "dims", dim.name, dim.version
        )
        entry = DimCacheEntry(dim=dim)
        cache.store_entry(cache_file, entry.to_dict(), "dim")

    # -------------------------------------------------------------------------
    # HTTP fetch
    # -------------------------------------------------------------------------

    async def _fetch_cap_from_registry(self, urn: str, defver: int) -> Cap:
        if not HTTPX_AVAILABLE or self.client is None:
            raise HttpError("httpx not available - cannot fetch from registry")

        normalized_urn = normalize_cap_urn(urn)
        try:
            CapUrn.from_string(normalized_urn)
        except Exception as e:
            raise FabricRegistryError(f"Invalid cap URN '{normalized_urn}': {e}")

        url, _ = _definition_url_and_cache_path(
            self.cache_dir, self.locations, "caps", normalized_urn, defver
        )
        body = await _fetch_object(
            self.client, url, f"cap '{normalized_urn}' (defver {defver})", self.manifest_version
        )
        return checked_cap_definition(body, normalized_urn, defver)

    async def _fetch_media_def_from_registry(self, urn: str, defver: int) -> StoredMediaDef:
        if not HTTPX_AVAILABLE or self.client is None:
            raise HttpError("httpx not available - cannot fetch from registry")

        normalized_urn = normalize_media_urn(urn)
        try:
            MediaUrn.from_string(normalized_urn)
        except Exception as e:
            raise FabricRegistryError(f"Invalid media URN '{normalized_urn}': {e}")

        url, _ = _definition_url_and_cache_path(
            self.cache_dir, self.locations, "media", normalized_urn, defver
        )
        body = await _fetch_object(
            self.client, url, f"media def '{normalized_urn}' (defver {defver})", self.manifest_version
        )
        return checked_media_def(body, normalized_urn, defver)

    async def _fetch_alias_from_registry(self, normalized_name: str, defver: int) -> StoredAlias:
        if not HTTPX_AVAILABLE or self.client is None:
            raise HttpError("httpx not available - cannot fetch from registry")
        if defver < 1:
            raise NotFoundError(
                f"alias '{normalized_name}' has non-positive defver {defver}; "
                f"aliases are versioned-only"
            )
        url, _ = _definition_url_and_cache_path(
            self.cache_dir, self.locations, "aliases", normalized_name, defver
        )
        body = await _fetch_object(
            self.client, url, f"alias '{normalized_name}' (defver {defver})", self.manifest_version
        )
        try:
            alias = StoredAlias.from_dict(json.loads(body))
        except (json.JSONDecodeError, KeyError) as e:
            raise ParseError(f"Failed to parse alias '{normalized_name}': {e}")
        # The fetched body must match what was requested, and the target must
        # classify as a cap or media URN — a mismatched object is a hard error.
        _validate_fetched_alias(alias, normalized_name, defver)
        return alias

    async def _fetch_one_dim(self, name: str, defver: int) -> StoredDim:
        """Fetch a single dim body at its pinned defver, check it
        (:func:`checked_dim`), and cache it in memory and on disk. A registry
        that serves another object is a hard error, never silently
        accepted."""
        if self._offline:
            raise NetworkBlockedError(f"offline: cannot fetch dim '{name}'")
        if defver < 1:
            raise NotFoundError(
                f"dim '{name}' has non-positive defver {defver}; dims are versioned-only"
            )
        if not HTTPX_AVAILABLE or self.client is None:
            raise HttpError("httpx not available - cannot fetch from registry")
        url, _ = _definition_url_and_cache_path(self.cache_dir, self.locations, "dims", name, defver)
        body = await _fetch_object(
            self.client, url, f"dim '{name}' (defver {defver})", self.manifest_version
        )
        dim = checked_dim(body, name, defver)
        self._save_dim_to_cache(dim)
        with self.cache_lock:
            self.cached_dims[dim.name] = dim
        return dim

    async def _ensure_dims_cached(self, owner: str, dims: List[DimRef]) -> None:
        """Make sure every dim a definition names is cached, fetching the
        ones that are not at the defver the manifest pins, and that each
        names a value the dim declares. ``owner`` names the definition in
        errors. Nothing about the definition itself is cached here: its
        fetcher caches it only once this succeeds."""
        try:
            check_dim_refs(dims)
        except ValueError as e:
            raise ValidationError(f"{owner} dims: {e}")
        for r in dims:
            with self.cache_lock:
                dim = self.cached_dims.get(r.dim)
            if dim is None:
                defver = self.manifest.dims.get(r.dim)
                if defver is None:
                    raise NotFoundError(
                        f"{owner} names dim '{r.dim}', which is not in manifest "
                        f"v{self.manifest_version}"
                    )
                # The dim's own failure, as it is: a refused fetch stays a
                # refused fetch, and only the registry's 404 is a NotFoundError.
                dim = await self._fetch_one_dim(r.dim, defver)
            if dim.value(r.value) is None:
                raise ValidationError(
                    f"{owner} names value '{r.value}' of dim '{r.dim}', which the dim "
                    f"does not declare"
                )

    # -------------------------------------------------------------------------
    # Defver resolution (manifest pin)
    # -------------------------------------------------------------------------

    def _cap_defver(self, normalized_urn: str) -> int:
        """Resolve a normalized cap URN to its defver under the pinned
        manifest. The URN must be in the manifest's caps map; absence is a hard
        NotFoundError (no fallback to another version)."""
        defver = self.manifest.caps.get(normalized_urn)
        if defver is None:
            raise NotFoundError(
                f"cap '{normalized_urn}' is not part of manifest v{self.manifest_version}"
            )
        return defver

    def _media_defver(self, normalized_urn: str) -> int:
        defver = self.manifest.media.get(normalized_urn)
        if defver is None:
            raise NotFoundError(
                f"media def '{normalized_urn}' is not part of manifest v{self.manifest_version}"
            )
        return defver

    def _alias_defver(self, normalized_name: str) -> int:
        """Resolve a normalized alias name to its defver under the pinned
        manifest. The name must be in the manifest's aliases map."""
        defver = self.manifest.aliases.get(normalized_name)
        if defver is None:
            raise NotFoundError(
                f"alias '{normalized_name}' is not part of manifest v{self.manifest_version}"
            )
        return defver

    def _dim_defver(self, name: str) -> int:
        """Resolve a dim name to its defver under the pinned manifest. The
        name must be in the manifest's dims map."""
        defver = self.manifest.dims.get(name)
        if defver is None:
            raise NotFoundError(
                f"dim '{name}' is not part of manifest v{self.manifest_version}"
            )
        return defver

    def cap_defver_for(self, urn: str) -> int:
        return self._cap_defver(normalize_cap_urn(urn))

    def media_defver_for(self, urn: str) -> int:
        return self._media_defver(normalize_media_urn(urn))

    def alias_defver_for(self, name: str) -> int:
        return self._alias_defver(normalize_alias_name(name))

    def dim_defver_for(self, name: str) -> int:
        """Look up a dim name's pinned defver under this registry's manifest
        without fetching the body."""
        return self._dim_defver(name)

    # -------------------------------------------------------------------------
    # Atomic cap fetch — the core of the merged registry
    # -------------------------------------------------------------------------

    def _collect_referenced_media_urns(self, cap: Cap) -> List[Tuple[str, str]]:
        """Every published media definition a cap definition is held with, each
        once, as ``(reference, shape)``: the shapes of the media URNs it
        references (in-spec, out-spec, each arg and what it accepts, every
        output; the universal type ``media:`` among them, since the fabric
        defines it like any other media URN), in that order.

        A reference resolves to the definition of each shape of its
        ``reference_base``, cut by ``splits``: ``media:enc=utf8;fmt=json;!ext``
        refines the published ``media:enc=utf8;fmt=json`` by an absence, and
        ``media:enc=utf8;text=prose|pip-requirements;!ext`` names one kind for
        each value, the prose definition and the pip requirements definition.
        ``reference`` is the URN as the cap writes it, canonical; ``shape`` is
        the canonical text the manifest pins the definition under."""
        seen: List[Tuple[str, str]] = []

        def push(urn: str) -> None:
            if not urn:
                return
            try:
                parsed = MediaUrn.from_string(urn)
            except Exception as e:
                raise ParseError(f"malformed media URN '{urn}': {e}") from e
            for shape in parsed.reference_base().splits():
                shape_text = shape.to_string()
                if all(held != shape_text for _, held in seen):
                    seen.append((parsed.to_string(), shape_text))

        push(cap.urn.in_spec())
        push(cap.urn.out_spec())
        for arg in cap.get_args():
            push(arg.media_urn)
            # What the arg accepts: its stdin source's URN, or its `accepts`.
            push(arg.accepted_urn())
        for output in cap.get_outputs():
            push(output.media_urn)
        return seen

    def _unpublished_shape_line(self, cap_urn: str, reference: str, shape: str) -> str:
        """That the cap ``cap_urn`` references ``shape``, a shape of
        ``reference``, which the pinned manifest holds no definition of."""
        return (
            f"cap '{cap_urn}' references media URN '{reference}', "
            f"whose shape '{shape}' is not in manifest v{self.manifest_version}"
        )

    def unpublished_shapes(self, cap: Cap) -> List[str]:
        """Why ``cap`` cannot be held under the pinned manifest: one line for
        each shape of a media URN it names that the manifest holds no
        definition of, "cap '<c>' references media URN '<m>', whose shape
        '<s>' is not in manifest v<N>", as fetching the cap from the registry
        refuses it. Empty when every shape is published. A cap a cartridge
        declares itself (a development cartridge's) names the fabric's types,
        so it is held to this before it is used. A media URN that does not
        parse is a ``ParseError`` naming it."""
        cap_urn = cap.urn.to_string()
        lines: List[str] = []
        for reference, shape in self._collect_referenced_media_urns(cap):
            with self.cache_lock:
                published = shape in self.cached_specs or shape in self.manifest.media
            if not published:
                lines.append(self._unpublished_shape_line(cap_urn, reference, shape))
        return lines

    async def _fetch_cap_atomic(self, urn: str) -> Cap:
        """Fetch a cap and every media URN it references atomically.

        Returns the cap on success and updates both in-memory caches
        and disk. On any failure (cap fetch or any referenced media
        spec fetch), the cap is NOT cached — the caller sees the
        propagated error.
        """
        normalized_urn = normalize_cap_urn(urn)
        defver = self._cap_defver(normalized_urn)
        return await self._noting(
            ("cap", normalized_urn, defver), self._fetch_cap_and_footprint(urn, normalized_urn, defver)
        )

    async def _noting(self, key: Tuple[str, str, int], fetch) -> Any:
        """Await ``fetch`` and keep what it came to for ``key``: a failure is
        remembered for the synchronous lookups, and a success forgets the
        failure before it."""
        try:
            result = await fetch
        except FabricRegistryError as e:
            with self.cache_lock:
                self._fetch_failures[key] = e
            raise
        with self.cache_lock:
            self._fetch_failures.pop(key, None)
        return result

    def _not_at_hand(self, key: Tuple[str, str, int], what: str, url: str) -> FabricRegistryError:
        """Why a definition the manifest names is not in memory: what its last
        fetch came to, or PendingError when it has not been fetched."""
        with self.cache_lock:
            last = self._fetch_failures.get(key)
        if last is not None:
            return last
        return PendingError(
            f"{what} is named by manifest v{self.manifest_version} and has not been "
            f"fetched from {url}"
        )

    async def _fetch_cap_and_footprint(self, urn: str, normalized_urn: str, defver: int) -> Cap:
        cap = await self._fetch_cap_from_registry(urn, defver)

        referenced = self._collect_referenced_media_urns(cap)
        for reference, media_urn in referenced:
            with self.cache_lock:
                already_cached = media_urn in self.cached_specs
            if already_cached:
                continue
            if media_urn not in self.manifest.media:
                raise NotFoundError(self._unpublished_shape_line(normalized_urn, reference, media_urn))
            await self._fetch_media_def_atomic(media_urn)

        # Every dim the cap names, at its pinned version, with the value named.
        await self._ensure_dims_cached(f"cap '{normalized_urn}'", cap.dims)

        # All referenced media defs and dims landed — now cache the cap.
        self._save_cap_to_cache(cap)
        with self.cache_lock:
            self.cached_caps[normalize_cap_urn(cap.urn_string())] = cap
        return cap

    async def _fetch_media_def_atomic(self, urn: str) -> StoredMediaDef:
        """Fetch a media def at its pinned defver and cache it only once
        every dim it names is cached (see ``_ensure_dims_cached``)."""
        normalized_urn = normalize_media_urn(urn)
        defver = self._media_defver(normalized_urn)
        return await self._noting(
            ("media", normalized_urn, defver),
            self._fetch_media_def_and_dims(urn, normalized_urn, defver),
        )

    async def _fetch_media_def_and_dims(
        self, urn: str, normalized_urn: str, defver: int
    ) -> StoredMediaDef:
        spec = await self._fetch_media_def_from_registry(urn, defver)
        await self._ensure_dims_cached(f"media def '{normalized_urn}'", spec.dims)
        self._save_media_def_to_cache(spec)
        with self.cache_lock:
            self.cached_specs[normalize_media_urn(spec.urn)] = spec
        return spec

    # -------------------------------------------------------------------------
    # Public cap API
    # -------------------------------------------------------------------------

    async def get_cap(self, urn: str) -> Cap:
        """Get a cap by URN or alias. Hits in-memory cache, then network.

        ``urn`` may be a cap URN (``cap:...``) or an alias (a colon-free
        token). An alias is resolved first; because this is the typed cap
        boundary, an alias whose target is not a cap URN is a hard error.
        """
        if is_alias_token(urn):
            target = await self.resolve_alias_typed(urn, ALIAS_TARGET_CAP)
            return await self.get_cap(target)

        normalized_urn = normalize_cap_urn(urn)
        with self.cache_lock:
            cached = self.cached_caps.get(normalized_urn)
        if cached is not None:
            return cached
        # The manifest answers first: a cap it does not name is absent,
        # offline or not.
        self._cap_defver(normalized_urn)

        if self._offline:
            raise NetworkBlockedError(
                f"Network access blocked while offline: cannot fetch cap {urn!r}"
            )

        return await self._fetch_cap_atomic(urn)

    async def get_caps(self, urns: List[str]) -> List[Cap]:
        return [await self.get_cap(u) for u in urns]

    async def get_cached_caps(self) -> List[Cap]:
        with self.cache_lock:
            return list(self.cached_caps.values())

    async def manifest_caps(self) -> List[Cap]:
        """Every cap the pinned manifest names — the whole capability graph of
        the fabric — in URN order.

        The caps not in memory yet are fetched, :data:`CAP_FETCHES_AT_ONCE` at
        a time, each with the media definitions and dims it names, and kept in
        this manifest version's cache; a later call, and a later command
        reading the same cache, fetches nothing. What it answers never depends
        on what earlier commands happened to fetch.

        A cap that cannot be had fails the call with a CapsError naming each
        one and why (a refused or unanswered fetch, a definition the registry
        does not hold, a fetch blocked offline): an answer from part of the
        fabric's caps would be a wrong answer."""
        with self.cache_lock:
            named = list(self.manifest.caps)
            missing = [urn for urn in named if urn not in self.cached_caps]

        gate = asyncio.Semaphore(CAP_FETCHES_AT_ONCE)

        async def fetch(urn: str) -> Cap:
            async with gate:
                if self._offline:
                    raise NetworkBlockedError(
                        f"Network access blocked while offline: cannot fetch cap {urn!r}"
                    )
                return await self._fetch_cap_atomic(urn)

        results = await asyncio.gather(*(fetch(urn) for urn in missing), return_exceptions=True)
        failures: List[str] = []
        failed: Set[str] = set()
        for urn, result in zip(missing, results):
            if isinstance(result, FabricRegistryError):
                failures.append(f"{urn}: {result}")
                failed.add(urn)
            elif isinstance(result, BaseException):
                # Anything but a registry's answer is a defect, raised as it is.
                raise result

        caps: List[Cap] = []
        with self.cache_lock:
            for urn in named:
                cached = self.cached_caps.get(urn)
                if cached is not None:
                    caps.append(cached)
                elif urn not in failed:
                    failures.append(f"{urn}: it was fetched and is not in the cap cache")
        if failures:
            failures.sort()
            raise CapsError(
                f"{len(failures)} of the {len(named)} caps of manifest v{self.manifest_version} "
                f"could not be loaded, so the fabric's capabilities are not all known: "
                f"{'; '.join(failures)}"
            )
        caps.sort(key=lambda cap: str(cap.urn))
        return caps

    def get_cached_cap(self, urn: str) -> Cap:
        """Synchronous in-memory lookup; never touches the network.

        The cap, or raises why it is not at hand: NotFoundError when the
        registry's answer is that it has no such cap (the pinned manifest does
        not name it, or its fetch was answered 404); FetchFailedError when its
        last fetch was refused or got no answer, with the URL, the status and
        the manifest version; PendingError when it has not been fetched; and
        ParseError when the URN does not parse."""
        normalized_urn = normalize_cap_urn(urn)
        with self.cache_lock:
            cached = self.cached_caps.get(normalized_urn)
        if cached is not None:
            return cached
        defver = self._cap_defver(normalized_urn)
        url, _ = _definition_url_and_cache_path(
            self.cache_dir, self.locations, "caps", normalized_urn, defver
        )
        raise self._not_at_hand(
            ("cap", normalized_urn, defver), f"cap '{normalized_urn}' (defver {defver})", url
        )

    async def cap_exists(self, urn: str) -> bool:
        """Whether the registry holds the cap (cached or online): False only
        when its answer is that it has none. A fetch that was refused or got
        no answer says nothing about whether the cap exists, and raises."""
        try:
            await self.get_cap(urn)
            return True
        except (NotFoundError, ParseError):
            return False

    async def validate_cap(self, cap: Cap) -> None:
        """Validate a local cap against its canonical definition."""
        canonical_cap = await self.get_cap(cap.urn_string())
        canonical_alias_set = set(canonical_cap.aliases)
        unknown = [a for a in cap.aliases if a not in canonical_alias_set]
        if unknown:
            raise ValidationError(
                f"Alias mismatch: {unknown} not among the fabric cap's aliases {canonical_cap.aliases}"
            )
        if cap.is_abstract != canonical_cap.is_abstract:
            raise ValidationError(
                f"Abstract-flag mismatch. Local: {cap.is_abstract}, Canonical: {canonical_cap.is_abstract}"
            )
        local_stdin = cap.get_stdin_media_urn()
        canonical_stdin = canonical_cap.get_stdin_media_urn()
        if local_stdin != canonical_stdin:
            raise ValidationError(
                f"stdin mismatch. Local: {local_stdin}, Canonical: {canonical_stdin}"
            )

    # -------------------------------------------------------------------------
    # Public media-def API
    # -------------------------------------------------------------------------

    async def get_media_def(self, urn: str) -> StoredMediaDef:
        """Get a media def by URN or alias.

        ``urn`` may be a media URN (``media:...``) or an alias (a colon-free
        token). An alias is resolved first; because this is the typed media
        boundary, an alias whose target is not a media URN is a hard error.
        """
        if is_alias_token(urn):
            target = await self.resolve_alias_typed(urn, ALIAS_TARGET_MEDIA)
            return await self.get_media_def(target)

        normalized_urn = normalize_media_urn(urn)
        with self.cache_lock:
            cached = self.cached_specs.get(normalized_urn)
        if cached is not None:
            return cached
        # The manifest answers first: a media def it does not name is absent,
        # offline or not.
        self._media_defver(normalized_urn)

        if self._offline:
            raise NetworkBlockedError(
                f"Network access blocked while offline: cannot fetch media def {urn!r}"
            )

        return await self._fetch_media_def_atomic(urn)

    async def get_media_defs(self, urns: List[str]) -> List[StoredMediaDef]:
        return [await self.get_media_def(u) for u in urns]

    async def get_cached_media_defs(self) -> List[StoredMediaDef]:
        with self.cache_lock:
            return list(self.cached_specs.values())

    def manifest_media_urns(self) -> List[MediaUrn]:
        """Every media URN the pinned manifest publishes a definition for, in
        no particular order. Nothing is fetched: the definitions themselves are
        had with :meth:`get_media_def`. An entry that is no media URN is a
        ParseError naming it."""
        with self.cache_lock:
            published = list(self.manifest.media)
        urns: List[MediaUrn] = []
        for urn in published:
            try:
                urns.append(MediaUrn.from_string(urn))
            except Exception as e:
                raise ParseError(
                    f"the manifest publishes media '{urn}', which is not a media URN: {e}"
                ) from e
        return urns

    def get_cached_media_def(self, urn: str) -> StoredMediaDef:
        """Synchronous in-memory lookup; never touches the network: the media
        def, or raises why it is not at hand, as ``get_cached_cap`` says."""
        normalized_urn = normalize_media_urn(urn)
        with self.cache_lock:
            cached = self.cached_specs.get(normalized_urn)
        if cached is not None:
            return cached
        defver = self._media_defver(normalized_urn)
        url, _ = _definition_url_and_cache_path(
            self.cache_dir, self.locations, "media", normalized_urn, defver
        )
        raise self._not_at_hand(
            ("media", normalized_urn, defver),
            f"media def '{normalized_urn}' (defver {defver})",
            url,
        )

    def get_cached_shape_defs(self, urn: str) -> List[StoredMediaDef]:
        """The cached definitions a media URN resolves to: the definition of
        each shape of its base, in the shapes' order. A URN naming one kind
        gives one; ``media:enc=utf8;text=prose|pip-requirements;!ext`` gives
        the prose definition and the pip requirements definition. A shape not
        at hand is what :meth:`get_cached_media_def` says of it; a URN that
        does not parse is a ``ParseError`` naming it."""
        try:
            parsed = MediaUrn.from_string(urn)
        except Exception as e:
            raise ParseError(f"malformed media URN '{urn}': {e}") from e
        return [
            self.get_cached_media_def(shape.to_string())
            for shape in parsed.reference_base().splits()
        ]

    def get_cached_media_title(self, urn: str) -> str:
        """The title of a media URN, as a cap side is titled: the title of
        each definition it resolves to (:meth:`get_cached_shape_defs`), joined
        by " or "."""
        return " or ".join(definition.title for definition in self.get_cached_shape_defs(urn))

    async def media_def_exists(self, urn: str) -> bool:
        """Whether the registry holds the media def (cached or online), as
        ``cap_exists`` answers it."""
        try:
            await self.get_media_def(urn)
            return True
        except (NotFoundError, ParseError):
            return False

    async def file_media_for_extension(self, extension: str) -> List[StoredMediaDef]:
        """The file media types a file with this extension can be: every
        definition in the pinned manifest whose URN carries the ``ext=``
        file-type tag and whose ``extensions`` list the extension (any case),
        in the structural order of their URNs (``MediaUrn.structural_cmp``),
        each once up to equivalence. Empty when the fabric declares no file
        type for it.

        The first call loads every file media definition the manifest names
        (those not cached yet are fetched at once, 16 at a time, and kept in
        this manifest version's cache); later calls answer from memory. A
        definition that cannot be had fails the call with a FileTypesError
        naming each one and why: an answer from part of the fabric's file
        types would be a wrong answer."""
        index = await self._file_media_index()
        return list(index.get(extension.lower(), []))

    async def file_type_bookends(self) -> List[MediaUrn]:
        """The fabric's file types that are bookends: every media definition
        the pinned manifest publishes with an ``ext`` tag that lists file
        extensions (``StoredMediaDef.is_bookend``), the types a file is
        detected as, in the structural order of their URNs
        (``MediaUrn.structural_cmp``), each once up to equivalence. They are
        loaded as
        :meth:`file_media_for_extension` loads them, so a definition that
        cannot be had fails the call, naming each one and why. A definition
        that lists extensions and carries no ``ext`` tag is a bookend too, and
        is not among them. Mirrors Rust ``file_type_bookends``."""
        index = await self._file_media_index()
        bookends: Dict[str, MediaUrn] = {}
        for defs in index.values():
            for definition in defs:
                try:
                    urn = MediaUrn.from_string(definition.urn)
                except Exception as e:
                    raise ParseError(
                        f"the media definition '{definition.urn}' is not a media URN: {e}"
                    ) from e
                bookends[str(urn)] = urn
        ordered = sorted(bookends.values(), key=functools.cmp_to_key(MediaUrn.structural_cmp))
        kept: List[MediaUrn] = []
        for urn in ordered:
            if not (kept and kept[-1].is_equivalent(urn)):
                kept.append(urn)
        return kept

    async def _live_defs(self) -> List[Tuple[str, str, str, str]]:
        """Every live definition the pinned manifest declares: media
        definitions in the live reference family (``is_live_feed``) with the
        content their feed carries (``metadata.content``) and the way it runs
        (``metadata.direction``: ``in`` for a live source, ``out`` for a live
        output). Read from the manifest's media listing, never the cache alone:
        no cap names a live reference, so nothing else loads them. Each
        definition is had through :meth:`get_media_def`. ``(reference_urn,
        content_urn, title, direction)``, sorted by reference. The live feeds
        are read from the manifest's media index, read once for the manifest
        (:meth:`_media_index_locked`). A live definition without a content
        pairing, or that says no direction or another than ``in`` or ``out``,
        is a fabric defect and an error naming it, and so is a manifest entry
        that is no media URN. Mirrors Rust ``live_defs``."""
        with self.cache_lock:
            live = [urn for urn, _ in self._media_index_locked().live_feeds]
        defs: List[Tuple[str, str, str, str]] = []
        for urn in live:
            spec = await self.get_media_def(urn)
            metadata = spec.metadata if isinstance(spec.metadata, dict) else {}
            content = metadata.get("content")
            if not isinstance(content, str):
                raise CacheError(
                    f"live media def '{spec.urn}' declares no metadata.content pairing — a live "
                    "reference is unusable without the content urn its feed carries; fix the "
                    "fabric definition"
                )
            try:
                MediaUrn.from_string(content)
            except Exception as e:
                raise CacheError(
                    f"live media def '{spec.urn}' has an unparseable metadata.content '{content}': {e}"
                ) from e
            direction = metadata.get("direction")
            if direction not in ("in", "out"):
                shown = "absent" if "direction" not in metadata else json.dumps(direction)
                raise CacheError(
                    f"live media def '{spec.urn}' says no direction its feed runs: "
                    f"metadata.direction is {shown}, where it is 'in' or 'out'"
                )
            defs.append((spec.urn, content, spec.title, direction))
        return sorted(defs)

    async def live_source_defs(self) -> List[Tuple[str, str, str]]:
        """Every live source the pinned manifest declares (:meth:`_live_defs`
        whose direction is ``in``): ``(reference_urn, content_urn, title)``,
        the content what a resolved feed delivers and what a plan begins on as
        a sequence, sorted by reference. Mirrors Rust ``live_source_defs``."""
        return [(urn, content, title) for urn, content, title, direction in await self._live_defs() if direction == "in"]

    async def live_output_defs(self) -> List[Tuple[str, str, str]]:
        """Every live output the pinned manifest declares (:meth:`_live_defs`
        whose direction is ``out``): ``(reference_urn, content_urn, title)``,
        the content what the output takes, sorted by reference. Mirrors Rust
        ``live_output_defs``."""
        return [(urn, content, title) for urn, content, title, direction in await self._live_defs() if direction == "out"]

    def _media_index_locked(self) -> MediaIndex:
        """The pinned manifest's media index (:class:`MediaIndex`), with
        ``cache_lock`` held: read from it the first time it is asked for
        (:func:`media_index_of`, which keeps it beside the manifest file), and
        from memory after. Mirrors Rust ``FabricRegistry::media_index``."""
        if self._media_index is None:
            self.media_index_reads += 1
            self._media_index = media_index_of(self.cache_dir, self.manifest_file, self.manifest)
        return self._media_index

    def _manifest_media_changed_locked(self) -> None:
        """After a test helper changed the pinned manifest's media, with
        ``cache_lock`` held: the manifest is no longer the file it was read
        from, and what was read from its media (the media index, the file
        media loaded by it, and the ends-on answers) is no longer its own."""
        self.manifest_file = None
        self._media_index = None
        self._file_media = None
        self._published_ends = None

    def nodes_ending_on_published(self, nodes: Iterable[MediaUrn]) -> Dict[MediaUrn, List[MediaUrn]]:
        """Each of ``nodes`` that ends on the media the pinned manifest
        publishes, with what the proved model's ``endsOn`` answers for it: for
        each of its parts, the first published definition the same as it,
        read complete, in structural order. ``media:`` takes anything and
        names no definition, so it is not among them.

        The answers are worked out once per node for the manifest this
        registry is pinned at, and kept beside its manifest file
        (:func:`published_ends_of`): a node asked about before, by this
        program or an earlier one, is answered without reading the manifest's
        media at all. A manifest entry that is no media URN is a ParseError,
        and kept answers that cannot be read a CacheError, naming them.
        Mirrors Rust ``FabricRegistry::nodes_ending_on_published``."""
        with self.cache_lock:
            self._published_ends, ending = published_ends_of(
                self.cache_dir, self.manifest_file, self.manifest, self._published_ends, nodes
            )
            return ending

    async def _file_media_index(self) -> Dict[str, List[StoredMediaDef]]:
        with self.cache_lock:
            loaded = self._file_media
        if loaded is not None:
            return loaded
        async with self._file_media_loading:
            with self.cache_lock:
                loaded = self._file_media
                if loaded is not None:
                    return loaded
                file_types = self._media_index_locked().file_types
                defs: List[StoredMediaDef] = []
                missing: List[Tuple[str, int]] = []
                for urn, defver in file_types:
                    cached = self.cached_specs.get(urn)
                    if cached is not None:
                        defs.append(cached)
                    else:
                        missing.append((urn, defver))

            gate = asyncio.Semaphore(FILE_MEDIA_FETCHES_AT_ONCE)

            async def fetch(urn: str, defver: int) -> StoredMediaDef:
                async with gate:
                    if self._offline:
                        raise NetworkBlockedError(
                            f"Network access blocked while offline: cannot fetch media def {urn!r}"
                        )
                    return await self._noting(
                        ("media", urn, defver), self._fetch_media_def_and_dims(urn, urn, defver)
                    )

            results = await asyncio.gather(
                *(fetch(urn, defver) for urn, defver in missing), return_exceptions=True
            )
            failures: List[str] = []
            for (urn, _), result in zip(missing, results):
                if isinstance(result, FabricRegistryError):
                    failures.append(f"{urn}: {result}")
                elif isinstance(result, BaseException):
                    # Anything but a registry's answer is a defect, raised as
                    # it is.
                    raise result
                else:
                    defs.append(result)
            if failures:
                failures.sort()
                raise FileTypesError(
                    f"{len(failures)} of the {len(failures) + len(defs)} file media types of "
                    f"manifest v{self.manifest_version} could not be loaded, so no file's type "
                    f"can be told from its extension: {'; '.join(failures)}"
                )

            index: Dict[str, List[StoredMediaDef]] = {}
            for spec in defs:
                for ext in spec.extensions:
                    index.setdefault(ext.lower(), []).append(spec)
            for ext, specs in index.items():
                index[ext] = _in_structural_order(specs)
            with self.cache_lock:
                self._file_media = index
            return index

    # -------------------------------------------------------------------------
    # Public alias API
    # -------------------------------------------------------------------------

    async def get_alias(self, name: str) -> StoredAlias:
        """Fetch the full StoredAlias for a name (cache-first, then network).
        The name is normalized; a malformed name is a hard ValidationError."""
        try:
            normalized = normalize_alias_name(name)
        except ValueError as e:
            raise ValidationError(f"invalid alias name: {e}")
        with self.cache_lock:
            cached = self.cached_aliases.get(normalized)
        if cached is not None:
            return cached
        # The manifest answers first: an alias it does not name is absent,
        # offline or not.
        defver = self._alias_defver(normalized)
        if self._offline:
            raise NetworkBlockedError(
                f"Network access blocked while offline: cannot fetch alias {name!r}"
            )
        alias = await self._noting(
            ("alias", normalized, defver), self._fetch_alias_from_registry(normalized, defver)
        )
        self._save_alias_to_cache(alias)
        with self.cache_lock:
            self.cached_aliases[alias.name] = alias
        return alias

    async def resolve_alias(self, name: str) -> str:
        """Resolve an alias to the cap or media URN it points at (untyped):
        returns whatever the alias targets."""
        alias = await self.get_alias(name)
        return alias.target

    async def resolve_alias_typed(self, name: str, expected: Optional[str]) -> str:
        """Resolve an alias and assert its target kind. If ``expected`` is
        ALIAS_TARGET_CAP/ALIAS_TARGET_MEDIA and the resolved target is the
        other kind, fail hard. ``None`` accepts either kind."""
        alias = await self.get_alias(name)
        actual = classify_alias_target(alias.target)
        if actual is None:
            raise ValidationError(
                f"alias '{alias.name}' target '{alias.target}' is neither a cap nor a media URN"
            )
        if expected is not None and actual != expected:
            raise ValidationError(
                f"alias '{alias.name}' resolves to a {actual} URN ('{alias.target}') "
                f"but a {expected} was required here"
            )
        return alias.target

    def resolve_alias_cached(self, name: str) -> Optional[str]:
        """Synchronous, in-memory-only alias resolution.

        The target URN when the alias is in memory. None when the registry
        has no alias by this name: the pinned manifest does not name it, or
        the name is not one an alias can have. An alias the manifest names
        that is not in memory raises: what its last fetch came to (a refusal
        is reported as itself), or PendingError when it has not been fetched
        — it exists, so it is never reported as undefined."""
        try:
            normalized = normalize_alias_name(name)
        except ValueError:
            return None
        with self.cache_lock:
            alias = self.cached_aliases.get(normalized)
        if alias is not None:
            return alias.target
        try:
            defver = self._alias_defver(normalized)
        except NotFoundError:
            return None
        url, _ = _definition_url_and_cache_path(
            self.cache_dir, self.locations, "aliases", normalized, defver
        )
        raise self._not_at_hand(
            ("alias", normalized, defver), f"alias '{normalized}' (defver {defver})", url
        )

    # -------------------------------------------------------------------------
    # Public dim API
    # -------------------------------------------------------------------------

    async def get_dim(self, name: str) -> StoredDim:
        """Fetch a dim's definition — its title, documentation and values,
        each value with its own — by name (cache-first, then network), at the
        version the pinned manifest names. A string that is no dim name is a
        ValidationError; a name the manifest does not list is a NotFoundError,
        decided before any fetch."""
        if not is_dim_name(name):
            raise ValidationError(f"'{name}' is not a dim name")
        cached = self.get_cached_dim(name)
        if cached is not None:
            return cached
        defver = self._dim_defver(name)
        return await self._fetch_one_dim(name, defver)

    def get_cached_dim(self, name: str) -> Optional[StoredDim]:
        """Synchronous, in-memory-only dim lookup. Every dim a cached cap or
        media def names is cached with it, so a reader holding a definition
        from this registry finds its dims here."""
        with self.cache_lock:
            return self.cached_dims.get(name)

    # -------------------------------------------------------------------------
    # Offline / cache control
    # -------------------------------------------------------------------------

    def set_offline(self, offline: bool) -> None:
        self._offline = offline

    def clear_cache(self) -> None:
        """Invalidate every cache of this registry's manifest version: the
        in-memory maps and its whole folder on disk, INCLUDING the manifest.
        After this a freshly constructed registry re-fetches the manifest and
        every body from the network. The folders of the layout before
        per-version folders are removed with it (:func:`clear_cache_folder`)."""
        with self.cache_lock:
            self.cached_caps.clear()
            self.cached_specs.clear()
            self.cached_aliases.clear()
            self.cached_dims.clear()
            self._file_media = None
        clear_cache_folder(self.cache_dir)

    @classmethod
    async def clear_cache_of(cls, config: RegistryConfig, manifest_version: int) -> Path:
        """Clear the disk cache of manifest ``manifest_version`` of the
        registry ``config`` names, without opening a registry on it — so a
        cache holding a corrupt entry, which a registry refuses to open, can
        still be cleared. The registry's charter is the stored one, else
        fetched, as a registry finds it. Answers the folder cleared."""
        capdag_cache = cls._capdag_cache_root()
        if HTTPX_AVAILABLE:
            async with httpx.AsyncClient(timeout=10.0) as client:
                charter = await _resolve_charter(client, capdag_cache, config.anchor)
        else:
            charter = await _resolve_charter(None, capdag_cache, config.anchor)
        cache_dir = cache.version_dir(capdag_cache / charter.slug, manifest_version)
        clear_cache_folder(cache_dir)
        return cache_dir

    # -------------------------------------------------------------------------
    # Identity cap (mandatory)
    # -------------------------------------------------------------------------

    def ensure_identity_cap(self) -> None:
        """Seed the mandatory identity cap into the in-memory cap cache at the
        version the pinned manifest holds it at.

        Idempotent. The identity cap is mandatory in every capability set so
        the resolver's source-to-cap-arg matching can route through identity
        in any notation. It is a fabric cap like any other, so a manifest that
        does not hold it is no capability set this library reads: a
        ValidationError naming it.
        """
        from capdag.standard.caps import identity_cap

        identity = identity_cap()
        normalized_urn = normalize_cap_urn(identity.urn_string())
        with self.cache_lock:
            defver = self.manifest.caps.get(normalized_urn)
            if defver is None:
                raise ValidationError(
                    f"manifest v{self.manifest_version} does not hold the identity cap "
                    f"'{normalized_urn}', which every capability set includes"
                )
            identity.version = defver
            if normalized_urn not in self.cached_caps:
                self.cached_caps[normalized_urn] = identity

    # -------------------------------------------------------------------------
    # Test helpers
    # -------------------------------------------------------------------------

    @classmethod
    def new_for_test(cls, registry_dir: Optional[Path] = None) -> "FabricRegistry":
        """Build an empty registry for tests, pinned at manifest 1, caching
        in ``v1`` of ``registry_dir`` (a fresh temporary folder when none is
        given).

        The mandatory identity cap is auto-installed so the resolver's
        source-to-cap-arg matching can route through identity in any
        notation, matching the production invariant.
        """
        cache_dir = cls._test_cache_dir(registry_dir, 1)
        client = httpx.AsyncClient(timeout=10.0) if HTTPX_AVAILABLE else None
        # Pin at v1 with an empty manifest so test helpers flow caps/media/
        # aliases into the manifest at their declared version (mirrors Rust).
        config = RegistryConfig()
        registry = cls(
            cache_dir, config, publisher_layout_charter(config.anchor), client, 1, cls._test_manifest(1)
        )
        registry.ensure_identity_cap()
        return registry

    @staticmethod
    def _test_manifest(manifest_version: int) -> Manifest:
        """The manifest of a test registry: version ``manifest_version``,
        holding only the identity cap, at defver 1."""
        from capdag.standard.caps import identity_cap

        if manifest_version < 1:
            raise ValueError("a registry is pinned at manifest 1 or later")
        manifest = Manifest.empty(manifest_version)
        manifest.caps[normalize_cap_urn(identity_cap().urn_string())] = 1
        return manifest

    @staticmethod
    def _test_cache_dir(registry_dir: Optional[Path], manifest_version: int) -> Path:
        """The cache folder of manifest ``manifest_version`` under the test
        registry folder ``registry_dir``, made with its kinds' folders."""
        if registry_dir is None:
            from tempfile import mkdtemp

            registry_dir = Path(mkdtemp(prefix="capdag-fabric-test-"))
        cache_dir = cache.version_dir(registry_dir, manifest_version)
        for kind in cache.KIND_FOLDERS:
            (cache_dir / kind).mkdir(parents=True, exist_ok=True)
        return cache_dir

    @classmethod
    def new_for_test_with_config(
        cls, config: RegistryConfig, registry_dir: Optional[Path] = None
    ) -> "FabricRegistry":
        """:meth:`new_for_test` with ``config``."""
        return cls.new_for_test_with_config_and_version(config, 1, registry_dir)

    @classmethod
    def new_for_test_with_config_and_version(
        cls,
        config: RegistryConfig,
        manifest_version: int,
        registry_dir: Optional[Path] = None,
    ) -> "FabricRegistry":
        """A test registry with ``config``, pinned at ``manifest_version``
        with a manifest made in memory holding only the identity cap, caching in ``v<N>`` of
        ``registry_dir`` (a fresh temporary folder when none is given). It
        fetches from the publisher's layout at ``config``'s anchor."""
        cache_dir = cls._test_cache_dir(registry_dir, manifest_version)
        client = httpx.AsyncClient(timeout=10.0) if HTTPX_AVAILABLE else None
        registry = cls(
            cache_dir,
            config,
            publisher_layout_charter(config.anchor),
            client,
            manifest_version,
            cls._test_manifest(manifest_version),
        )
        registry.ensure_identity_cap()
        return registry

    def add_caps_to_cache(self, caps: List[Cap]) -> None:
        """Insert caps directly into the in-memory cache (test helper), each
        keyed by its URN's canonical text.

        Records each cap in the manifest at its version. A cap at version 0
        is one no registry has published (a dev cartridge's, or a test
        fixture's); it is recorded at the pinned manifest version, the
        snapshot it now belongs to."""
        with self.cache_lock:
            for cap in caps:
                if cap.version == 0:
                    cap.version = self.manifest_version
                urn = cap.urn.to_string()
                self.cached_caps[urn] = cap
                self.manifest.caps[urn] = cap.version

    def list_cap_in_manifest_for_test(self, urn: str, defver: int) -> None:
        """Name a cap in the manifest without caching it: a test registry then
        fetches it from the registry's location when it is first needed (test
        helper)."""
        normalized = normalize_cap_urn(urn)
        with self.cache_lock:
            self.manifest.caps[normalized] = defver

    def list_media_in_manifest_for_test(self, urn: str, defver: int) -> None:
        """Name a media definition in the manifest without caching it: a test
        registry then fetches it from the registry's location when it is
        first needed (test helper)."""
        normalized = normalize_media_urn(urn)
        with self.cache_lock:
            self.manifest.media[normalized] = defver
            self._manifest_media_changed_locked()

    def add_spec(self, spec: StoredMediaDef) -> None:
        """Insert a media def directly into the in-memory cache (test helper),
        keyed by its URN's canonical text.

        Records the spec in the manifest. A spec at version 0 is recorded at
        the pinned manifest version, as :meth:`add_caps_to_cache` records a
        cap. A spec whose URN does not parse is refused with ``ParseError``,
        naming it, and nothing is cached.
        """
        normalized = normalize_media_urn(spec.urn)
        with self.cache_lock:
            if spec.version == 0:
                spec.version = self.manifest_version
            self.cached_specs[normalized] = spec
            self.manifest.media[normalized] = spec.version
            self._manifest_media_changed_locked()

    def display_alias_for_urn(self, urn: str) -> Optional[str]:
        """Reverse-resolve a cap or media URN to its display alias name.

        The query URN is canonicalised by kind first (cap vs media, via the
        same classifier the alias publisher uses for targets), so a
        non-canonical query (different tag order, redundant whitespace) that
        would otherwise miss still resolves. A URN that is neither a cap nor a
        media URN, or that fails to parse, returns ``None`` (it cannot have an
        alias).

        When multiple aliases target the same URN, the winner is the SHORTEST
        name, ties broken alphabetically (see :func:`select_display_alias`).
        This is deterministic and stable across processes for a given alias
        set.
        """
        # Canonicalise by kind. classify_alias_target keys off the prefix and
        # is the same classifier the alias publisher uses for targets, so a
        # query and a stored target canonicalise identically.
        kind = classify_alias_target(urn)
        if kind is None:
            return None
        try:
            if kind == ALIAS_TARGET_CAP:
                canonical = normalize_cap_urn(urn)
            else:
                canonical = normalize_media_urn(urn)
        except FabricRegistryError:
            return None
        with self.cache_lock:
            names = [
                alias.name
                for alias in self.cached_aliases.values()
                if alias.target == canonical
            ]
        return select_display_alias(names)

    def cached_cap_aliases(self) -> List[Tuple[str, str]]:
        """All cached aliases whose target is a CAP URN, as ``(name, cap_urn)``
        pairs. Used by the notation editor to offer registered cap aliases as
        wiring completions. Order is unspecified (the caller sorts/filters).
        Synchronous, cache-only — relies on the startup alias prefetch having
        warmed the cache.
        """
        with self.cache_lock:
            return [
                (alias.name, alias.target)
                for alias in self.cached_aliases.values()
                if classify_alias_target(alias.target) == ALIAS_TARGET_CAP
            ]

    def insert_cached_alias_for_test(self, alias: StoredAlias) -> None:
        """Insert an alias directly into the in-memory cache, held and keyed
        under its normalized name, and register its defver in the manifest, bypassing
        the network (test helper). An alias whose name is not an alias name
        is refused with ``ValidationError``, naming it, and nothing is
        cached."""
        try:
            name = normalize_alias_name(alias.name)
        except ValueError as e:
            raise ValidationError(f"invalid alias name: {e}")
        with self.cache_lock:
            self.cached_aliases[name] = StoredAlias(name, alias.target, alias.version)
            self.manifest.aliases[name] = alias.version

    def insert_cached_dim_for_test(self, dim: StoredDim) -> None:
        """Insert a dim directly into the in-memory cache and register its
        defver in the manifest, bypassing the network (test helper). Mirrors
        ``insert_cached_alias_for_test``: a dim whose name is not a dim name
        is refused with ``ValidationError``, naming it, and nothing is
        cached."""
        if not is_dim_name(dim.name):
            raise ValidationError(f"'{dim.name}' is not a dim name")
        with self.cache_lock:
            self.cached_dims[dim.name] = dim
            self.manifest.dims[dim.name] = dim.version
