"""Cartridge repository models and cache service.

Fetches and caches cartridge registry data from configured cartridge repositories.
Provides cartridge suggestions when a cap is unavailable but a cartridge exists
that could provide it.

Wire schema is v7.0: cartridges are partitioned by channel under
`channels.<channel>.cartridges.<id>`. Each cartridge advertises its caps
in `cap_groups` (snake_case key on the wire): its cap definitions exactly
as its manifest declares them, held to the definition rules when the
registry is read. There is no flat `caps` field. URN matching goes through `CapUrn.from_string` and the predicate
methods (`is_equivalent`, `conforms_to`); raw string equality on URNs is
forbidden.
"""

from __future__ import annotations

import json
import sys
from enum import Enum
from functools import cmp_to_key
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Tuple

from capdag.bifaci.manifest import CapGroup
from capdag.cap.definition import Cap
from capdag.cap.validation import validate_cap_definition
from capdag.urn.cap_urn import CapUrn


class CartridgeChannel(str, Enum):
    """Distribution channel for a cartridge entry. Mirrors capdag's
    `CartridgeChannel` and the registry's `channels.<channel>` keys.

    `RELEASE` is the user-facing channel; `NIGHTLY` is the in-flight
    channel. The value is the lowercase string used in the wire format.
    """
    RELEASE = "release"
    NIGHTLY = "nightly"


