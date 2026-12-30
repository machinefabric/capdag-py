"""Shared cartridge discovery.

The on-disk scan + identity validation + HELLO probe that classifies each
installed cartridge version directory as attachable (``Directory``) or
``Incompatible``. A bundled cartridge is not probed: its build's signed bundle
manifest records what the probe would learn, and its bytes are held to that
manifest when a host starts it. This is the single source of truth used by
both the engine (for the bundled ``bundled-cartridges/`` tree next to its
binary) and the daemon (for the user-installed cartridge tree).

Keeping one implementation guarantees the two hosts accept exactly the
same cartridges and reject the rest with byte-identical verdicts. The
host's identity (channel / registry URL / fabric manifest version) is
passed in via :class:`DiscoveryIdentity` rather than read from a
compile-time constant, so the same code serves a host built for any
channel/registry.

Managed layout (relative to the root passed to :func:`discover_cartridges`)::

    {root}/{slug}/{channel}/{name}/{version}/cartridge.json
"""

from __future__ import annotations

import json
import logging
import subprocess
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import cmp_to_key
from pathlib import Path
from typing import Any, Callable, List, Optional, Union

from capdag.bifaci.bundle_manifest import BundledCartridge, BundleError, BundleProof
from capdag.bifaci.cartridge_json import (
    CartridgeInstallSource,
    CartridgeJsonError,
    CartridgeJsonRegistryFolderMismatch,
    read_cartridge_json_from_dir,
)
from capdag.bifaci import cartridge_log, launch
from capdag.bifaci.cartridge_repo import CartridgeChannel, compare_versions
from capdag.bifaci.cartridge_start import CARTRIDGE_START_TIMEOUT
from capdag.bifaci.charter import CharterError, RegistryFolder
from capdag.bifaci.io import FrameReader, FrameWriter, handshake, verify_identity
from capdag.bifaci.relay_switch import (
    CartridgeAttachmentError,
    CartridgeAttachmentErrorKind,
)

logger = logging.getLogger(__name__)


@dataclass
class DiscoveryIdentity:
    """The identity a host accepts cartridges for. A cartridge whose
    ``cartridge.json`` diverges from this on channel, registry URL,
    registry scheme, or fabric manifest version is surfaced as
    ``Incompatible`` — never hosted."""

    channel: CartridgeChannel
    #: ``str`` for release/nightly hosts, ``None`` for dev hosts
    #: (cartridges then live under the reserved dev slug and any
    #: registry scheme is allowed).
    registry_url: Optional[str]
    fabric_manifest_version: int
    #: Cartridge registry regime version this host speaks — an on-disk PATH
    #: level: cartridges live under ``{slug}/v{cartridge_registry_version}/
    #: {channel}/…``, pinned like the channel so a v1 host never scans a v2 tree.
    cartridge_registry_version: int
    #: What proves the bundled cartridges under the root being scanned.
    #: Carried rather than looked up, because verification is one act per
    #: discovery and because the caller is the only thing that knows what this
    #: root IS: a build's own bundled-cartridges tree carries a verified
    #: manifest, and the operator's installed-cartridges directory carries
    #: ``BundleProof.none`` — so a cartridge claiming to be bundled while
    #: sitting there is refused for exactly that reason instead of being
    #: hosted because nobody asked.
    bundle: BundleProof



@dataclass(frozen=True)
class AttachTerms:
    """What a host holds a cartridge to before it attaches it, from what the
    cartridge's ``cartridge.json`` says: the part of a host's identity that
    :func:`admission` reads."""

    channel: CartridgeChannel
    fabric_manifest_version: int
    #: What proves a cartridge that says it was bundled; see
    #: :attr:`DiscoveryIdentity.bundle`.
    bundle: BundleProof

    @classmethod
    def of(cls, identity: "DiscoveryIdentity") -> "AttachTerms":
        """The terms the host ``identity`` attaches cartridges on."""
        return cls(
            channel=identity.channel,
            fabric_manifest_version=identity.fabric_manifest_version,
            bundle=identity.bundle,
        )


