"""Shared cartridge discovery.

The on-disk scan, the identity checks, what the host's policy says
(:class:`DiscoveryPolicy`) and the HELLO probe, that classify each installed
cartridge version directory as attachable (``Directory``) or ``Incompatible``.
Only a cartridge that nothing refuses or holds back is started. A bundled cartridge is not probed: its build's signed bundle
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
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import cmp_to_key
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from capdag import _formal as model
from capdag.bifaci.bundle_manifest import BundledCartridge, BundleError, BundleProof
from capdag.bifaci.cartridge_address import CartridgeAddress
from capdag.bifaci.cartridge_json import (
    CartridgeInstallSource,
    CartridgeJson,
    CartridgeJsonError,
    CartridgeJsonNotFound,
    CartridgeJsonRegistryFolderMismatch,
    hash_cartridge_directory,
    read_cartridge_json_from_dir,
)
from capdag.bifaci import cartridge_log, launch
from capdag.bifaci.cartridge_repo import CartridgeChannel, compare_versions
from capdag.bifaci.cartridge_standing import cap_urns_of, twins_among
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
    dirs = sorted(
        version_dirs, key=cmp_to_key(lambda a, b: compare_versions(a.name, b.name)), reverse=True
    )

    def read(version_dir: Path) -> model.InstalledVersion:
        try:
            cj = read_cartridge_json_from_dir(version_dir, folder)
        except CartridgeJsonError:
            return model.InstalledVersionUnreadable()
        if cj.installed_from == CartridgeInstallSource.BUNDLE:
            # What a bundled one is held to is for ``admission`` to say.
            return model.InstalledVersionUnreadable()
        return model.InstalledVersionBuiltFor(cj.fabric_manifest_version)

    taken = model.take_version([read(version_dir) for version_dir in dirs], pin)
    if isinstance(taken, model.TakenVersionNothing):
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
    #: The SHA-256 of its directory, part of its identity. Of a bundled
    #: cartridge, the one its build's signed bundle manifest records: discovery
    #: reads none of its bytes.
    sha256: str
    #: It is a bundled cartridge: a host holds its directory to ``sha256`` each
    #: time it starts it (:func:`capdag.bifaci.bundle_manifest.verify_content`),
    #: and refuses to start one that was changed.
    bundled: bool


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
    #: The SHA-256 of its directory; empty when the directory cannot be read.
    sha256: str
    #: The caps the host knows it declares: those it said when these same bytes
    #: last greeted this host, or its build's record of them. Nothing is routed
    #: by them; they name the cartridge that would have served.
    declared_caps: List[str]
    error: CartridgeAttachmentError


# A discovered cartridge is one of the two classified shapes above.
DiscoveredCartridge = Any


@dataclass
class FoundCartridge:
    """An installed cartridge, as a policy is asked about it."""

    version_dir: Path
    id: str
    channel: CartridgeChannel
    #: ``None`` for a dev cartridge, and for one whose registry cannot be told.
    registry_url: Optional[str]
    version: str
    #: The SHA-256 of its directory; empty when the directory cannot be read.
    sha256: str = ""
    #: When its version directory came to be as it is on this machine, in Unix
    #: seconds, by the file system and not by what the package says; ``None``
    #: when the file system does not tell. What a registry said before then says
    #: nothing of it (:class:`NotListed`).
    arrived_unix_seconds: Optional[int] = None

    def address(self) -> CartridgeAddress:
        """Its full identity."""
        return CartridgeAddress(
            registry_url=self.registry_url, channel=self.channel, id=self.id, version=self.version, sha256=self.sha256
        )


def _arrived(version_dir: Path) -> Optional[int]:
    """:attr:`FoundCartridge.arrived_unix_seconds` of ``version_dir``. Unix keeps
    when a directory last changed, which no installer can set; Windows when it
    was made."""
    try:
        held = version_dir.stat()
    except OSError:
        return None
    if os.name == "nt":
        return int(getattr(held, "st_birthtime", held.st_ctime))
    return int(held.st_ctime)


@dataclass(frozen=True)
class Listed:
    """A cartridge's registry lists this version. A dev cartridge has no registry
    to ask, and is listed."""


@dataclass(frozen=True)
class NotListed:
    """A cartridge's registry has answered since the cartridge was installed, and
    does not list this version: why, as a person reads it."""

    message: str


@dataclass(frozen=True)
class NoAnswer:
    """No answer of a cartridge's registry is held, or only one from before the
    cartridge was installed that does not list it: the cartridge is held back,
    not failed."""

    message: str


#: What a cartridge's registry has said of it.
Listing = Union[Listed, NotListed, NoAnswer]


class DiscoveryPolicy:
    """What a host's owner knows of the cartridges installed that their folders do
    not say. What it says is weighed before a cartridge is started, in the order
    of these methods, with what is on disk looked at between the first and the
    second; the first that refuses decides. Each refusal is its message, and
    ``None`` is none.

    As it is, this is the policy of a tree nobody decides about: what is on disk,
    and the greeting, decide alone. A build's own bundle has it, and the
    command's installed cartridges, which the command asks a registry about when
    a run needs one."""

    def copy_of_own(self, cartridge: FoundCartridge) -> Optional[str]:
        """It is a copy of a cartridge the app itself brings."""
        return None

    def quarantined(self, cartridge: FoundCartridge, entry_point: Path) -> Optional[str]:
        """It is quarantined. ``entry_point`` is the program it starts."""
        return None

    def disabled(self, cartridge: FoundCartridge) -> Optional[str]:
        """The operator disabled it."""
        return None

    def listing(self, cartridge: FoundCartridge) -> Listing:
        """What its registry has said of it."""
        return Listed()


@dataclass(frozen=True)
class _Greeting:
    entry_point: Path
    interpreter: Optional[Path]
    cap_groups: List[Any]


class Greetings:
    """The cartridges that have greeted this host, by the SHA-256 of their
    directory, with what each said it can do: a discovery starts none of them
    again. One that failed is not remembered, and is tried at every discovery."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._held: Dict[str, _Greeting] = {}

    def _of(self, sha256: str, entry_point: Path, interpreter: Optional[Path]) -> Optional[List[Any]]:
        """What the cartridge of these bytes said when it greeted, started the
        same way: how it is started is in ``cartridge.json``, which the hash
        leaves out."""
        with self._lock:
            said = self._held.get(sha256)
        if said is None or said.entry_point != entry_point or said.interpreter != interpreter:
            return None
        return said.cap_groups

    def _declared(self, sha256: str) -> List[str]:
        """The caps the cartridge of these bytes declared when it greeted."""
        with self._lock:
            said = self._held.get(sha256)
        return [] if said is None else cap_urns_of(said.cap_groups)

    def _remember(self, sha256: str, greeting: _Greeting) -> None:
        with self._lock:
            self._held[sha256] = greeting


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