def _null_as_empty_string(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    raise ValueError(f"expected string or null, got {type(value).__name__}")


# The schema revision of the cartridge registry this build reads
# (schemas/cartridge-registry/v10.json): its cap groups carry each cartridge's
# cap definitions exactly as its manifest declares them, including the dims
# each was built from.
CARTRIDGE_REGISTRY_SCHEMA_VERSION = "10.0"


@dataclass
class CartridgeDistributionInfo:
    """Distribution file info (package). `url` is the absolute URL of
    the package — every consumer downloads from that URL directly.
    There is no derived URL pattern any more.

    `format` is the installer format ("pkg" macOS, "deb"/"rpm" Linux,
    "msi"/"exe" Windows). ``None`` when the manifest does not declare it;
    validation refuses that, and an empty one, by name."""

    name: str
    sha256: str
    size: int
    url: str
    format: Optional[str] = None

    @classmethod
    def from_dict(cls, raw: dict) -> "CartridgeDistributionInfo":
        return cls(
            name=raw["name"],
            sha256=raw["sha256"],
            size=int(raw["size"]),
            url=raw["url"],
            format=None if raw.get("format") is None else str(raw["format"]),
        )


def host_platform() -> str:
    """The platform string ``{os}-{arch}`` of the interpreter that calls
    this, in the exact form the registry uses (``darwin-arm64``,
    ``darwin-x86_64``, ``linux-x86_64``, ``windows-x86_64``).

    Derived from the running platform — the binary literally runs here, so
    this is the authoritative host string for compatibility resolution.
    Single source of truth: every consumer that needs "what am I running
    on?" calls this rather than re-deriving the os/arch mapping.

    `aarch64`/`arm64` are both normalized to `arm64`; an `x86_64`/`amd64`
    machine reports `x86_64`. The os maps macOS→darwin, otherwise the
    lowercase platform system name.
    """
    import platform as _platform

    system = _platform.system().lower()
    if system == "darwin":
        os_name = "darwin"
    elif system == "linux":
        os_name = "linux"
    elif system == "windows":
        os_name = "windows"
    else:
        os_name = system
    machine = _platform.machine().lower()
    if machine in ("aarch64", "arm64"):
        arch = "arm64"
    elif machine in ("x86_64", "amd64"):
        arch = "x86_64"
    else:
        arch = machine
    return f"{os_name}-{arch}"


class CompatStatus(str, Enum):
    """Host-compatibility status of a registry cartridge, resolved against
    a host's platform and the fabric manifest version it is built against.
    Mirrors capdag's `CompatStatus` and the proto
    `CartridgeCompatibilityStatus`."""

    # The latest version has an installable build for this host's platform
    # and fabric manifest — install it.
    COMPATIBLE = "compatible"
    # The latest version has no such build, but an older version does;
    # `resolved_version` names that older version. Install it, mark outdated.
    COMPATIBLE_OUTDATED = "compatible_outdated"
    # No version has such a build. Nothing to install; the reason says
    # whether the platform has no build at all or only builds for other
    # fabric manifests, naming them.
    INCOMPATIBLE = "incompatible"


@dataclass
class CartridgeCompatibilityResolution:
    """The resolved verdict a host attaches to an available cartridge:
    which version and build it installs (if any) and a human reason when it
    is not the latest."""

    status: CompatStatus
    host_platform: str
    # The fabric manifest version the host is built against, which the
    # resolved build records.
    host_fabric_manifest_version: int
    # Newest version that has an installable build for this host (None when
    # Incompatible).
    resolved_version: Optional[str]
    # That version's build for this host (None when Incompatible); its
    # primary package is what the host installs.
    resolved_build: Optional["CartridgeBuild"]
    # What is said of it, set whenever status is not Compatible: the version
    # installed and why it is not the newest, or why nothing is installed.
    reason: Optional[str]
    # The cartridge's newest version, when it is not the one resolved, and why:
    # set exactly when an older one is (CompatibleOutdated). A host that
    # installs the older one says so.
    newest: Optional["PassedOver"] = None


@dataclass(frozen=True)
class PassedOver:
    """The newest version a registry lists of a cartridge, passed over for an
    older one: `reason` is what its nearest build lacks, naming the version."""

    version: str
    reason: str


def _glibc(text: str):
    """The glibc release `text` names ("2.35", or "2.2.5" for the three-part
    names of its early versions), as the install model takes it."""
    from capdag import _formal

    parts = text.split(".") if isinstance(text, str) else []
    if len(parts) not in (2, 3) or not all(part.isascii() and part.isdigit() for part in parts):
        raise CartridgeRepoError(f"{text!r} is not a glibc release, which is two or three numbers, as 2.35")
    return _formal.Glibc(*(int(part) for part in (parts + ["0"])[:3]))


def _glibc_name(glibc) -> str:
    name = f"{glibc.major}.{glibc.minor}"
    return f"{name}.{glibc.patch}" if glibc.patch else name


@dataclass
class CartridgeBuild:
    """A platform-specific build of a cartridge version.

    `fabric_manifest_version` is the fabric manifest version it was built
    against. `packages[]` lists every installer format the build ships, and is the
    only field read for what installs it. ``None`` when the manifest does
    not declare it; validation refuses that by name, and an empty list too.
    The singular `package` a registry writes beside it for installed macOS
    apps is read by no one."""

    platform: str
    packages: Optional[List[CartridgeDistributionInfo]] = None
    # The fabric manifest version this build was built against. A host
    # admits a cartridge only at its own fabric manifest version, so it
    # installs only a build recorded at that version (`resolve_for_host`).
    # ``None`` when the manifest does not declare it; validation refuses
    # that, and 0, naming the build.
    fabric_manifest_version: Optional[int] = None
    # The newest glibc a Linux build asks for, measured when it was published.
    # A host whose system has an older one cannot start the build, so it does
    # not install it (`resolve_for_host`). Every Linux build declares one and
    # no other does; validation refuses either, naming the build.
    glibc: Optional[str] = None

    @classmethod
    def from_dict(cls, raw: dict) -> "CartridgeBuild":
        packages_raw = raw.get("packages")
        return cls(
            platform=raw["platform"],
            fabric_manifest_version=raw.get("fabricManifestVersion"),
            glibc=raw.get("glibc"),
            packages=(
                None
                if packages_raw is None
                else [CartridgeDistributionInfo.from_dict(item) for item in packages_raw]
            ),
        )

    def primary_package(self) -> Optional[CartridgeDistributionInfo]:
        """The installer package the host should use, preferring the
        platform's native format, from `packages[]` alone. ``None`` when the
        build declares no packages or an empty list, which a validated
        manifest never holds."""
        if not self.packages:
            return None
        os = self.platform.split("-")[0] if self.platform else ""
        preference: List[str]
        if os == "darwin":
            preference = ["pkg"]
        elif os == "linux":
            preference = ["deb", "rpm"]
        elif os == "windows":
            preference = ["msi", "exe"]
        else:
            preference = []
        for fmt in preference:
            for pkg in self.packages:
                if pkg.format == fmt:
                    return pkg
        return self.packages[0]


@dataclass
class CartridgeVersionData:
    """A cartridge version's data.

    `notes_url` is the absolute URL of the version's release-notes
    Markdown file, when one was uploaded at publish time. Optional —
    cartridges historically did not ship per-version notes.
    """

    release_date: str
    changelog: List[str] = field(default_factory=list)
    min_app_version: str = ""
    builds: List[CartridgeBuild] = field(default_factory=list)
    notes_url: Optional[str] = None

    @classmethod
    def from_dict(cls, raw: dict) -> "CartridgeVersionData":
        return cls(
            release_date=raw["releaseDate"],
            changelog=list(raw.get("changelog", [])),
            min_app_version=_null_as_empty_string(raw.get("minAppVersion")),
            builds=[CartridgeBuild.from_dict(item) for item in raw.get("builds", [])],
            notes_url=raw.get("notesUrl"),
        )


@dataclass
class CartridgeInfo:
    """A cartridge entry as returned by /api/cartridges.

    The cartridge's capability surface lives in `cap_groups`. There is no
    flat `caps` list and no `homepage` field. `iter_caps()` walks every
    cap across every group in declaration order.

    `channel` is set by the transformer when flattening the channel-
    partitioned registry — every entry knows which channel it lives in.
    """
    id: str
    name: str
    channel: CartridgeChannel
    version: str = ""
    description: str = ""
    author: str = ""
    team_id: str = ""
    signed_at: str = ""
    min_app_version: str = ""
    page_url: str = ""
    categories: List[str] = field(default_factory=list)
    tags: List[str] = field(default_factory=list)
    cap_groups: List[CapGroup] = field(default_factory=list)
    versions: Dict[str, CartridgeVersionData] = field(default_factory=dict)
    available_versions: List[str] = field(default_factory=list)
    # Registry URL this entry was fetched from. Verbatim string — never
    # trimmed, normalized, or re-derived. Identity comparison is byte
    # equality. Defaults to "" for entries constructed without a known
    # registry (e.g. unit fixtures).
    registry_url: str = ""

    @classmethod
    def from_dict(cls, raw: dict) -> "CartridgeInfo":
        versions_raw = raw.get("versions", {})
        channel_raw = raw.get("channel")
        if channel_raw not in ("release", "nightly"):
            raise ValueError(
                f"CartridgeInfo {raw.get('id', '?')}: invalid or missing channel {channel_raw!r}"
            )
        return cls(
            id=raw["id"],
            name=raw["name"],
            channel=CartridgeChannel(channel_raw),
            version=_null_as_empty_string(raw.get("version")),
            description=_null_as_empty_string(raw.get("description")),
            author=_null_as_empty_string(raw.get("author")),
            team_id=_null_as_empty_string(raw.get("teamId")),
            signed_at=_null_as_empty_string(raw.get("signedAt")),
            min_app_version=_null_as_empty_string(raw.get("minAppVersion")),
            page_url=_null_as_empty_string(raw.get("pageUrl")),
            categories=list(raw.get("categories", [])),
            tags=list(raw.get("tags", [])),
            cap_groups=[CapGroup.from_dict(item) for item in raw.get("cap_groups", [])],
            versions={key: CartridgeVersionData.from_dict(value) for key, value in versions_raw.items()},
            available_versions=list(raw.get("availableVersions", [])),
            registry_url=_null_as_empty_string(raw.get("registryUrl")),
        )

    @classmethod
    def from_json(cls, payload: str) -> "CartridgeInfo":
        return cls.from_dict(json.loads(payload))

    def is_signed(self) -> bool:
        return bool(self.team_id and self.signed_at)

    def _build_for_host(
        self, version: str, host_platform: str, host_glibc: Optional[str], host_fabric_manifest_version: int
    ) -> Optional[CartridgeBuild]:
        """The build of `version` a host on `host_platform`, whose system has
        the glibc `host_glibc`, installs at fabric manifest
        `host_fabric_manifest_version`, if that version holds one: for the
        platform, recorded at the host's manifest, with an installer package,
        that the system runs."""
        from capdag import _formal

        has = None if host_glibc is None else _glibc(host_glibc)
        version_data = self.versions.get(version)
        if version_data is None:
            return None
        for build in version_data.builds:
            if (
                build.platform == host_platform
                and build.fabric_manifest_version == host_fabric_manifest_version
                and build.primary_package() is not None
                and _formal.runs(None if build.glibc is None else _glibc(build.glibc), has)
            ):
                return build
        return None

    def resolve_for_host(
        self, host_platform: str, host_glibc: Optional[str], host_fabric_manifest_version: int
    ) -> "CartridgeCompatibilityResolution":
        """Resolve which version and build a host installs: of the versions,
        newest first (`available_versions` is the authoritative newest-first
        ordering), the newest holding a build for `host_platform`, recorded at
        the host's own fabric manifest version, that carries an installer
        package and asks for no newer glibc than the system has
        (`host_glibc`, ``None`` for a system that is not Linux). A host admits a cartridge
        only at its own fabric manifest version, and its system starts only
        what it has the glibc for, so it never installs a build it would
        refuse or could not start. The decision is the proved model's
        (`CapDAG.Registry.Install.resolve`):

          * the version found IS the latest → Compatible
          * it is older than the latest → CompatibleOutdated, naming the
            latest and what its nearest build lacks
          * none holds one → Incompatible, by what the nearest build of all
            lacks: the platform has none this host installs from, or only for
            other manifests, naming them, or each needs a newer glibc, naming
            the least

        "Latest" is the first of `available_versions`. A build
        that records no fabric manifest is read as built for 0, a version no
        host is built against: validation refuses such a build in a
        manifest, so it reaches no host.
        """
        from capdag import _formal

        if host_platform.startswith("linux-") and host_glibc is None:
            raise ValueError("a Linux host names its glibc: whether a build runs on it is never guessed")
        listed = [
            _formal.Listed(
                ver,
                [
                    _formal.Build(
                        build.platform,
                        build.fabric_manifest_version or 0,
                        build.primary_package() is not None,
                        None if build.glibc is None else _glibc(build.glibc),
                    )
                    for build in self.versions[ver].builds
                ],
            )
            for ver in self.available_versions
            if ver in self.versions
        ]
        choice = _formal.resolve(
            listed,
            host_platform,
            host_fabric_manifest_version,
            None if host_glibc is None else _glibc(host_glibc),
        )

        def resolved(status: CompatStatus, version: str, newest: Optional[PassedOver]):
            build = self._build_for_host(version, host_platform, host_glibc, host_fabric_manifest_version)
            if build is None:
                raise AssertionError(
                    f"the install model chose {self.id} v{version}, which holds no installable "
                    f"{host_platform} build for fabric manifest {host_fabric_manifest_version}"
                )
            return CartridgeCompatibilityResolution(
                status=status,
                host_platform=host_platform,
                host_fabric_manifest_version=host_fabric_manifest_version,
                resolved_version=version,
                resolved_build=build,
                reason=None if newest is None else f"{self.id} {version}, not the newest: {newest.reason}",
                newest=newest,
            )

        if isinstance(choice, _formal.ChoiceCurrent):
            return resolved(CompatStatus.COMPATIBLE, choice.version, None)
        if isinstance(choice, _formal.ChoiceOutdated):
            why, newest = choice.why, choice.newest
            if isinstance(why, _formal.MissNoBuild):
                reason = f"{newest} has no build for {host_platform} that this host installs"
            elif isinstance(why, _formal.MissOtherManifests):
                manifests = ", ".join(str(m) for m in why.manifests)
                reason = f"{newest} is for fabric manifest {manifests}, and this host has {host_fabric_manifest_version}"
            else:
                reason = f"{newest} needs glibc {_glibc_name(why.least)} or later, and this system has {host_glibc}"
            return resolved(CompatStatus.COMPATIBLE_OUTDATED, choice.version, PassedOver(newest, reason))
        why = choice.why
        if isinstance(why, _formal.MissNoBuild):
            nothing = f"no version of {self.id} has a build for {host_platform} that this host installs"
        elif isinstance(why, _formal.MissOtherManifests):
            manifests = ", ".join(str(m) for m in why.manifests)
            nothing = (
                f"no version of {self.id} runs here: its builds for {host_platform} are for fabric manifest "
                f"{manifests}, and this host has {host_fabric_manifest_version}"
            )
        else:
            nothing = (
                f"no version of {self.id} runs here: the least any needs is glibc {_glibc_name(why.least)}, "
                f"and this system has {host_glibc}"
            )
        return CartridgeCompatibilityResolution(
            status=CompatStatus.INCOMPATIBLE,
            host_platform=host_platform,
            host_fabric_manifest_version=host_fabric_manifest_version,
            resolved_version=None,
            resolved_build=None,
            reason=nothing,
        )

    def available_platforms(self) -> List[str]:
        platforms = sorted(
            {
                build.platform
                for version in self.versions.values()
                for build in version.builds
            }
        )
        return platforms

    def iter_caps(self) -> Iterator[Cap]:
        """Yield every cap across every cap group in declaration order."""
        for group in self.cap_groups:
            for cap in group.caps:
                yield cap


@dataclass
class CartridgeRegistryResponse:
    cartridges: List[CartridgeInfo]

    @classmethod
    def from_dict(cls, raw: dict) -> "CartridgeRegistryResponse":
        return cls(
            cartridges=[CartridgeInfo.from_dict(item) for item in raw["cartridges"]]
        )

    @classmethod
    def from_json(cls, payload: str) -> "CartridgeRegistryResponse":
        return cls.from_dict(json.loads(payload))


@dataclass
class CartridgeSuggestion:
    cartridge_id: str
    cartridge_name: str
    cartridge_description: str
    cap_urn: str
    cap_title: str
    latest_version: str
    repo_url: str
    page_url: str
    channel: CartridgeChannel


@dataclass
class CartridgeRegistryEntry:
    """A cartridge entry in the v4.0 source-of-truth registry.

    Capability surface lives in `cap_groups`; there is no flat `caps`
    list. The transformer in `CartridgeRepoServer` converts each entry
    into a `CartridgeInfo` for the API response.
    """
    name: str
    description: str
    author: str
    page_url: str = ""
    team_id: str = ""
    min_app_version: str = ""
    cap_groups: List[CapGroup] = field(default_factory=list)
    categories: List[str] = field(default_factory=list)
    tags: List[str] = field(default_factory=list)
    latest_version: str = ""
    versions: Dict[str, CartridgeVersionData] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: dict) -> "CartridgeRegistryEntry":
        versions_raw = raw.get("versions", {})
        return cls(
            name=raw["name"],
            description=raw["description"],
            author=raw["author"],
            page_url=_null_as_empty_string(raw.get("pageUrl")),
            team_id=_null_as_empty_string(raw.get("teamId")),
            min_app_version=_null_as_empty_string(raw.get("minAppVersion")),
            cap_groups=[CapGroup.from_dict(item) for item in raw.get("cap_groups", [])],
            categories=list(raw.get("categories", [])),
            tags=list(raw.get("tags", [])),
            latest_version=raw["latestVersion"],
            versions={key: CartridgeVersionData.from_dict(value) for key, value in versions_raw.items()},
        )


