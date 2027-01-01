"""Shared cartridge discovery.

A look at the folder (:func:`look`) reads what is installed, asks the host's
policy (:class:`DiscoveryPolicy`) and what each cartridge said when it greeted
(:class:`~capdag.bifaci.cartridge_greetings.Greetings`), and classifies each
installed version as attachable (``Directory``) or ``Incompatible``. It starts no
cartridge, so it waits for none. One that nothing refuses or holds back, and that
has not greeted yet, is held back for that alone, and greeted apart
(:class:`Greeter`). A bundled cartridge needs no greeting: its build's signed
bundle manifest records what it would say, and its bytes are held to that manifest
when a host starts it. This is the single source of truth used by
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
import queue
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from functools import cmp_to_key
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Union

from capdag import _formal as model
from capdag.bifaci.bundle_manifest import BundledCartridge, BundleError, BundleProof
from capdag.bifaci.cartridge_address import CartridgeAddress
from capdag.bifaci.cartridge_greetings import GreetingKey, Greetings, KeptGreeting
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
from capdag.bifaci.hosted import STDERR_DRAIN_GRACE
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
    #: Where it stands, as the model says it.
    standing: Any = None
    #: Its directory holds other files by now, those of an update that has not
    #: greeted yet, or is gone.
    files_gone: bool = False
    #: What its folder held when it was decided, and what its greeting is kept under.
    installation: Optional["Installation"] = None
    greeted_as: Optional[GreetingKey] = None

    def address(self) -> CartridgeAddress:
        """Its full identity."""
        return CartridgeAddress(self.registry_url, self.channel, self.id, self.version, self.sha256)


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
    #: Where it stands, as the model says it.
    standing: Any = None
    #: What its folder held when it was decided, and what its greeting is kept under.
    installation: Optional["Installation"] = None
    greeted_as: Optional[GreetingKey] = None

    def address(self) -> CartridgeAddress:
        """Its full identity."""
        return CartridgeAddress(self.registry_url, self.channel, self.id, self.version, self.sha256)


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
        with stream:
            while chunk := stream.read1(4096):
                self._bytes = (self._bytes + chunk)[-PROBE_STDERR_TAIL:]

    def text(self) -> str:
        """What was drained of a process that has ended: the drain is given
        :data:`STDERR_DRAIN_GRACE` to read to its last line. A process it left may
        hold the stream open, and what was read by then is what is taken."""
        self._thread.join(timeout=STDERR_DRAIN_GRACE)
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
        # What is said of a failure names no folder: cartridges of the same bytes in
        # several greet once, and share what came of it.
        raise RuntimeError(f"it could not be started: {e.strerror or e}") from e
    stderr_tail = _StderrTail(child.stderr)

    # The time is kept beside the greeting, not by it: stopping the process does
    # not end a read of output that a process it left holds open. The thread that
    # reads closes what it reads.
    greeting: "queue.SimpleQueue" = queue.SimpleQueue()

    def greet() -> None:
        with child.stdout:
            try:
                reader, writer = FrameReader(child.stdout), FrameWriter(child.stdin)
                result = handshake(reader, writer)
                verify_identity(reader, writer)
                greeting.put(result)
            except Exception as e:  # the greeting's failure, said below
                greeting.put(e)

    threading.Thread(target=greet, name="probe-greeting", daemon=True).start()
    try:
        result = greeting.get(timeout=limit)
    except queue.Empty:
        result = None
    # It is stopped as soon as it has said what it can do, or failed to, and is
    # collected.
    launch.end(child)
    child.wait()
    try:
        child.stdin.close()
    except BrokenPipeError:
        pass  # What a cartridge that has ended was still to be told.
    if result is None:
        raise RuntimeError(_with_stderr(
            f"it was started but did not greet its host within {limit:g} s, so it was stopped", stderr_tail
        ))
    if isinstance(result, Exception):
        raise RuntimeError(_with_stderr(f"it was started and did not greet its host: {result}", stderr_tail)) from result

    manifest = result.manifest
    try:
        parsed = json.loads(manifest)
    except Exception as e:
        preview = manifest[: min(len(manifest), 500)]
        raise RuntimeError(f"it greeted its host with a manifest that cannot be taken ({e}): {preview!r}") from e

    cap_groups = parsed.get("cap_groups")
    if cap_groups is None:
        raise RuntimeError("it greeted its host with a manifest that has no cap_groups")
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
    #: What the folder held when its ``cartridge.json`` was read.
    installation: Optional["Installation"] = None
    #: The hash its folder had when it was last read. It is another than ``found``'s
    #: where the cartridge has written beside itself since it was decided.
    on_disk: str = ""

    def greets_as(self) -> GreetingKey:
        """What the greeting of a cartridge whose ``cartridge.json`` reads is kept
        under."""
        return GreetingKey(self.found.sha256, self.cartridge.entry, self.cartridge.interpreter)


#: Which file one is, and as it was left: its device, its id, its size and its time.
_File = Tuple[int, int, int, int]


@dataclass(frozen=True)
class Installation:
    """One installation of a cartridge: its version folder, and what its
    ``cartridge.json`` and the program it is started as are there, which files they are
    and as they were left. An installation that lands in the folder writes others, and
    is another; what a cartridge writes beside itself changes its bytes, and not which
    installation it is."""

    version_dir: Path
    record: Optional[_File]
    program: Optional[_File]

    @classmethod
    def of(cls, version_dir: Path, entry: Path) -> "Installation":
        """The installation a version folder holds now, of a cartridge started as
        ``entry``."""
        return cls(version_dir, _file_at(version_dir / "cartridge.json"), _file_at(entry))

    def is_still(self, other: Optional["Installation"]) -> bool:
        """Whether both are the one installation: the same files, untouched, in the
        same folder. Without its record or its program it is none."""
        return self == other and self.record is not None and self.program is not None


def _file_at(path: Path) -> Optional[_File]:
    """The file at ``path``; ``None`` when there is none."""
    try:
        file = Path(path).stat()
    except OSError:
        return None
    return file.st_dev, file.st_ino, file.st_size, file.st_mtime_ns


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

    This is one whole answer, for who wants to wait for it: the greetings are
    waited for together, ``limit`` seconds, as long as one of them has, and a
    cartridge not reached by then awaits its greeting still. The roster keeps the
    order of the folders.
    :class:`~capdag.bifaci.installed_cartridges.InstalledCartridges` waits for
    none.
    """
    greeter = Greeter(greetings, limit)
    # The first of them have all of the limit, and end a moment after it when they
    # say nothing.
    until = time.monotonic() + limit + 2 * STDERR_DRAIN_GRACE
    while True:
        found = look(cartridges_root, identity)
        found.read_others(greetings)
        found.retain_greetings([], greetings)
        awaiting = found.await_greeting(policy, greetings)
        ended: "queue.SimpleQueue[GreetingEnd]" = queue.SimpleQueue()

        def end_of(end: GreetingEnd) -> None:
            greeter.release(end.installation)
            ended.put(end)

        # This is one answer, by what the policy says as it begins.
        greeter.greet(awaiting, lambda scanned: True, end_of)
        replaced = over = False
        for _ in awaiting:
            try:
                end = ended.get(timeout=max(0.001, until - time.monotonic()))
            except queue.Empty:
                over = True
                break
            replaced = replaced or end.replaced
            found.greeted(end)
        if over or not replaced:
            return found.stands(policy, greetings)