class _StderrTail:
    """A probed cartridge's stderr, drained by a thread to its end, keeping
    the last :data:`PROBE_STDERR_TAIL` bytes."""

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

    def text(self) -> str:
        """What was drained, once the process has ended and its stderr with it."""
        self._thread.join()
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


#: How many cartridges are hashed, and how many greeted, at the same time.
_TOGETHER = 8


def probe_cartridge_cap_groups(
    path: Path, interpreter: Optional[Path], limit: float = CARTRIDGE_START_TIMEOUT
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
        child.kill()

    clock = threading.Timer(limit, stop)
    clock.daemon = True
    clock.start()
    try:
        result = handshake(reader, writer)
        verify_identity(reader, writer)
    except Exception as e:
        try:
            child.kill()
        except Exception:
            pass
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
        try:
            child.kill()
        except Exception:
            pass
        child.wait()
        try:
            child.stdin.close()
        except BrokenPipeError:
            pass
        child.stdout.close()
        stderr_tail.text()
        child.stderr.close()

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


@dataclass
class _Scanned:
    """A cartridge the scan came to, with what its folder says of it."""

    found: FoundCartridge
    #: What is wrong with it on disk; ``None`` when nothing is, and then
    #: ``cartridge`` is its ``cartridge.json``, and ``recorded`` a bundled one's
    #: record in its build's signed bundle manifest.
    fault: Optional[CartridgeAttachmentError] = None
    cartridge: Optional[CartridgeJson] = None
    recorded: Optional[BundledCartridge] = None


def _error_now(kind: CartridgeAttachmentErrorKind, message: str) -> CartridgeAttachmentError:
    """An attachment error of now."""
    return Refusal(kind, message).at(_unix_seconds_now())


def discover_cartridges(
    cartridges_root: Path,
    identity: DiscoveryIdentity,
    policy: DiscoveryPolicy,
    greetings: Greetings,
    limit: float = CARTRIDGE_START_TIMEOUT,
) -> List[DiscoveredCartridge]:
    """Discover every cartridge under ``{cartridges_root}/{slug}/{channel}/``.

    Of each cartridge the version the host takes is validated against
    ``identity``, asked of ``policy``, and greeted when neither refuses it and
    ``greetings`` does not hold it already (a bundled one is admitted from its
    build's signed bundle manifest instead); the result is the full classified
    roster (attachable + incompatible). An empty/absent scan root is not an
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
    scanned: List[_Scanned] = []
    if not cartridges_root.is_dir():
        return []

    try:
        slug_entries = sorted(cartridges_root.iterdir(), key=lambda entry: entry.name)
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

    with ThreadPoolExecutor(max_workers=_TOGETHER) as workers:
        # Each one's hash, which is part of what it is.
        list(workers.map(_hash, scanned))
        # Decided, but for those that have to greet first: they are greeted side
        # by side.
        decided = [
            _decide(found, original, policy, greetings) for found, original in zip(scanned, _originals(scanned))
        ]
        greeted = [
            workers.submit(_greet, found, greetings, limit) if stands is None else None
            for found, stands in zip(scanned, decided)
        ]
        roster = [stands if greeting is None else greeting.result() for stands, greeting in zip(decided, greeted)]
    _refuse_twins(roster)
    return roster


def _hash(scanned: _Scanned) -> None:
    """Take the hash of a scanned cartridge's directory. A bundled one's is the
    one its build recorded."""
    found = scanned.found
    if scanned.recorded is not None:
        found.sha256 = scanned.recorded.sha256
        return
    try:
        found.sha256 = hash_cartridge_directory(found.version_dir)
    except (OSError, CartridgeJsonError) as e:
        if scanned.fault is None:
            logger.error("cartridge directory cannot be hashed (%s) — surfacing as incompatible: %s", found.version_dir, e)
            scanned.fault = _error_now(
                CartridgeAttachmentErrorKind.ENTRY_POINT_MISSING,
                f"Cartridge directory not hashable at '{found.version_dir}': {e}",
            )


def _decide(
    scanned: _Scanned, original: Optional[Path], policy: DiscoveryPolicy, greetings: Greetings
) -> Optional[DiscoveredCartridge]:
    """Where a cartridge stands, by what is on disk, what ``policy`` says and who
    has greeted, decided by the proved model
    (``CapDAG.Registry.Standing.standingOf``); ``None`` when it is to be started
    first. ``original`` is the folder of the installed cartridge this one is a
    copy of."""
    Kind = CartridgeAttachmentErrorKind
    found = scanned.found
    found.arrived_unix_seconds = _arrived(found.version_dir)

    # Everything asked is asked here, and the model says what decides.
    copy = policy.copy_of_own(found)
    if copy is None and original is not None:
        copy = (
            f"{found.id} {found.version} is installed in {original}, and there is a copy of it in "
            f"{found.version_dir}. Remove the copy."
        )
    entry_point = interpreter = quarantined = known = None
    if scanned.fault is None:
        entry_point = scanned.cartridge.resolve_entry_point(found.version_dir)
        interpreter = scanned.cartridge.interpreter_path()
        quarantined = policy.quarantined(found, entry_point)
        if scanned.recorded is not None:
            # The wire shape a HELLO probe yields, so a bundled cartridge's caps
            # reach the host as a probed one's do.
            known = [group.to_dict() for group in scanned.recorded.cap_groups]
        else:
            known = greetings._of(found.sha256, entry_point, interpreter)
    disabled = policy.disabled(found)
    listing = policy.listing(found)
    held = {
        Listed: model.RegistryListingListed(),
        NotListed: model.RegistryListingNotListed(),
        NoAnswer: None,
    }[type(listing)]
    decision = model.standing_of(model.CartridgeFacts(
        copy=copy is not None,
        faulty=scanned.fault is not None,
        quarantined=quarantined is not None,
        disabled=disabled is not None,
        voucher=model.CartridgeVoucherRegistry(held),
        greeting=model.CartridgeGreetingNotYet() if known is None else model.CartridgeGreetingGreeted(),
    ))
    if isinstance(decision, model.StandingDecisionGreet):
        return None

    standing = decision.standing
    if isinstance(standing, model.StandingAttached):
        return DiscoveredCartridgeDirectory(
            entry_point=entry_point,
            interpreter=interpreter,
            version_dir=found.version_dir,
            id=found.id,
            channel=found.channel,
            registry_url=found.registry_url,
            version=found.version,
            cap_groups=known,
            sha256=found.sha256,
            bundled=scanned.recorded is not None,
        )
    if isinstance(standing, model.StandingHeldBack):
        error = _error_now(Kind.REGISTRY_UNVERIFIED, listing.message)
    elif isinstance(standing.why, model.RefusedForFaulty):
        error = scanned.fault
    elif isinstance(standing.why, model.RefusedForCopy):
        error = _error_now(Kind.DUPLICATE, copy)
    elif isinstance(standing.why, model.RefusedForQuarantined):
        error = _error_now(Kind.QUARANTINED, quarantined)
    elif isinstance(standing.why, model.RefusedForDisabled):
        error = _error_now(Kind.DISABLED, disabled)
    elif isinstance(standing.why, model.RefusedForNotListed):
        error = _error_now(Kind.NOT_LISTED, listing.message)
    else:
        raise RuntimeError("BUG: a cartridge not started yet has not failed to greet")
    return _incompatible(found, greetings._declared(found.sha256) if known is None else cap_urns_of(known), error)


def _incompatible(
    found: FoundCartridge, declared_caps: List[str], error: CartridgeAttachmentError
) -> DiscoveredCartridgeIncompatible:
    return DiscoveredCartridgeIncompatible(
        version_dir=found.version_dir,
        id=found.id,
        channel=found.channel,
        registry_url=found.registry_url,
        version=found.version,
        sha256=found.sha256,
        declared_caps=declared_caps,
        error=error,
    )


def _originals(scanned: List[_Scanned]) -> List[Optional[Path]]:
    """For each cartridge the scan came to, the folder of the installed one it is
    a copy of: one of the same full identity, which stands in the folder of its
    name (``{id}/{version}/``) where this one does not."""

    def in_its_own_folder(found: FoundCartridge) -> bool:
        return found.version_dir.parent.name.lower() == found.id.lower()

    placed: Dict[CartridgeAddress, Path] = {}
    for each in scanned:
        if each.found.sha256 and in_its_own_folder(each.found):
            placed.setdefault(each.found.address(), each.found.version_dir)
    return [
        placed.get(each.found.address()) if each.found.sha256 and not in_its_own_folder(each.found) else None
        for each in scanned
    ]


def _refuse_twins(roster: List[DiscoveredCartridge]) -> None:
    """Refuse the twins among what a discovery attaches."""
    attached = [at for at, found in enumerate(roster) if isinstance(found, DiscoveredCartridgeDirectory)]
    addresses = [
        FoundCartridge(
            version_dir=found.version_dir,
            id=found.id,
            channel=found.channel,
            registry_url=found.registry_url,
            version=found.version,
            sha256=found.sha256,
        )
        for found in (roster[at] for at in attached)
    ]
    for place, message in twins_among([a.address() for a in addresses], lambda at: str(addresses[at].version_dir)):
        roster[attached[place]] = _incompatible(
            addresses[place],
            cap_urns_of(roster[attached[place]].cap_groups),
            _error_now(CartridgeAttachmentErrorKind.DUPLICATE, message),
        )


def _greet(scanned: _Scanned, greetings: Greetings, limit: float) -> DiscoveredCartridge:
    """Start a cartridge for what it can do, classify it by whether it says so,
    and remember its greeting."""
    found, cj = scanned.found, scanned.cartridge
    entry_point, interpreter = cj.resolve_entry_point(found.version_dir), cj.interpreter_path()
    try:
        cap_groups = probe_cartridge_cap_groups(entry_point, interpreter, limit)
    except Exception as e:
        logger.error(
            "Failed to probe cartridge entry point (%s) — surfacing as incompatible: %s",
            found.version_dir,
            e,
        )
        return _incompatible(
            found,
            greetings._declared(found.sha256),
            _error_now(
                CartridgeAttachmentErrorKind.HANDSHAKE_FAILED, f"HELLO handshake / cap discovery probe failed: {e}"
            ),
        )
    greetings._remember(found.sha256, _Greeting(entry_point, interpreter, cap_groups))
    return DiscoveredCartridgeDirectory(
        entry_point=entry_point,
        interpreter=interpreter,
        version_dir=found.version_dir,
        id=found.id,
        channel=found.channel,
        registry_url=found.registry_url,
        version=found.version,
        cap_groups=cap_groups,
        sha256=found.sha256,
        bundled=False,
    )


def _recorded_versions(version_dirs: List[Path]) -> List[Path]:
    """A cartridge's version directories without those that hold no
    ``cartridge.json``, which are no installed versions: an installer may be
    writing one, and the version that works goes on working. Where none holds
    one, all of them, for the cartridge to be refused and not left out."""

    def holds_a_record(version_dir: Path) -> bool:
        try:
            (version_dir / "cartridge.json").stat()
        except FileNotFoundError:
            return False
        except OSError:
            pass  # It is there, and reading it says what is wrong.
        return True

    return [each for each in version_dirs if holds_a_record(each)] or version_dirs


def _scan_channel_root(
    scan_root: Path,
    slug_dir: Path,
    folder: Optional[RegistryFolder],
    folder_error: Optional[CharterError],
    identity: DiscoveryIdentity,
    scanned: List[_Scanned],
) -> None:
    """Scan one ``{slug}/{channel}/`` root: look at the version a host takes of
    each cartridge name directory against the host identity and the registry
    folder it sits under — opened through the charter stored in it, or
    ``folder_error`` why it could not be. Appends results to
    ``scanned``; starts none."""
    try:
        name_entries = sorted(scan_root.iterdir(), key=lambda entry: entry.name)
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

        version_dirs = _recorded_versions(version_dirs)
        if folder is not None and folder.charter is not None:
            version_dir = held_version_dir(version_dirs, folder, identity.fabric_manifest_version)
        else:
            version_dir = newest_version_dir(version_dirs)

        path_derived_name = name_dir.name or "unknown"
        path_derived_version = version_dir.name or "unknown"
        placed = FoundCartridge(
            version_dir=version_dir, id=path_derived_name, channel=identity.channel, registry_url=None,
            version=path_derived_version,
        )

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
            scanned.append(_Scanned(placed, fault=_error_now(
                CartridgeAttachmentErrorKind.MISPLACED,
                f"the registry folder {slug_dir} has no charter that reads: {folder_error}",
            )))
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
            kind = CartridgeAttachmentErrorKind.MANIFEST_INVALID
            message = f"cartridge.json failed to load in the registry folder '{folder.slug}': {e}"
            if isinstance(e, CartridgeJsonRegistryFolderMismatch):
                kind = CartridgeAttachmentErrorKind.MISPLACED
            elif isinstance(e, CartridgeJsonNotFound):
                message = (
                    f"The record of {path_derived_name} {path_derived_version} is missing: there is no "
                    f"cartridge.json in {version_dir}. Install it again."
                )
            logger.error(
                "cartridge.json invalid or mis-placed in the registry folder '%s' (%s) — "
                "surfacing as incompatible: %s",
                folder.slug,
                version_dir,
                e,
            )
            placed.registry_url = identity.registry_url
            scanned.append(_Scanned(placed, fault=_error_now(kind, message)))
            continue

        found = FoundCartridge(
            version_dir=version_dir, id=cj.name, channel=CartridgeChannel(cj.channel), registry_url=cj.registry_url,
            version=cj.version,
        )
        admitted = admission(cj, AttachTerms.of(identity))
        if path_derived_name.lower() != cj.name.lower() or path_derived_version != cj.version:
            admitted = Refusal(
                CartridgeAttachmentErrorKind.MISPLACED,
                f"The folder {version_dir} is not where {cj.name} {cj.version} belongs: its cartridge.json says "
                f"{cj.name} {cj.version}, which is installed in {Path(cj.name) / cj.version}.",
            )
        if isinstance(admitted, Refusal):
            logger.error(
                "cartridge refused (%s, %s %s) — surfacing as incompatible: %s",
                version_dir,
                cj.name,
                cj.version,
                admitted.message,
            )
            scanned.append(_Scanned(found, fault=admitted.at(_unix_seconds_now())))
            continue
        scanned.append(_Scanned(found, cartridge=cj, recorded=admitted.bundled))