@dataclass
class CartridgeChannelEntries:
    """One channel's cartridges map. Always present in the parent
    registry, possibly empty."""
    cartridges: Dict[str, CartridgeRegistryEntry] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: dict) -> "CartridgeChannelEntries":
        cartridges_raw = raw.get("cartridges", {})
        if not isinstance(cartridges_raw, dict):
            raise ValueError("CartridgeChannelEntries.cartridges must be an object")
        return cls(cartridges={
            key: CartridgeRegistryEntry.from_dict(value)
            for key, value in cartridges_raw.items()
        })


@dataclass
class CartridgeRegistryChannels:
    """Per-channel partitioning of the registry. Both channels are
    always present (possibly empty)."""
    release: CartridgeChannelEntries
    nightly: CartridgeChannelEntries

    @classmethod
    def from_dict(cls, raw: dict) -> "CartridgeRegistryChannels":
        if "release" not in raw or "nightly" not in raw:
            raise ValueError("Registry channels must contain both 'release' and 'nightly'")
        return cls(
            release=CartridgeChannelEntries.from_dict(raw["release"]),
            nightly=CartridgeChannelEntries.from_dict(raw["nightly"]),
        )


# Cartridge registry regime version this implementation speaks: the
# {registry_version} its charter's manifest location is filled with. Any other
# registryVersion is rejected.
CARTRIDGE_REGISTRY_VERSION = 6