@dataclass(frozen=True)
class GreetingEnd:
    """What the end of a cartridge's greeting came to for its folder."""

    installation: "Installation"
    #: The hash the folder has: a cartridge may write beside itself as it greets.
    now: str
    #: Another installation has landed in the folder by now, of which the greeting
    #: says nothing.
    replaced: bool


class Greeter:
    """Greets cartridges beside everything else, :data:`_TOGETHER` at most at a
    time, ``limit`` seconds each: no installation twice at once, whatever bytes it has
    by then, and the same bytes in two folders, started the same way, once."""

    def __init__(self, greetings: Greetings, limit: float) -> None:
        self._greetings = greetings
        self._limit = limit
        self._places = threading.Semaphore(_TOGETHER)
        self._lock = threading.Lock()
        self._under_way: List[Tuple[Installation, GreetingKey]] = []

    def greet(
        self,
        awaiting: List["_Scanned"],
        awaited: Callable[["_Scanned"], bool],
        ended: Callable[[GreetingEnd], Any],
    ) -> None:
        """Have each of these cartridges greeted that is not under way already, and
        call ``ended`` as each greeting has ended and is kept, which is to
        :meth:`release` it. It waits for none. One is asked about again when a place is
        free for it: where ``awaited`` says that it waits no more, and has released it,
        it is not started."""
        with self._lock:
            for scanned in awaiting:
                if not self._goes_on_locked(scanned):
                    self._under_way.append((scanned.installation, scanned.greets_as()))
                    threading.Thread(
                        target=self._greet, args=(scanned, awaited, ended), name="cartridge-greeter", daemon=True
                    ).start()

    def release(self, ended: "Installation") -> None:
        """End the greeting of an installation, or its wait for one: it may be greeted
        again. Whoever decides by its end releases it in the same step, so that nobody finds it
        neither under way nor decided."""
        with self._lock:
            self._under_way = [each for each in self._under_way if not each[0].is_still(ended)]

    def _goes_on_locked(self, scanned: "_Scanned") -> bool:
        """Whether the installation is being greeted, or another folder with the same
        bytes is. An installation that landed in the folder of one that is being
        greeted waits for nothing. Caller holds ``self._lock``."""
        return any(
            installation.is_still(scanned.installation)
            or (installation.version_dir != scanned.found.version_dir and key == scanned.greets_as())
            for installation, key in self._under_way
        )

    def _greet(
        self, scanned: "_Scanned", awaited: Callable[["_Scanned"], bool], ended: Callable[[GreetingEnd], Any]
    ) -> None:
        with self._places:
            if not awaited(scanned):
                return
            end = _greet(scanned, self._greetings, self._limit)
        ended(end)