@dataclass(frozen=True)
class Refusal:
    """Why a host does not attach a cartridge."""

    kind: CartridgeAttachmentErrorKind
    message: str

    def at(self, detected_at_unix_seconds: int) -> CartridgeAttachmentError:
        """The refusal as the attachment error a roster carries."""
        return CartridgeAttachmentError(
            kind=self.kind,
            message=self.message,
            detected_at_unix_seconds=detected_at_unix_seconds,
        )


@dataclass(frozen=True)
class Admission:
    """How a host attaches a cartridge it does not refuse."""

    #: For a bundled cartridge, what its build's signed bundle manifest
    #: records of it, which it is attached as: its caps are the recorded ones,
    #: and a host holds its directory to the recorded hash each time it starts
    #: it (:func:`~capdag.bifaci.bundle_manifest.verify_content`). ``None`` for
    #: any other cartridge: nothing vouches for its caps, and the host learns
    #: them by starting it.
    bundled: Optional[BundledCartridge]


def admission(cj: Any, terms: AttachTerms) -> Union[Admission, Refusal]:
    """Whether, and how, a cartridge whose ``cartridge.json`` reads as ``cj``
    is attached under ``terms``: the :class:`Refusal` when it is not.

    The one rule every host decides by: discovery's roster and a run that
    attaches the installed cartridge a cap needs both call it, so a cartridge
    one of them refuses is never run by the other. It reads nothing on disk."""
    if CartridgeChannel(cj.channel) != terms.channel:
        return Refusal(
            kind=CartridgeAttachmentErrorKind.MISPLACED,
            message=(
                f"Channel mismatch: cartridge declares '{cj.channel}' but host "
                f"is pinned to '{terms.channel.value}'. Release and nightly "
                f"artefacts must not mix."
            ),
        )

    # NO registry pin: the host's baked registry does NOT restrict which
    # registries' cartridges are attached. Whether a version is actually
    # LISTED upstream is the verdict layer's call.

    bundled = cj.installed_from == CartridgeInstallSource.BUNDLE
    if cj.fabric_manifest_version != terms.fabric_manifest_version:
        ours = terms.fabric_manifest_version
        # What to do differs by where the cartridge came from, told as every
        # host tells it: ``installed_from: bundle`` is the one provenance with
        # meaning, and otherwise a registry_url is a registry install and none
        # a dev cartridge.
        if bundled:
            remedy = (
                "The build that bundled it is inconsistent: its bundle holds a "
                "cartridge for another fabric manifest."
            )
        elif cj.registry_url is not None:
            remedy = "It needs an update from its registry."
        else:
            remedy = f"Rebuild it with MFR_FABRIC_MANIFEST_VERSION={ours} and install it again."
        return Refusal(
            kind=CartridgeAttachmentErrorKind.FABRIC_MANIFEST_VERSION_MISMATCH,
            message=(
                f"{cj.name} {cj.version} was installed for fabric manifest "
                f"{cj.fabric_manifest_version}, and this host reads fabric manifest "
                f"{ours}. {remedy}"
            ),
        )

    # A bundled cartridge. A cartridge marked `installed_from: bundle` is
    # shipped INSIDE this build, not user-installed, and has no upstream
    # registry to verify against — so it needs its own proof.
    #
    # ONE mechanism, on every platform: the build's signed bundle manifest.
    # The proof was established when this host started (see BundleProof);
    # here it is applied to the cartridge in hand. Apple's signature still
    # matters, and it is what stops the operating system warning a user; it
    # is not what decides whether code runs here.
    #
    # The manifest records what a probe would learn — the caps the cartridge
    # advertises, and the fabric manifest version it was built for — so the
    # cartridge is attached from that record without being started or hashed.
    if bundled:
        try:
            recorded = terms.bundle.admit(cj.name, cj.version, cj.channel)
        except BundleError as reason:
            return Refusal(
                kind=CartridgeAttachmentErrorKind.MISPLACED,
                message=f"bundled cartridge integrity check failed: {reason}",
            )
        # cartridge.json is outside the hash, so what it says of the fabric
        # was checked above only as far as it goes: the signed record is what
        # is believed.
        if recorded.fabric_manifest_version != terms.fabric_manifest_version:
            return Refusal(
                kind=CartridgeAttachmentErrorKind.FABRIC_MANIFEST_VERSION_MISMATCH,
                message=(
                    f"{cj.name} {cj.version} was built for fabric manifest "
                    f"{recorded.fabric_manifest_version}, as its build's signed bundle "
                    f"manifest records, and this host reads fabric manifest "
                    f"{terms.fabric_manifest_version}. The build that bundled it is "
                    f"inconsistent: its bundle holds a cartridge for another fabric manifest."
                ),
            )
        return Admission(bundled=recorded)

    return Admission(bundled=None)