@dataclass
class CartridgeRegistry:
    """The cartridge registry (channel-partitioned schema)."""
    schema_version: str
    registry_version: int
    last_updated: str
    #: The registry's anchor — the URL its charter is served under, and the
    #: registry_url every cartridge from it records.
    registry_url: str
    fabric_registry_url: str
    channels: CartridgeRegistryChannels

    @classmethod
    def from_dict(cls, raw: dict) -> "CartridgeRegistry":
        return cls(
            schema_version=raw["schemaVersion"],
            registry_version=raw["registryVersion"],
            last_updated=raw["lastUpdated"],
            registry_url=raw["registryUrl"],
            fabric_registry_url=raw["fabricRegistryUrl"],
            channels=CartridgeRegistryChannels.from_dict(raw["channels"]),
        )

    @classmethod
    def from_json(cls, payload: str) -> "CartridgeRegistry":
        return cls.from_dict(json.loads(payload))


@dataclass
class _CartridgeRepoCache:
    """Cached cartridge data keyed by `(channel, id)` so the same id can
    independently coexist in both channels with different metadata."""
    cartridges: Dict[Tuple[CartridgeChannel, str], CartridgeInfo]
    cap_to_cartridges: Dict[str, List[Tuple[CartridgeChannel, str]]]
    last_updated: float
    repo_url: str