@dataclass
class Look:
    """What a look at the folder of installed cartridges found, in the order of
    their folders."""

    scanned: List["_Scanned"] = field(default_factory=list)
    #: For each, the folder of the installed cartridge it is a copy of.
    originals: List[Optional[Path]] = field(default_factory=list)
    #: The version folders a host takes no cartridge from, another version of theirs
    #: being taken.
    others: List[Path] = field(default_factory=list)
    #: Their hashes; ``None`` when :meth:`read_others` needed none.
    other_hashes: Optional[Set[str]] = None
    #: The hashes of the folders :meth:`holds` has read, by folder.
    read: Dict[Path, str] = field(default_factory=dict)

    def stands(self, policy: DiscoveryPolicy, greetings: Greetings) -> List[DiscoveredCartridge]:
        """Where each cartridge of the look stands, by what ``policy`` says now and
        what each said when it greeted."""
        roster = [
            _decide(scanned, original, policy, greetings) for scanned, original in zip(self.scanned, self.originals)
        ]
        _refuse_twins(roster)
        return roster

    def await_greeting(self, policy: DiscoveryPolicy, greetings: Greetings) -> List["_Scanned"]:
        """The cartridges of the look that are held back for their greeting alone:
        one of each that greet alike."""
        awaiting = {}
        for scanned, original in zip(self.scanned, self.originals):
            if awaits_greeting(_decide(scanned, original, policy, greetings).standing):
                awaiting.setdefault(scanned.greets_as(), scanned)
        return list(awaiting.values())

    def greeted(self, end: GreetingEnd) -> None:
        """Know an installation that has greeted by the hash its folder has now,
        whatever bytes the look read there."""
        for scanned in self.scanned:
            if not end.replaced and end.installation.is_still(scanned.installation):
                scanned.found.sha256 = scanned.on_disk = end.now

    def carry_over(self, before: List[DiscoveredCartridge], greetings: Greetings) -> None:
        """Have the installations that ``before``, the host's picture so far, had, and
        that had greeted, keep the hash they were decided under, where their folders have other bytes by now: what
        a cartridge writes beside itself as it serves, a cache or a log, makes no other
        cartridge of it. What it said is kept for the bytes it has now as well, so that
        the host knows it when it starts again. A bundled one is no part of this: its
        hash is the one its build recorded, and it is held to it. One that did not greet
        is not carried over, and is tried again with its other bytes."""
        for now in self.scanned:
            if now.fault is not None or now.recorded is not None:
                continue
            for was in before:
                if not now.installation.is_still(was.installation) or now.on_disk == was.sha256:
                    continue
                said = greetings.of(was.greeted_as)
                if said is None or said.failed is not None:
                    continue
                if greetings.of(now.greets_as()) is None:
                    greetings.keep(now.greets_as(), said)
                now.found.sha256 = was.sha256
        # A copy is one of the bytes that the one in its own folder is known by.
        self.originals = _originals(self.scanned)

    def read_others(self, greetings: Greetings) -> None:
        """Read the versions that are not taken, when a greeting is kept that may be
        of one of them. Folders are read here, so no lock is held."""
        if not greetings.within(self._installed()):
            with ThreadPoolExecutor(max_workers=_TOGETHER) as workers:
                self.other_hashes = set(workers.map(_hash_of, self.others))

    def retain_greetings(self, before: List[DiscoveredCartridge], greetings: Greetings) -> None:
        """Drop the greetings of bytes that no installed version has, and none in
        ``before``, the host's picture so far, once :meth:`read_others` has found that
        there may be some, and the look knows what has greeted since it read the
        folders."""
        if self.other_hashes is not None:
            installed = self._installed() | self.other_hashes | {was.sha256 for was in before}
            if not greetings.within(installed):
                greetings.retain(installed)

    def _installed(self) -> Set[str]:
        """The hashes of the versions that are taken, those they were decided under and
        those their folders have."""
        return {each for scanned in self.scanned for each in (scanned.found.sha256, scanned.on_disk)}

    def holds(self, former: DiscoveredCartridgeDirectory) -> bool:
        """Whether the folder of a cartridge that stood before holds it still: the same
        installation, whatever it has written beside itself, or the same bytes. Each
        folder is read once for a look."""
        for scanned in self.scanned:
            if scanned.found.version_dir == former.version_dir:
                return scanned.found.sha256 == former.sha256
        entry = getattr(former, "entry_point", None)
        if entry is not None and former.installation is not None:
            if former.installation.is_still(Installation.of(former.version_dir, entry)):
                return True
        if former.version_dir not in self.read:
            self.read[former.version_dir] = _hash_of(former.version_dir)
        return self.read[former.version_dir] == former.sha256