def newest_version_dir(version_dirs: List[Path]) -> Optional[Path]:
    """The newest of a cartridge's installed version directories, by their
    names, in the order the registry gives versions (:func:`compare_versions`:
    dotted numbers compared as numbers, so ``1.174.0`` is newer than
    ``1.99.0``). A host attaches this one of a dev cartridge's versions,
    whatever it was built for. ``None`` for no directories."""
    if not version_dirs:
        return None
    return max(version_dirs, key=cmp_to_key(lambda a, b: compare_versions(a.name, b.name)))


def held_version_dir(version_dirs: List[Path], folder: RegistryFolder, pin: int) -> Optional[Path]:
    """The one of a registry cartridge's version directories in ``folder``
    that a host reading fabric manifest ``pin`` shows, and runs when it is
    admitted: the newest built for that manifest, whatever lies beside it;
    else a version whose record cannot be read, which is refused and never
    looked past; else the newest, which needs an update for this host. Which
    one is the proved model's to say (``CapDAG.Registry.Held``). ``None`` for
    no directories."""
    from capdag import _formal

    dirs = sorted(
        version_dirs, key=cmp_to_key(lambda a, b: compare_versions(a.name, b.name)), reverse=True
    )

    def read(version_dir: Path) -> _formal.InstalledVersion:
        try:
            cj = read_cartridge_json_from_dir(version_dir, folder)
        except CartridgeJsonError:
            return _formal.InstalledVersionUnreadable()
        if cj.installed_from == CartridgeInstallSource.BUNDLE:
            # What a bundled one is held to is for ``admission`` to say.
            return _formal.InstalledVersionUnreadable()
        return _formal.InstalledVersionBuiltFor(cj.fabric_manifest_version)

    taken = _formal.take_version([read(version_dir) for version_dir in dirs], pin)
    if isinstance(taken, _formal.TakenVersionNothing):
        return None
    return dirs[taken.at]


@dataclass
class DiscoveredCartridgeDirectory:
    """A discovered cartridge that passed every identity check and whose caps
    are known: from its HELLO probe, or, for a bundled cartridge, from its
    build's signed bundle manifest. Its caps will be registered for
    dispatch."""

    entry_point: Path
    #: The interpreter its dev install recorded for a script entry
    #: (``CartridgeJson.interpreter``); ``None`` for none.
    interpreter: Optional[Path]
    version_dir: Path
    id: str
    channel: CartridgeChannel
    registry_url: Optional[str]
    version: str
    cap_groups: List[Any]
    #: For a bundled cartridge, the directory hash its build's signed bundle
    #: manifest records; ``None`` for an installed or dev one.
    #:
    #: Discovery does not hash a bundled cartridge. A host holds its directory
    #: to this value each time it starts the cartridge
    #: (:func:`capdag.bifaci.bundle_manifest.verify_content`), and refuses to
    #: start one that was changed.
    bundle_sha256: Optional[str]


@dataclass
class DiscoveredCartridgeIncompatible:
    """A discovered cartridge found on disk but failed a check. NOT
    spawned, caps never enter the dispatch graph; surfaced with a
    structured ``error`` so the UI can render the reason. This is the
    uniform surface for every discovery-time rejection — no silent
    log-and-skip."""

    version_dir: Path
    id: str
    channel: CartridgeChannel
    registry_url: Optional[str]
    version: str
    error: CartridgeAttachmentError


# A discovered cartridge is one of the two classified shapes above.
DiscoveredCartridge = Any