class CartridgeRepoError(ValueError):
    pass


def compare_versions(a: str, b: str) -> int:
    """Order two cartridge version strings by their dotted numeric parts,
    returning -1, 0 or 1; a missing part counts as 0 and a part that is not a
    number is skipped. The one order cartridge versions have: the registry's
    latest, and the installed version a host attaches
    (:func:`capdag.bifaci.cartridge_discovery.newest_version_dir`)."""
    parts_a = [int(part) for part in a.split(".") if part.isdigit()]
    parts_b = [int(part) for part in b.split(".") if part.isdigit()]
    max_len = max(len(parts_a), len(parts_b))
    for index in range(max_len):
        num_a = parts_a[index] if index < len(parts_a) else 0
        num_b = parts_b[index] if index < len(parts_b) else 0
        if num_a < num_b:
            return -1
        if num_a > num_b:
            return 1
    return 0


class CartridgeRepoServer:
    """Transforms a validated channel-partitioned registry into flat API
    responses, preserving channel provenance."""

    def __init__(self, registry: CartridgeRegistry):
        if registry.schema_version != CARTRIDGE_REGISTRY_SCHEMA_VERSION:
            raise CartridgeRepoError(
                f"Unsupported registry schema version: {registry.schema_version}. "
                f"Required: {CARTRIDGE_REGISTRY_SCHEMA_VERSION}"
            )
        if registry.registry_version != CARTRIDGE_REGISTRY_VERSION:
            raise CartridgeRepoError(
                f"Unsupported cartridge registry version: {registry.registry_version}. "
                f"This build speaks v{CARTRIDGE_REGISTRY_VERSION}."
            )
        if not registry.registry_url:
            raise CartridgeRepoError(
                "Cartridge registry manifest is missing registryUrl (the registry's anchor)"
            )
        # A cartridge registry must declare the fabric its caps resolve against.
        # The consuming client cross-checks this equals its own fabric (so all
        # registries share one fabric); here we require it is at least present.
        if not registry.fabric_registry_url:
            raise CartridgeRepoError(
                "Cartridge registry manifest is missing fabricRegistryUrl (the fabric its caps resolve against)"
            )
        # A registry is bytes another program wrote: every definition in it is
        # held to the definition rules before anything routes by it, as a
        # cartridge's own manifest is.
        for channel, entries in (
            ("release", registry.channels.release.cartridges),
            ("nightly", registry.channels.nightly.cartridges),
        ):
            for cartridge_id in sorted(entries):
                for group in entries[cartridge_id].cap_groups:
                    for cap in group.caps:
                        try:
                            validate_cap_definition(cap)
                        except Exception as exc:
                            raise CartridgeRepoError(f"cartridge {cartridge_id} ({channel}): {exc}") from exc
        self.registry = registry

    @staticmethod
    def _validate_version_data(
        cartridge_id: str,
        channel: CartridgeChannel,
        version: str,
        version_data: CartridgeVersionData,
    ) -> None:
        if not version_data.builds:
            raise CartridgeRepoError(
                f"Cartridge {cartridge_id} ({channel.value}) v{version}: no builds"
            )
        for index, build in enumerate(version_data.builds):
            if not build.platform:
                raise CartridgeRepoError(
                    f"Cartridge {cartridge_id} ({channel.value}) v{version}: build[{index}] missing platform"
                )
            where = f"Cartridge {cartridge_id} ({channel.value}) v{version}: build[{index}] ({build.platform})"
            if build.fabric_manifest_version is None:
                raise CartridgeRepoError(f"{where} declares no `fabricManifestVersion`")
            if (
                not isinstance(build.fabric_manifest_version, int)
                or isinstance(build.fabric_manifest_version, bool)
                or build.fabric_manifest_version < 0
            ):
                raise CartridgeRepoError(
                    f"{where} declares `fabricManifestVersion` {build.fabric_manifest_version!r}, "
                    "which is not a manifest version"
                )
            if build.fabric_manifest_version == 0:
                raise CartridgeRepoError(
                    f"{where} records fabric manifest 0, which names no manifest; a build is "
                    "built against manifest 1 or later"
                )
            if build.platform.startswith("linux-"):
                if build.glibc is None:
                    raise CartridgeRepoError(
                        f"{where} declares no `glibc`: a Linux build says the newest one it asks for"
                    )
                try:
                    _glibc(build.glibc)
                except CartridgeRepoError as error:
                    raise CartridgeRepoError(f"{where} declares `glibc` {error}") from error
            elif build.glibc is not None:
                raise CartridgeRepoError(
                    f"{where} declares `glibc` {build.glibc}, which only a Linux build asks for"
                )
            if build.packages is None:
                raise CartridgeRepoError(f"{where} declares no `packages`")
            if not build.packages:
                raise CartridgeRepoError(f"{where} ships no packages")
            for position, package in enumerate(build.packages):
                if not package.name:
                    raise CartridgeRepoError(f"{where} package[{position}] missing name")
                if package.format is None:
                    raise CartridgeRepoError(f"{where} package[{position}] declares no `format`")
                if not package.format:
                    raise CartridgeRepoError(f"{where} package[{position}] ({package.name}) missing format")

    def _channel_entries(self, channel: CartridgeChannel) -> Dict[str, CartridgeRegistryEntry]:
        if channel is CartridgeChannel.RELEASE:
            return self.registry.channels.release.cartridges
        if channel is CartridgeChannel.NIGHTLY:
            return self.registry.channels.nightly.cartridges
        raise CartridgeRepoError(f"Invalid channel {channel!r}")

    def _entry_to_cartridge_info(
        self,
        channel: CartridgeChannel,
        cartridge_id: str,
        entry: CartridgeRegistryEntry,
    ) -> CartridgeInfo:
        latest_version = entry.latest_version
        version_data = entry.versions.get(latest_version)
        if version_data is None:
            raise CartridgeRepoError(
                f"Cartridge {cartridge_id} ({channel.value}): latestVersion {latest_version} not found in versions"
            )
        self._validate_version_data(cartridge_id, channel, latest_version, version_data)
        available_versions = sorted(
            entry.versions.keys(),
            key=cmp_to_key(lambda a, b: compare_versions(b, a)),
        )
        return CartridgeInfo(
            id=cartridge_id,
            name=entry.name,
            channel=channel,
            version=latest_version,
            description=entry.description,
            author=entry.author,
            team_id=entry.team_id,
            signed_at=version_data.release_date,
            min_app_version=version_data.min_app_version or entry.min_app_version,
            page_url=entry.page_url,
            categories=list(entry.categories),
            tags=list(entry.tags),
            cap_groups=list(entry.cap_groups),
            versions=dict(entry.versions),
            available_versions=available_versions,
        )

    def transform_to_cartridge_array(self) -> List[CartridgeInfo]:
        """Walk both channels and emit a flat list of CartridgeInfo —
        release entries first, then nightly."""
        out: List[CartridgeInfo] = []
        for channel in (CartridgeChannel.RELEASE, CartridgeChannel.NIGHTLY):
            for cartridge_id, entry in self._channel_entries(channel).items():
                out.append(self._entry_to_cartridge_info(channel, cartridge_id, entry))
        return out

    def get_cartridges(self) -> CartridgeRegistryResponse:
        return CartridgeRegistryResponse(cartridges=self.transform_to_cartridge_array())

    def get_cartridge_by_id(
        self,
        channel: CartridgeChannel,
        cartridge_id: str,
    ) -> Optional[CartridgeInfo]:
        """Get a cartridge by `(channel, id)`. Channel is required —
        the same id can independently exist in both channels."""
        entries = self._channel_entries(channel)
        entry = entries.get(cartridge_id)
        if entry is None:
            return None
        return self._entry_to_cartridge_info(channel, cartridge_id, entry)

    def search_cartridges(self, query: str) -> List[CartridgeInfo]:
        """Match query against cartridge name/description/tags and cap
        titles across both channels. Cap URN strings are NOT
        substring-matched: a cap URN is a tagged identifier, not
        free-form text. Use get_cartridges_by_cap for cap lookups."""
        lower_query = query.lower()
        return [
            cartridge
            for cartridge in self.transform_to_cartridge_array()
            if lower_query in cartridge.name.lower()
            or lower_query in cartridge.description.lower()
            or any(lower_query in tag.lower() for tag in cartridge.tags)
            or any(
                lower_query in cap.title.lower()
                for cap in cartridge.iter_caps()
            )
        ]

    def get_cartridges_by_category(self, category: str) -> List[CartridgeInfo]:
        return [
            cartridge
            for cartridge in self.transform_to_cartridge_array()
            if category in cartridge.categories
        ]

    def get_cartridges_by_cap(self, cap_urn: str) -> List[CartridgeInfo]:
        """Return every cartridge with a cap that can SERVE the requested
        URN.

        The request URN is parsed via CapUrn.from_string; each declared
        cartridge cap is parsed too and asked ``is_dispatchable`` — "can this
        declared candidate serve the request?" (it takes at least what is
        sent, gives at least what is needed, has the tags asked for; a side
        the request leaves open is not asked about). This is deliberately
        looser than the equivalence used to resolve an alias to its exact
        cap: here everything capable is enumerated. A malformed input URN
        raises; a malformed declared URN raises too (registry corruption is
        not a fallback condition).
        """
        requested = CapUrn.from_string(cap_urn)
        result: List[CartridgeInfo] = []
        for cartridge in self.transform_to_cartridge_array():
            for cap in cartridge.iter_caps():
                if cap.urn.is_dispatchable(requested):
                    result.append(cartridge)
                    break
        return result