def _hash_of(version_dir: Path) -> str:
    """The hash of a version folder; empty when it is gone or cannot be read."""
    try:
        return hash_cartridge_directory(version_dir)
    except (OSError, CartridgeJsonError):
        return ""


def awaits_greeting(standing: Any) -> bool:
    """Whether a cartridge is held back because it has not greeted yet."""
    return isinstance(standing, model.StandingHeldBack) and isinstance(standing.awaits, model.HeldForGreeting)


def look(cartridges_root: Path, identity: DiscoveryIdentity) -> Look:
    """Look at the folder, starting no cartridge. ``RuntimeError`` when a folder
    that is there cannot be read."""
    found = Look()
    if not cartridges_root.is_dir():
        return found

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
        _scan_channel_root(scan_root, slug_dir, folder, folder_error, identity, found)

    # Each one's hash, which is part of what it is.
    with ThreadPoolExecutor(max_workers=_TOGETHER) as workers:
        list(workers.map(_hash, found.scanned))
    found.originals = _originals(found.scanned)
    return found


def _hash(scanned: _Scanned) -> None:
    """Take the hash of a scanned cartridge's directory. A bundled one's is the
    one its build recorded."""
    found = scanned.found
    found.arrived_unix_seconds = _arrived(found.version_dir)
    if scanned.recorded is not None:
        found.sha256 = scanned.recorded.sha256
        return
    try:
        found.sha256 = scanned.on_disk = hash_cartridge_directory(found.version_dir)
    except (OSError, CartridgeJsonError) as e:
        if scanned.fault is None:
            logger.error("cartridge directory cannot be hashed (%s) — surfacing as incompatible: %s", found.version_dir, e)
            scanned.fault = _error_now(
                CartridgeAttachmentErrorKind.ENTRY_POINT_MISSING,
                f"Cartridge directory not hashable at '{found.version_dir}': {e}",
            )