def _unix_seconds_now() -> int:
    """Current wall-clock time as Unix seconds, for stamping
    ``CartridgeAttachmentError.detected_at_unix_seconds``. A pre-epoch
    clock returns 0 (display-ordering only)."""
    try:
        return int(time.time())
    except Exception:
        return 0


# How much of what a probed cartridge writes on stderr is kept: the end of it,
# where a crash or a refusal says why.
PROBE_STDERR_TAIL = 4096


# How long the drain is given to read the last lines a stopped cartridge wrote,
# in seconds. Mirrors the reference STDERR_DRAIN_GRACE.
STDERR_DRAIN_GRACE = 0.5


class _StderrTail:
    """A probed cartridge's stderr, drained by a thread to its end, keeping
    the last :data:`PROBE_STDERR_TAIL` bytes. The thread closes it."""

    def __init__(self, stream: Any) -> None:
        self._bytes = b""
        self._thread = threading.Thread(target=self._drain, args=(stream,), name="probe-stderr", daemon=True)
        self._thread.start()

    def _drain(self, stream: Any) -> None:
        try:
            while True:
                chunk = stream.read1(4096) if hasattr(stream, "read1") else stream.read(4096)
                if not chunk:
                    break
                self._bytes = (self._bytes + chunk)[-PROBE_STDERR_TAIL:]
        except (OSError, ValueError):
            return
        finally:
            stream.close()

    def text(self) -> str:
        """What was drained, once the process has been stopped, whose end ends its
        stderr. A descendant that still holds it keeps it open: what was read
        within :data:`STDERR_DRAIN_GRACE` is the text then."""
        self._thread.join(STDERR_DRAIN_GRACE)
        return self._bytes.decode("utf-8", errors="replace")


def _with_stderr(message: str, tail: _StderrTail) -> str:
    """``message``, followed by what the cartridge wrote on stderr when it
    wrote anything."""
    text = tail.text()
    if not text.strip():
        return message
    return (
        f"{message}\n--- cartridge stderr (last {len(text.encode('utf-8'))} bytes) ---\n"
        f"{text.rstrip()}"
    )


#: How many cartridges are greeted at the same time.
GREETED_TOGETHER = 8


@dataclass(frozen=True)
class ToGreet:
    """A cartridge a scan came to that has to be started to say what it can do."""

    version_dir: Path
    cartridge: CartridgeJson