class CartridgeRepo:
    """Cache service for cartridge repository metadata."""

    def __init__(self, cache_ttl_seconds: int):
        self.cache_ttl_seconds = cache_ttl_seconds
        self._caches: Dict[str, _CartridgeRepoCache] = {}
        self._offline = False

    def set_offline(self, offline: bool) -> None:
        self._offline = offline

    def _is_cache_stale(self, cache: _CartridgeRepoCache) -> bool:
        return (time.time() - cache.last_updated) > self.cache_ttl_seconds

    def update_cache(self, repo_url: str, registry: CartridgeRegistryResponse) -> None:
        """Index the registry response into the cache, keyed by
        `(channel, id)`.

        The cap-to-cartridges index keys on the *normalized* tagged-URN
        form of each cap URN, with `(channel, id)` references so
        suggestions preserve channel provenance. A cap definition holds a
        parsed cap URN: one that does not parse was refused where the
        registry was read.
        """
        cartridges: Dict[Tuple[CartridgeChannel, str], CartridgeInfo] = {}
        cap_to_cartridges: Dict[str, List[Tuple[CartridgeChannel, str]]] = {}

        for cartridge_info in registry.cartridges:
            key = (cartridge_info.channel, cartridge_info.id)
            for cap in cartridge_info.iter_caps():
                normalized = str(cap.urn)
                cap_to_cartridges.setdefault(normalized, []).append(key)
            cartridges[key] = cartridge_info

        self._caches[repo_url] = _CartridgeRepoCache(
            cartridges=cartridges,
            cap_to_cartridges=cap_to_cartridges,
            last_updated=time.time(),
            repo_url=repo_url,
        )

    def get_all_cartridges(self) -> List[Tuple[CartridgeChannel, str, CartridgeInfo]]:
        """Return every cached cartridge as a `(channel, id, info)`
        tuple. Channel is first-class so consumers don't have to look
        it up separately."""
        result: List[Tuple[CartridgeChannel, str, CartridgeInfo]] = []
        for cache in self._caches.values():
            for (channel, cartridge_id), cartridge in cache.cartridges.items():
                result.append((channel, cartridge_id, cartridge))
        return result

    def get_all_available_caps(self) -> List[str]:
        caps = {
            cap
            for cache in self._caches.values()
            for cap in cache.cap_to_cartridges.keys()
        }
        return sorted(caps)

    def needs_sync(self, repo_urls: List[str]) -> bool:
        for repo_url in repo_urls:
            cache = self._caches.get(repo_url)
            if cache is None or self._is_cache_stale(cache):
                return True
        return False

    def get_cartridge(
        self,
        channel: CartridgeChannel,
        cartridge_id: str,
    ) -> Optional[CartridgeInfo]:
        """Get a cartridge by `(channel, id)`. Channel is required —
        the same id can independently exist in both channels with
        separate metadata/versions."""
        key = (channel, cartridge_id)
        for cache in self._caches.values():
            if key in cache.cartridges:
                return cache.cartridges[key]
        return None

    def get_suggestions_for_cap(self, cap_urn: str) -> List[CartridgeSuggestion]:
        """Return suggestions for a cap URN that isn't currently
        available locally.

        `cap_urn` is parsed via CapUrn.from_string; the parsed-and-
        re-serialized form is the canonical key into the cap-to-
        cartridges index. Each candidate's caps are matched on
        `is_equivalent` (suggestion lookup is exact-match URN). A
        malformed input URN logs to stderr and returns no suggestions
        rather than masking the error.
        """
        try:
            requested = CapUrn.from_string(cap_urn)
        except Exception as exc:
            print(
                f"get_suggestions_for_cap: invalid cap URN {cap_urn!r}: {exc}",
                file=sys.stderr,
            )
            return []
        normalized = str(requested)

        suggestions: List[CartridgeSuggestion] = []
        for cache in self._caches.values():
            for key in cache.cap_to_cartridges.get(normalized, []):
                cartridge = cache.cartridges[key]
                cap_info: Optional[Cap] = None
                for cap in cartridge.iter_caps():
                    if cap.urn.is_equivalent(requested):
                        cap_info = cap
                        break
                if cap_info is None:
                    continue
                page_url = cartridge.page_url or cache.repo_url
                channel, cartridge_id = key
                suggestions.append(
                    CartridgeSuggestion(
                        cartridge_id=cartridge_id,
                        cartridge_name=cartridge.name,
                        cartridge_description=cartridge.description,
                        cap_urn=normalized,
                        cap_title=cap_info.title,
                        latest_version=cartridge.version,
                        repo_url=cache.repo_url,
                        page_url=page_url,
                        channel=channel,
                    )
                )
        return suggestions