def _decide(
    scanned: _Scanned, original: Optional[Path], policy: DiscoveryPolicy, greetings: Greetings
) -> DiscoveredCartridge:
    """Where a cartridge stands, by what is on disk, what ``policy`` says and what it
    said when it greeted, decided by the proved model
    (``CapDAG.Registry.Standing.standingOf``). ``original`` is the folder of the
    installed cartridge this one is a copy of."""
    Kind = CartridgeAttachmentErrorKind
    found = scanned.found

    # Everything asked is asked here, and the model says what decides.
    copy = policy.copy_of_own(found)
    if copy is None and original is not None:
        copy = (
            f"{found.id} {found.version} is installed in {original}, and there is a copy of it in "
            f"{found.version_dir}. Remove the copy."
        )
    entry_point = quarantined = said = greeted_as = None
    if scanned.fault is None:
        entry_point = scanned.cartridge.resolve_entry_point(found.version_dir)
        quarantined = policy.quarantined(found, entry_point)
        if scanned.recorded is not None:
            # The wire shape a HELLO probe yields, so a bundled cartridge's caps
            # reach the host as a probed one's do.
            said = KeptGreeting(cap_groups=[group.to_dict() for group in scanned.recorded.cap_groups])
        else:
            greeted_as = scanned.greets_as()
            said = greetings.of(greeted_as)
    disabled = policy.disabled(found)
    listing = policy.listing(found)
    held = {
        Listed: model.RegistryListingListed(),
        NotListed: model.RegistryListingNotListed(),
        NoAnswer: None,
    }[type(listing)]
    if said is None:
        greeting = model.CartridgeGreetingNotYet()
    else:
        greeting = model.CartridgeGreetingGreeted() if said.failed is None else model.CartridgeGreetingFailed()
    standing = model.standing_of(model.CartridgeFacts(
        copy=copy is not None,
        faulty=scanned.fault is not None,
        quarantined=quarantined is not None,
        disabled=disabled is not None,
        voucher=model.CartridgeVoucherRegistry(held),
        greeting=greeting,
    ))

    if isinstance(standing, model.StandingAttached):
        return DiscoveredCartridgeDirectory(
            entry_point=entry_point,
            interpreter=scanned.cartridge.interpreter_path(),
            version_dir=found.version_dir,
            id=found.id,
            channel=found.channel,
            registry_url=found.registry_url,
            version=found.version,
            cap_groups=said.cap_groups,
            sha256=found.sha256,
            bundled=scanned.recorded is not None,
            standing=standing,
            installation=scanned.installation,
            greeted_as=greeted_as,
        )
    if awaits_greeting(standing):
        error = _error_now(Kind.AWAITS_GREETING, "It is being started for the first time, to see what it can do.")
    elif isinstance(standing, model.StandingHeldBack):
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
    elif isinstance(standing.why, model.RefusedForNoGreeting):
        error = said.failed
    else:
        raise RuntimeError(f"BUG: a cartridge stands as {standing!r}, and nothing says why")
    declared = greetings.declared(found.sha256) if said is None or said.failed is not None else cap_urns_of(said.cap_groups)
    return replace(
        _incompatible(found, declared, error, standing), installation=scanned.installation, greeted_as=greeted_as
    )


def _incompatible(
    found: FoundCartridge, declared_caps: List[str], error: CartridgeAttachmentError, standing: Any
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
        standing=standing,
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
            roster[attached[place]].standing,
        )


def _greet(scanned: _Scanned, greetings: Greetings, limit: float) -> GreetingEnd:
    """Start a cartridge for what it can do, and keep what it said, or why it did not
    greet, for the bytes its folder has by then: a cartridge may write beside itself,
    a cache or a log, and would else be another one at the next look, to be greeted
    again for ever. Of an installation that landed meanwhile it says nothing, and
    nothing is kept."""
    found, cj = scanned.found, scanned.cartridge
    try:
        said = KeptGreeting(cap_groups=probe_cartridge_cap_groups(
            cj.resolve_entry_point(found.version_dir), cj.interpreter_path(), limit
        ))
    except Exception as e:
        logger.error(
            "Failed to probe cartridge entry point (%s) — surfacing as incompatible: %s", found.version_dir, e
        )
        said = KeptGreeting(failed=_error_now(
            CartridgeAttachmentErrorKind.HANDSHAKE_FAILED, str(e)
        ))
    now = _hash_of(found.version_dir)
    # The record is looked at after the bytes, so that an installation that lands
    # while they are read is seen.
    replaced = not now or not scanned.installation.is_still(
        Installation.of(found.version_dir, cj.resolve_entry_point(found.version_dir))
    )
    if not replaced:
        greetings.keep(replace(scanned.greets_as(), sha256=now), said)
    return GreetingEnd(scanned.installation, now, replaced)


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
    look: Look,
) -> None:
    """Scan one ``{slug}/{channel}/`` root: look at the version a host takes of
    each cartridge name directory against the host identity and the registry
    folder it sits under — opened through the charter stored in it, or
    ``folder_error`` why it could not be. Appends what it
    finds to ``look``; starts none."""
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

        look.others.extend(each for each in version_dirs if each != version_dir)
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
            look.scanned.append(_Scanned(placed, fault=_error_now(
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
            record = _file_at(version_dir / "cartridge.json")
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
            # It is of the folder it lies in, whatever registry the host is of.
            placed.registry_url = folder.anchor
            look.scanned.append(_Scanned(placed, fault=_error_now(kind, message)))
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
            look.scanned.append(_Scanned(found, fault=admitted.at(_unix_seconds_now())))
            continue
        look.scanned.append(_Scanned(found, cartridge=cj, recorded=admitted.bundled, installation=Installation(
            version_dir, record, _file_at(cj.resolve_entry_point(version_dir))
        )))