def probe_cartridge_cap_groups(
    path: Path,
    interpreter: Optional[Path],
    limit: float = CARTRIDGE_START_TIMEOUT,
    started: Optional[Callable[[subprocess.Popen], None]] = None,
) -> List[Any]:
    """Probe a cartridge binary for its capability surface.

    Spawns the binary, performs the bifaci HELLO handshake, parses the
    manifest, returns its full ``cap_groups``, then kills the process. A
    binary that fails to spawn, fails HELLO, or returns an unparseable
    manifest raises — the caller surfaces it as ``HANDSHAKE_FAILED``. So does
    one that is alive and has not greeted within ``limit`` seconds, by default
    the time a host gives a start: it is stopped.
    ``interpreter`` is the one its install recorded for a script entry, so the
    probe starts the cartridge as its host will.
    """
    try:
        # Through the launcher, because a dev cartridge's entry may be a
        # script and Windows cannot execute one. See `capdag.bifaci.launch`.
        # Its stderr is never this process's: whoever ran it owns that
        # stream. It is drained, and its end quoted if the probe fails
        # (mirrors the reference's `launch::drain_stderr_tail`).
        child = launch.spawn(
            launch.command(path, interpreter),
            env=cartridge_log.child_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as e:
        raise RuntimeError(f"Failed to spawn cartridge {path}: {e}") from e
    if started is not None:
        started(child)
    stderr_tail = _StderrTail(child.stderr)

    if child.stdin is None or child.stdout is None:
        child.kill()
        raise RuntimeError(f"cartridge {path} stdin/stdout pipe missing")

    reader = FrameReader(child.stdout)
    writer = FrameWriter(child.stdin)

    # Stopping the process ends its output, which ends the read that waits on it.
    late = threading.Event()

    def stop() -> None:
        late.set()
        launch.stop_group(child)

    clock = threading.Timer(limit, stop)
    clock.daemon = True
    clock.start()
    try:
        result = handshake(reader, writer)
        verify_identity(reader, writer)
    except Exception as e:
        launch.stop_group(child)
        child.wait()
        why = (
            f"cartridge {path} was started but did not greet its host within {limit:g} s, so it was stopped"
            if late.is_set()
            else f"cartridge {path} HELLO failed: {e}"
        )
        raise RuntimeError(_with_stderr(why, stderr_tail)) from e
    finally:
        clock.cancel()
        # SIGKILL immediately — we have the manifest and don't wait for a
        # clean exit — then reap the process and release its pipes, so no
        # pipe outlives the probe. Bytes still buffered for a child that
        # already died cannot be delivered, and need not be: the probe is
        # over either way.
        launch.stop_group(child)
        child.wait()
        try:
            child.stdin.close()
        except BrokenPipeError:
            pass
        child.stdout.close()

    manifest = result.manifest
    try:
        parsed = json.loads(manifest)
    except Exception as e:
        preview = manifest[: min(len(manifest), 500)]
        raise RuntimeError(f"cartridge {path} invalid manifest ({e}): {preview!r}") from e

    cap_groups = parsed.get("cap_groups")
    if cap_groups is None:
        raise RuntimeError(f"cartridge {path} manifest missing cap_groups")
    return cap_groups


def discover_cartridges(
    cartridges_root: Path,
    identity: DiscoveryIdentity,
    limit: float = CARTRIDGE_START_TIMEOUT,
) -> List[DiscoveredCartridge]:
    """Discover every cartridge under ``{cartridges_root}/{slug}/{channel}/``.

    Each cartridge name directory's newest version is validated against
    ``identity`` and probed (a bundled one is admitted from its build's signed
    bundle manifest instead); the result is the full classified roster
    (attachable + incompatible). An empty/absent scan root is not an
    error — it yields an empty roster. A real IO failure reading an
    existing scan root IS an error (it would otherwise masquerade as "no
    cartridges installed").

    Discovery scans EVERY registry folder present on disk — full parity
    with the reference host. The host's baked ``identity.registry_url``
    does NOT restrict which folders are scanned; each cartridge is instead
    validated in place against the registry folder it sits under, as the
    charter stored there names it (the charter rule), so a registry-installed cartridge, the reserved
    ``dev/`` slot (null registry_url), and the engine's bundled cartridges
    all coexist and load together. The channel folder IS still pinned to
    the host's channel — release and nightly artefacts never mix.

    Each cartridge started for what it can do has ``limit`` seconds to greet.
    They are greeted side by side, so that cartridges that never answer are
    waited for together and not one after another; the roster keeps the scan's
    order.
    """
    scanned = scan_cartridges(cartridges_root, identity)
    with ThreadPoolExecutor(max_workers=GREETED_TOGETHER) as greeters:
        greetings = [
            greeters.submit(greet_cartridge, found, limit) if isinstance(found, ToGreet) else found
            for found in scanned
        ]
        return [found.result() if isinstance(found, Future) else found for found in greetings]


def scan_cartridges(
    cartridges_root: Path, identity: DiscoveryIdentity
) -> List[Union[DiscoveredCartridge, ToGreet]]:
    """Every cartridge on disk under ``cartridges_root`` that a host of
    ``identity`` has to do with, starting none."""
    scanned: List[Union[DiscoveredCartridge, ToGreet]] = []
    if not cartridges_root.is_dir():
        return []

    try:
        slug_entries = sorted(cartridges_root.iterdir())
    except OSError as e:
        raise RuntimeError(f"read_dir({cartridges_root}): {e}") from e

    for slug_dir in slug_entries:
        if not slug_dir.is_dir():
            if slug_dir.name != ".DS_Store":
                logger.error(
                    "Unmanaged file in cartridges root — only registry-slug / dev "
                    "directories belong here: %s",
                    slug_dir,
                )
            continue
        # The folder is what its stored charter names, never what its own
        # name says. A folder whose charter is missing or refused still has
        # its cartridges surfaced — each as misplaced, with the reason — so
        # the operator sees what is there and why none of it runs.
        try:
            folder: Optional[RegistryFolder] = RegistryFolder.open(slug_dir)
            folder_error: Optional[CharterError] = None
        except CharterError as e:
            folder, folder_error = None, e
        # {slug}/v{cartridge_registry_version}/{channel}/… — the registry regime
        # version is a path level pinned to the host's version (like channel).
        scan_root = slug_dir / f"v{identity.cartridge_registry_version}" / identity.channel.value
        if not scan_root.is_dir():
            # This slug has no subtree for the host's (version, channel) — skip.
            continue
        _scan_channel_root(scan_root, slug_dir, folder, folder_error, identity, scanned)
    return scanned


def greet_cartridge(
    found: ToGreet, limit: float, started: Optional[Callable[[subprocess.Popen], None]] = None
) -> DiscoveredCartridge:
    """Start the cartridge ``found`` for what it can do, and classify it by
    whether it says so. ``started`` is given its process, which a caller that
    no longer waits for the greeting kills."""
    version_dir, cj = found.version_dir, found.cartridge
    entry_point = cj.resolve_entry_point(version_dir)
    try:
        cap_groups = probe_cartridge_cap_groups(entry_point, cj.interpreter_path(), limit, started)
    except Exception as e:
        logger.error(
            "Failed to probe cartridge entry point (%s) — surfacing as incompatible: %s",
            version_dir,
            e,
        )
        return DiscoveredCartridgeIncompatible(
            version_dir=version_dir,
            id=cj.name,
            channel=CartridgeChannel(cj.channel),
            registry_url=cj.registry_url,
            version=cj.version,
            error=CartridgeAttachmentError(
                kind=CartridgeAttachmentErrorKind.HANDSHAKE_FAILED,
                message=f"HELLO handshake / cap discovery probe failed: {e}",
                detected_at_unix_seconds=_unix_seconds_now(),
            ),
        )
    return DiscoveredCartridgeDirectory(
        entry_point=entry_point,
        interpreter=cj.interpreter_path(),
        version_dir=version_dir,
        id=cj.name,
        channel=CartridgeChannel(cj.channel),
        registry_url=cj.registry_url,
        version=cj.version,
        cap_groups=cap_groups,
        bundle_sha256=None,
    )


def _scan_channel_root(
    scan_root: Path,
    slug_dir: Path,
    folder: Optional[RegistryFolder],
    folder_error: Optional[CharterError],
    identity: DiscoveryIdentity,
    scanned: List[Union[DiscoveredCartridge, ToGreet]],
) -> None:
    """Scan one ``{slug}/{channel}/`` root: classify each cartridge name
    directory's newest version against the host identity and the registry
    folder it sits under — opened through the charter stored in it, or
    ``folder_error`` why it could not be. Appends results to
    ``scanned``."""
    try:
        name_entries = sorted(scan_root.iterdir())
    except OSError as e:
        raise RuntimeError(f"read_dir({scan_root}): {e}") from e

    for name_dir in name_entries:
        if not name_dir.is_dir():
            if name_dir.name != ".DS_Store":
                logger.error(
                    "Unmanaged file in {slug}/{channel}/ — only cartridge name "
                    "directories belong here: %s",
                    name_dir,
                )
            continue

        try:
            sub_entries = list(name_dir.iterdir())
        except OSError as e:
            logger.error("Cannot read cartridge name directory %s: %s", name_dir, e)
            continue

        version_dirs: List[Path] = []
        for sub_path in sub_entries:
            if sub_path.is_dir():
                version_dirs.append(sub_path)
            elif sub_path.name != ".DS_Store":
                logger.error(
                    "Unmanaged file inside cartridge name directory — only version "
                    "directories belong here: %s",
                    sub_path,
                )

        if not version_dirs:
            logger.error(
                "Cartridge name directory contains no version subdirectories: %s",
                name_dir,
            )
            continue

        if folder is not None and folder.charter is not None:
            version_dir = held_version_dir(version_dirs, folder, identity.fabric_manifest_version)
        else:
            version_dir = newest_version_dir(version_dirs)

        path_derived_name = name_dir.name or "unknown"
        path_derived_version = version_dir.name or "unknown"
        detected_at = _unix_seconds_now()

        # A folder with no charter that reads makes every cartridge in it
        # misplaced, for the charter's reason.
        if folder is None:
            logger.error(
                "registry folder %s has no charter that reads (%s) — surfacing as "
                "incompatible: %s",
                slug_dir,
                version_dir,
                folder_error,
            )
            scanned.append(
                DiscoveredCartridgeIncompatible(
                    version_dir=version_dir,
                    id=path_derived_name,
                    channel=identity.channel,
                    registry_url=identity.registry_url,
                    version=path_derived_version,
                    error=CartridgeAttachmentError(
                        kind=CartridgeAttachmentErrorKind.MISPLACED,
                        message=f"the registry folder {slug_dir} has no charter that reads: {folder_error}",
                        detected_at_unix_seconds=detected_at,
                    ),
                )
            )
            continue

        # ``read_cartridge_json_from_dir`` enforces the charter rule against
        # the folder the cartridge ACTUALLY sits in: its declared registry_url
        # must be the folder's anchor. A non-null registry_url under ``dev/``,
        # or another registry's anchor, fails here as misplaced — surfaced
        # incompatible and logged, never hosted. A null registry_url is valid
        # only under the reserved ``dev/`` slot.
        try:
            cj = read_cartridge_json_from_dir(version_dir, folder)
        except CartridgeJsonError as e:
            # A folder mismatch is a bad INSTALL CONTEXT, distinct from an
            # unreadable/garbage cartridge.json (ManifestInvalid). Both are
            # surfaced + logged, never hosted.
            if isinstance(e, CartridgeJsonRegistryFolderMismatch):
                kind = CartridgeAttachmentErrorKind.MISPLACED
            else:
                kind = CartridgeAttachmentErrorKind.MANIFEST_INVALID
            logger.error(
                "cartridge.json invalid or mis-placed in the registry folder '%s' (%s) — "
                "surfacing as incompatible: %s",
                folder.slug,
                version_dir,
                e,
            )
            scanned.append(
                DiscoveredCartridgeIncompatible(
                    version_dir=version_dir,
                    id=path_derived_name,
                    channel=identity.channel,
                    registry_url=identity.registry_url,
                    version=path_derived_version,
                    error=CartridgeAttachmentError(
                        kind=kind,
                        message=f"cartridge.json failed to load in the registry folder '{folder.slug}': {e}",
                        detected_at_unix_seconds=detected_at,
                    ),
                )
            )
            continue

        admitted = admission(cj, AttachTerms.of(identity))
        if isinstance(admitted, Refusal):
            refused = admitted
            logger.error(
                "cartridge refused (%s, %s %s) — surfacing as incompatible: %s",
                version_dir,
                cj.name,
                cj.version,
                refused.message,
            )
            scanned.append(
                DiscoveredCartridgeIncompatible(
                    version_dir=version_dir,
                    id=cj.name,
                    channel=CartridgeChannel(cj.channel),
                    registry_url=cj.registry_url,
                    version=cj.version,
                    error=refused.at(detected_at),
                )
            )
            continue

        cj_channel = CartridgeChannel(cj.channel)
        # A bundled cartridge is neither started nor hashed here: its build's
        # signed bundle manifest records the caps a probe would learn, and a
        # host holds its bytes to the recorded hash when it starts it, which
        # is when they are about to run.
        if admitted.bundled is not None:
            scanned.append(
                DiscoveredCartridgeDirectory(
                    entry_point=cj.resolve_entry_point(version_dir),
                    interpreter=cj.interpreter_path(),
                    version_dir=version_dir,
                    id=cj.name,
                    channel=cj_channel,
                    registry_url=cj.registry_url,
                    version=cj.version,
                    # The wire shape a HELLO probe yields, so a bundled
                    # cartridge's caps reach the host as a probed one's do.
                    cap_groups=[group.to_dict() for group in admitted.bundled.cap_groups],
                    bundle_sha256=admitted.bundled.sha256,
                )
            )
            continue

        scanned.append(ToGreet(version_dir, cj))


