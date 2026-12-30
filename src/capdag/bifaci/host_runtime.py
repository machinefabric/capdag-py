"""Multi-Cartridge Host — Manages N cartridge binaries with cap-based routing.

The CartridgeHost is the host-side runtime that manages all communication with
cartridge processes. It handles:

- Cartridge registration for on-demand spawning
- Cartridge attachment for pre-connected cartridges
- HELLO handshake and limit negotiation
- Cap-based request routing (REQ → correct cartridge)
- Request continuation routing (STREAM_START/CHUNK/STREAM_END/END → by req_id)
- Heartbeat handling (local, not forwarded)
- Cartridge death detection with pending request ERR
- Aggregate capability advertisement

This matches the Rust CartridgeHostRuntime and Go CartridgeHost architectures exactly.

Usage:
```python
from capdag.cartridge_host_runtime import CartridgeHost

host = CartridgeHost()
host.register_cartridge("/path/to/cartridge", ["cap:convert"])
host.run(relay_reader, relay_writer, resource_fn=lambda: b"")
```
"""

import hashlib
import logging
import json
import os
import signal
import subprocess
import sys
import threading
import queue
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, List, Optional, Tuple
from dataclasses import dataclass, field

from capdag.bifaci import cartridge_log, launch
from capdag.bifaci.frame import (
    AttributionClass,
    Frame,
    FrameType,
    Limits,
    DropReason,
    CreditDirection,
    DEFAULT_MAX_FRAME,
    DEFAULT_MAX_CHUNK,
    DEFAULT_MAX_REORDER_BUFFER,
)
from capdag.bifaci.io import (
    FrameReader,
    FrameWriter,
    handshake,
    verify_identity,
    CborError,
    UnexpectedEofError,
)
from capdag.bifaci.cartridge_start import CARTRIDGE_START_TIMEOUT
from capdag.bifaci.relay_switch import (
    InstalledCartridgeRecord,
    CartridgeLifecycle,
    CartridgeAttachmentError,
    CartridgeAttachmentErrorKind,
    CartridgeRuntimeStats,
    _installed_cartridge_record_to_wire,
)
from capdag.bifaci.cartridge_repo import CartridgeChannel
from capdag.bifaci.cartridge_address import (
    TARGET_CARTRIDGE_META,
    CartridgeAddress,
    take_target_cartridge,
)
from capdag.bifaci.cartridge_json import hash_cartridge_directory
from capdag.bifaci.bundle_manifest import BundleError, verify_content
from capdag.bifaci.stats import DropCounters, HostProtocolStats, StragglerCounters
from capdag.urn.cap_urn import CapUrn, CapUrnError


# =========================================================================
# Error types
# =========================================================================

class AsyncHostError(Exception):
    """Base error for cartridge host"""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class CborErrorWrapper(AsyncHostError):
    """CBOR error wrapper"""
    pass


class IoError(AsyncHostError):
    """I/O error"""
    pass


class CartridgeError(AsyncHostError):
    """Cartridge returned error"""

    def __init__(self, code: str, message: str):
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.error_message = message


class UnexpectedFrameType(AsyncHostError):
    """Unexpected frame type"""

    def __init__(self, frame_type: FrameType):
        super().__init__(f"Unexpected frame type: {frame_type}")
        self.frame_type = frame_type


class ProcessExited(AsyncHostError):
    """Cartridge process exited unexpectedly"""

    def __init__(self):
        super().__init__("Cartridge process exited unexpectedly")


class Handshake(AsyncHostError):
    """Handshake failed"""
    pass


class Closed(AsyncHostError):
    """Host is closed"""

    def __init__(self):
        super().__init__("Host is closed")


class SendError(AsyncHostError):
    """Send error: channel closed"""

    def __init__(self):
        super().__init__("Send error: channel closed")


class RecvError(AsyncHostError):
    """Receive error: channel closed"""

    def __init__(self):
        super().__init__("Receive error: channel closed")


class Protocol(AsyncHostError):
    """Generic protocol violation"""
    pass


class PeerInvokeNotSupported(AsyncHostError):
    """Peer invoke not supported for this cap URN"""

    def __init__(self, cap_urn: str):
        super().__init__(f"Peer invoke not supported: {cap_urn}")
        self.cap_urn = cap_urn


# =========================================================================
# Response types (used by test harnesses and interop)
# =========================================================================

@dataclass
class ResponseChunk:
    """A response chunk from a cartridge"""
    payload: bytes
    seq: int
    offset: Optional[int]
    len: Optional[int]
    is_eof: bool


class CartridgeResponse:
    """A complete response from a cartridge, which may be single or streaming"""

    def __init__(self, chunks: List[ResponseChunk]):
        """Create from list of chunks"""
        self.chunks = chunks

    @staticmethod
    def single(data: bytes) -> "CartridgeResponse":
        """Create single response"""
        chunk = ResponseChunk(payload=data, seq=0, offset=None, len=None, is_eof=True)
        return CartridgeResponse([chunk])

    @staticmethod
    def streaming(chunks: List[ResponseChunk]) -> "CartridgeResponse":
        """Create streaming response"""
        return CartridgeResponse(chunks)

    def is_single(self) -> bool:
        """Check if this is a single response"""
        return len(self.chunks) == 1 and self.chunks[0].seq == 0

    def is_streaming(self) -> bool:
        """Check if this is a streaming response"""
        return not self.is_single()

    def final_payload(self) -> Optional[bytes]:
        """Get the final chunk's payload (last chunk of streaming, or single payload)"""
        if not self.chunks:
            return None
        return self.chunks[-1].payload

    def concatenated(self) -> bytes:
        """Concatenate all payloads into a single buffer"""
        if self.is_single():
            return self.chunks[0].payload

        result = bytearray()
        for chunk in self.chunks:
            result.extend(chunk.payload)
        return bytes(result)


def cbor_decode_response(response: CartridgeResponse) -> CartridgeResponse:
    """CBOR-decode the raw payload from a CartridgeResponse.

    Cartridge emitters CBOR-encode each emission as a CBOR byte string.
    This function decodes the concatenated CBOR values and returns a new
    CartridgeResponse with decoded payloads.

    Raises on malformed CBOR — no silent fallbacks.
    """
    import io
    import cbor2

    raw = response.concatenated()
    if not raw:
        return CartridgeResponse.single(b"")

    decoded_chunks = []
    stream = io.BytesIO(raw)
    seq = 0
    while stream.tell() < len(raw):
        value = cbor2.CBORDecoder(stream).decode()
        if isinstance(value, bytes):
            payload = value
        elif isinstance(value, str):
            payload = value.encode("utf-8")
        elif isinstance(value, (int, float, bool, list, dict)):
            payload = json.dumps(value).encode("utf-8")
        elif value is None:
            payload = b"null"
        else:
            raise ValueError(
                f"Cannot decode CBOR value of type {type(value).__name__} to bytes"
            )
        decoded_chunks.append(ResponseChunk(
            payload=payload, seq=seq, offset=None, len=None, is_eof=False
        ))
        seq += 1

    if not decoded_chunks:
        raise ValueError("No CBOR values found in response payload")

    decoded_chunks[-1].is_eof = True

    if len(decoded_chunks) == 1:
        return CartridgeResponse.single(decoded_chunks[0].payload)
    return CartridgeResponse.streaming(decoded_chunks)


# =========================================================================
# How a cartridge died
# =========================================================================

# How long a cartridge whose output ended on its own is given to exit before
# the host takes it to be still running. A crashing process closes its output
# before it can be collected, so the end of the stream usually arrives first;
# asked at once, a crash read as a process still running. Mirrors the
# reference host's EXIT_WAIT_LIMIT.
EXIT_WAIT_LIMIT = 5.0


@dataclass(frozen=True)
class _StreamEnd:
    """How a cartridge's output stream ended, as its reader saw it."""
    # "closed": between two frames. "broken": a read failed, or the stream
    # ended part way through a frame. "malformed": the cartridge wrote
    # something that is not a frame.
    kind: str
    error: str = ""

    @staticmethod
    def closed() -> "_StreamEnd":
        return _StreamEnd("closed")

    @staticmethod
    def from_read_error(error: BaseException) -> "_StreamEnd":
        # A failed read is raised as the base CborError ("Read failed: …");
        # every subclass but UnexpectedEofError says the bytes were not a frame.
        if isinstance(error, UnexpectedEofError) or type(error) is CborError:
            return _StreamEnd("broken", str(error))
        if isinstance(error, CborError):
            return _StreamEnd("malformed", str(error))
        # The stream object itself failed (closed under the reader, an OS error).
        return _StreamEnd("broken", f"{type(error).__name__}: {error}")


_WINDOWS_EXCEPTIONS = {
    0x80000003: "STATUS_BREAKPOINT",
    0xC0000005: "STATUS_ACCESS_VIOLATION",
    0xC000001D: "STATUS_ILLEGAL_INSTRUCTION",
    0xC0000094: "STATUS_INTEGER_DIVIDE_BY_ZERO",
    0xC00000FD: "STATUS_STACK_OVERFLOW",
    0xC0000374: "STATUS_HEAP_CORRUPTION",
    0xC0000409: "STATUS_STACK_BUFFER_OVERRUN",
    0xC0000417: "STATUS_INVALID_CRUNTIME_PARAMETER",
    0xC0000420: "STATUS_ASSERTION_FAILURE",
}
_WINDOWS_STATUSES = {
    0xC0000135: "STATUS_DLL_NOT_FOUND",
    0xC0000139: "STATUS_ENTRYPOINT_NOT_FOUND",
    0xC000013A: "STATUS_CONTROL_C_EXIT",
    0xC0000142: "STATUS_DLL_INIT_FAILED",
}


def describe_windows_exit_code(code: int) -> str:
    """A Windows process's exit code, in words: a crash names the exception it
    ended with, a process the loader could not start the status that stopped
    it, and anything else is the program's own exit code."""
    code &= 0xFFFFFFFF
    if code in _WINDOWS_EXCEPTIONS:
        return f"exception 0x{code:08X} ({_WINDOWS_EXCEPTIONS[code]})"
    if code in _WINDOWS_STATUSES:
        return f"status 0x{code:08X} ({_WINDOWS_STATUSES[code]})"
    if code >= 0x80000000:
        return f"exit code {code - 0x100000000} (0x{code:08X})"
    return f"exit code {code}"


def describe_exit(returncode: int) -> str:
    """How a process ended, from its ``returncode``: its exit code, the signal
    that killed it, or on Windows the exception it ended with."""
    if sys.platform == "win32":
        return describe_windows_exit_code(returncode)
    if returncode < 0:
        number = -returncode
        try:
            return f"killed by signal {number} ({signal.Signals(number).name})"
        except ValueError:
            return f"killed by signal {number}"
    return f"exit code {returncode}"


def _death_report(cartridge: str, stream: _StreamEnd, process_end: tuple) -> str:
    """What happened to a cartridge that died without the host ending it: how
    its output ended and how its process did, in one sentence naming it.

    ``process_end`` is ``("exited", returncode)``, ``("killed",)`` (still
    running when the host gave up on it), ``("unknown", error)`` or
    ``("no_process",)`` (an attached cartridge)."""
    waited = int(EXIT_WAIT_LIMIT)
    if process_end[0] == "killed":
        if stream.kind == "closed":
            return (
                f"Cartridge {cartridge} closed its output and was still running "
                f"{waited}s later, so it was killed."
            )
        if stream.kind == "broken":
            return (
                f"Cartridge {cartridge} stopped answering: reading its output failed: "
                f"{stream.error}, and it was still running {waited}s later, so it was killed."
            )
        return f"Cartridge {cartridge} wrote output that is not a frame ({stream.error}), so it was killed."
    if process_end[0] == "exited":
        ended = f"Cartridge {cartridge} exited unexpectedly ({describe_exit(process_end[1])})"
    elif process_end[0] == "no_process":
        ended = f"Cartridge {cartridge} disconnected unexpectedly"
    else:
        ended = (
            f"Cartridge {cartridge} stopped unexpectedly, and was killed because whether it "
            f"had exited could not be read ({process_end[1]})"
        )
    if stream.kind == "closed":
        return f"{ended}."
    if stream.kind == "broken":
        return f"{ended}: reading its output failed: {stream.error}."
    return f"{ended}: its output is not a frame: {stream.error}."


# =========================================================================
# Internal types
# =========================================================================

@dataclass
class _CartridgeEvent:
    """Internal event from a cartridge reader thread."""
    cartridge_idx: int
    generation: int
    frame: Optional[Frame]  # None = death
    is_death: bool
    # How the cartridge's output ended, on a death.
    stream_end: Optional[_StreamEnd] = None


@dataclass
class _RoutingEntry:
    """Tracks a routed request with its original MessageId."""
    cartridge_idx: int
    msg_id: object  # MessageId


@dataclass
class RegisteredDirSpec:
    """A directory-registered cartridge in a roster sync. Mirrors the
    parameters of ``CartridgeHost.register_cartridge_dir`` so a caller can
    describe the full desired registered-dir set without reaching into
    runtime internals."""
    entry_point: str
    #: The interpreter its install recorded for a script entry
    #: (``DiscoveredCartridgeDirectory.interpreter``); ``None`` for none.
    interpreter: Optional[str]
    version_dir: str
    id: str
    channel: CartridgeChannel
    registry_url: Optional[str]
    version: str
    cap_groups: List[Any]
    #: For a bundled cartridge, the directory hash its build's signed bundle
    #: manifest records (``DiscoveredCartridgeDirectory.bundle_sha256``);
    #: ``None`` for an installed or dev one.
    bundle_sha256: Optional[str]


# How long a retired cartridge may keep running to finish the requests it is
# already serving.
#
# Retirement means "stop giving this install NEW work", not "destroy the work
# it is doing". The cartridge is dropped from the cap table immediately (so
# nothing new routes to it) and killed only once its in-flight requests have
# terminated. This bound is a backstop for a cartridge that never finishes;
# heartbeat monitoring still applies during the drain. Mirrors the reference
# ``RETIRE_DRAIN_TIMEOUT``.
RETIRE_DRAIN_TIMEOUT_SECONDS = 600.0


class CartridgeProcessHandle:
    """Thread-safe handle for sending commands to a running
    ``CartridgeHost``. Obtained via ``process_handle()`` before calling
    ``run()``. Commands are delivered through a queue the run loop drains
    on each iteration."""

    def __init__(self, command_queue: "queue.Queue"):
        self._command_queue = command_queue

    def sync_roster(self, cartridges: List[RegisteredDirSpec]) -> None:
        """Replace the live registered-dir roster (see SyncRoster). The
        run loop adds newly-desired specs, retires dir-registered
        cartridges no longer present, and re-publishes RelayNotify."""
        self._command_queue.put(("sync_roster", list(cartridges)))

    def kill_cartridge(self, pid: int) -> None:
        """Request that the host kill a specific cartridge process by PID."""
        self._command_queue.put(("kill_cartridge", pid))


#: How long a cartridge stopped at a failed start gets for its stderr drain
#: to read the last lines it wrote.
STDERR_DRAIN_GRACE = 0.5


def _stopped_stderr(cartridge: "_ManagedCartridge", proc: Optional[subprocess.Popen]) -> str:
    """Stop a cartridge's process, and take the end of what it wrote on
    stderr: the process's end ends the stream, and the drain is given
    :data:`STDERR_DRAIN_GRACE` to read to its last line. A descendant still
    holding the pipe keeps it open; what was read by then is what is taken."""
    if proc is not None:
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=STDERR_DRAIN_GRACE)
        except Exception:
            pass
    if cartridge.stderr_thread is not None:
        cartridge.stderr_thread.join(timeout=STDERR_DRAIN_GRACE)
    return cartridge.take_stderr_tail().rstrip()


def _stopped_with_stderr(cartridge: "_ManagedCartridge", proc: subprocess.Popen, message: str) -> str:
    """Stop a cartridge whose start failed, and return ``message`` followed
    by the end of what it wrote on stderr, when it wrote anything."""
    tail = _stopped_stderr(cartridge, proc)
    return f"{message}. stderr:\n{tail}" if tail else message


def _start_stderr_drain(cartridge: "_ManagedCartridge", stream: Any) -> threading.Thread:
    """Drain a cartridge's stderr line by line for its whole life, ending at
    EOF (the process closed stderr, normally at death). A cartridge logs
    through LOG frames and writes nothing here itself, so what comes is a
    native library's print or a crash message: each line is logged at debug
    on :data:`cartridge_log.HOST_LOGGER`, and the end of it is kept in the
    cartridge's bounded tail for a death report. Mirrors the reference host's
    stderr drain."""
    name = os.path.basename(cartridge.path)
    logger = logging.getLogger(cartridge_log.HOST_LOGGER)

    def run() -> None:
        try:
            for raw in iter(stream.readline, b""):
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                if not line:
                    continue
                logger.debug("[cartridge stderr] %s: %s", name, line)
                cartridge.append_stderr(line)
        except (OSError, ValueError):
            # The pipe was closed under us (death teardown); nothing left to drain.
            return

    thread = threading.Thread(target=run, name=f"cartridge-stderr[{name}]", daemon=True)
    thread.start()
    return thread


@dataclass
class _StartEnded:
    """How the start of a cartridge ended: ready, with its process and what it
    greeted with, or ``failure`` with what is recorded against it."""

    cartridge_idx: int
    failure: Optional[str] = None
    kind: Optional[CartridgeAttachmentErrorKind] = None
    process: Optional[subprocess.Popen] = None
    result: Optional[Any] = None
    cap_groups: List[Any] = field(default_factory=list)
    reader: Optional[FrameReader] = None
    writer: Optional[FrameWriter] = None


class _ManagedCartridge:
    """A cartridge managed by the CartridgeHost."""

    def __init__(self, path: str = "", cap_groups: Optional[List[Any]] = None):
        self.path = path
        #: The interpreter a dev install recorded for its script entry; the
        #: entry is started under it. ``None`` for an entry that runs itself
        #: or runs under the interpreter PATH holds.
        self.interpreter: Optional[str] = None
        # Version directory for directory-based cartridges. When set,
        # identity hashing uses the full directory tree and the cartridge
        # is part of a registered-dir roster sync. None for attached /
        # probe-based registrations.
        self.cartridge_dir: Optional[str] = None
        # For a bundled cartridge, the directory hash its build's signed
        # bundle manifest records. The directory is held to it each time the
        # cartridge is started, and a cartridge that was changed is refused
        # there. None for every other cartridge.
        self.bundle_sha256: Optional[str] = None
        self.process: Optional[subprocess.Popen] = None
        self.writer: Optional[FrameWriter] = None
        self.writer_queue: Optional[queue.Queue] = None
        self.manifest: bytes = b""
        self.limits: Limits = Limits.default()
        # Cartridge's cap_groups: the single source of truth for what
        # caps this cartridge claims — populated at registration
        # time (probe HELLO at discovery) and refreshed on each
        # spawn/HELLO. The flat cap-URN list is derived from these on
        # demand via ``cap_urns()``; we don't carry a parallel
        # ``known_caps`` field that could drift. Mirrors the Rust
        # ``ManagedCartridge.cap_groups`` design.
        self.cap_groups: List[Any] = list(cap_groups) if cap_groups else []
        # Resolved installed-cartridge identity (registry_url, id,
        # channel, version, sha256). None for attached/probe-based
        # registrations that carry no on-disk anchor. Gates whether the
        # cartridge is advertised in the RelayNotify aggregate.
        self.installed_identity: Optional["InstalledCartridgeRecord"] = None
        self.running: bool = False
        # Set while the cartridge is being started, beside the host's loop: the
        # frames addressed to it since, in the order they came. It is given
        # them once it is ready.
        self.starting: Optional[List[Frame]] = None
        # Monotonic process identity. Reader events carry this generation so
        # a delayed event from a retired process cannot affect its replacement.
        self.generation: int = 0
        self.hello_failed: bool = False
        # Retired by a roster sync (the install was removed/replaced on
        # disk). A removed cartridge disappears from the inventory entirely
        # — unlike ``hello_failed``, which stays visible carrying an
        # attachment error. Mirrors the reference ``ManagedCartridge.removed``
        # (Swift ``isRemoved``).
        self.removed: bool = False
        # The cartridge's stderr, drained CONTINUOUSLY by a thread for the
        # process's whole life (the reference host forwards it line by
        # line). A pipe nobody reads fills its 64 KiB buffer and then blocks
        # the cartridge's next write — inside whatever it was doing; DEVNULL
        # hid every complaint a living cartridge made and every crash
        # message a dying one left. The bounded tail is what the death
        # report quotes.
        self._stderr_lock = threading.Lock()
        self._stderr_tail: str = ""
        self.stderr_thread: Optional[threading.Thread] = None
        # Set when a roster sync retired this cartridge while it still had
        # work in flight. It is already out of the cap table and the
        # inventory, so nothing new routes to it; the process stays alive
        # until its in-flight requests terminate or ``RETIRE_DRAIN_TIMEOUT``
        # expires. Mirrors the reference ``retiring_since``.
        self.retiring_since: Optional[float] = None
        # Set before killing a retired cartridge so the death handler
        # attributes its pending work to the retirement rather than reporting
        # an unexpected crash. Mirrors the reference
        # ``ShutdownReason::RosterRetired``.
        self.retired: bool = False
        # Cumulative protocol drop count self-reported by the cartridge as
        # ``drops_total`` in heartbeat response meta. ``None`` until the
        # first heartbeat round-trip carries the counter. Survives across
        # readings (each heartbeat carries the cartridge's running total).
        self.protocol_drops_total: Optional[int] = None
        # The cartridge's last-known concurrency-pool state map (see
        # ``bifaci.pools``): captured at HELLO and refreshed by every
        # heartbeat reply. This IS the capacity surface; there is no scalar.
        self.pool_states: Dict[str, Any] = {}
        # Operator ``configured`` values queued for delivery on the next
        # heartbeat probe (the heartbeat is the config channel). Cleared
        # when a probe carries them.
        self.pending_desired: Dict[str, int] = {}
        # Pending host-initiated heartbeat probes sent to this cartridge
        # (MessageId -> monotonic sent time). A heartbeat frame whose id
        # matches an entry here is a RESPONSE to our own probe (ingest
        # self-reported meta); anything else is a cartridge-initiated
        # heartbeat request (echo immediately). Mirrors the reference
        # ``ManagedCartridge.pending_heartbeats``.
        self.pending_heartbeats: dict = {}
        # Most recent death/failure message (handshake failure, spawn
        # failure, process death), surfaced verbatim on the inventory
        # attachment error when the cartridge has permanently failed HELLO.
        self.last_death_message: Optional[str] = None


    STDERR_TAIL_LIMIT = 2000

    def append_stderr(self, line: str) -> None:
        with self._stderr_lock:
            self._stderr_tail += line + "\n"
            if len(self._stderr_tail) > self.STDERR_TAIL_LIMIT:
                self._stderr_tail = self._stderr_tail[-self.STDERR_TAIL_LIMIT:]

    def take_stderr_tail(self) -> str:
        with self._stderr_lock:
            tail = self._stderr_tail
            self._stderr_tail = ""
            return tail
    def installed_cartridge_record(self) -> Optional["InstalledCartridgeRecord"]:
        """The cartridge's resolvable install identity, or None for an
        attached/probe-based registration with no on-disk anchor."""
        return self.installed_identity

    def record_attachment_error(self, kind: CartridgeAttachmentErrorKind, message: str) -> None:
        """Mark the cartridge permanently failed and record why on its
        install identity, so the failure is named rather than hidden.

        A cartridge without an install identity has no channel to report the
        failure under, and synthesizing one would collapse the
        release/nightly distinction at the wire boundary — so that is a bug,
        raised as one. Mirrors the reference
        ``ManagedCartridge::record_attachment_error``.
        """
        if self.installed_identity is None:
            raise RuntimeError(
                "BUG: record_attachment_error fired on a cartridge without an "
                f"InstalledCartridgeRecord (path '{self.path}'). Channels are part of "
                "identity; we never synthesize one without channel info."
            )
        self.hello_failed = True
        self.installed_identity.attachment_error = CartridgeAttachmentError(
            kind=kind,
            message=message,
            detected_at_unix_seconds=int(time.time()),
        )

    def is_duplicate(self) -> bool:
        """Whether the host left this cartridge unattached as a twin of
        another artifact of its identity."""
        identity = self.installed_identity
        return (
            identity is not None
            and identity.attachment_error is not None
            and identity.attachment_error.kind == CartridgeAttachmentErrorKind.DUPLICATE
        )

    def named_refusal(self, target: "CartridgeAddress") -> Optional[Tuple[str, str]]:
        """What a call addressed to this cartridge is told when the cartridge
        cannot serve it (``namedRefusal``), or ``None`` when it can. One whose
        handshake failed, or that cannot be started at all, is
        ``CARTRIDGE_UNAVAILABLE``; one the host refused — a twin of another
        artifact of its identity, a failed identity check, a misplaced or
        changed install — is ``CARTRIDGE_REFUSED`` with the refusal's words.
        Mirrors the reference ``ManagedCartridge::named_refusal``."""
        if not self.hello_failed:
            return None
        error = self.installed_identity.attachment_error if self.installed_identity else None
        if error is not None and error.kind not in (
            CartridgeAttachmentErrorKind.HANDSHAKE_FAILED,
            CartridgeAttachmentErrorKind.MANIFEST_INVALID,
            CartridgeAttachmentErrorKind.INCOMPATIBLE,
            CartridgeAttachmentErrorKind.ENTRY_POINT_MISSING,
        ):
            return ("CARTRIDGE_REFUSED", error.message)
        return (
            "CARTRIDGE_UNAVAILABLE",
            f"Cartridge '{target}' failed handshake and cannot be spawned",
        )

    def location(self, idx: int) -> str:
        """Where this cartridge is, as a refusal names it: its version
        directory, else its binary, else its attached connection."""
        if self.cartridge_dir is not None:
            return str(self.cartridge_dir)
        if self.path:
            return str(self.path)
        return f"attached connection {idx}"

    def cap_urns(self) -> List[str]:
        """Flat de-duped view of this cartridge's caps, derived from cap_groups."""
        seen = set()
        out: List[str] = []
        for group in self.cap_groups:
            for cap in group.get("caps", []):
                urn = cap.get("urn", "") if isinstance(cap, dict) else getattr(cap, "urn", "")
                if urn and urn not in seen:
                    seen.add(urn)
                    out.append(urn)
        return out


# =========================================================================
# CartridgeHost — multi-cartridge relay-based host
# =========================================================================

class CartridgeHost:
    """Manages N cartridge binaries with cap-based routing.

    Cartridges are either registered (for on-demand spawning) or attached
    (pre-connected). REQ frames from the relay are routed to the correct
    cartridge by cap URN. Continuation frames (STREAM_START, CHUNK,
    STREAM_END, END) are routed by request ID.

    Matches the Rust CartridgeHostRuntime and Go CartridgeHost architectures.
    """

    def __init__(self):
        self._cartridges: List[_ManagedCartridge] = []
        # What this host allows its cartridges to do (12.2 §Policy): given by
        # the relay's POLICY frames, or by set_policy for a host its builder
        # tells directly. Sent to each cartridge before anything is routed to
        # it; None until the first one, and no routed request is served then.
        self._policy = None
        self._request_routing: dict = {}  # req_id_str → _RoutingEntry
        self._peer_requests: dict = {}  # req_id_str → True (cartridge-initiated)
        self._capabilities: Optional[bytes] = None
        self._event_queue: queue.Queue = queue.Queue(maxsize=256)
        self._lock = threading.Lock()
        # External commands (SyncRoster / KillCartridge) delivered via
        # ``process_handle()``; drained each run-loop iteration.
        self._command_queue: queue.Queue = queue.Queue()
        # Relay writer captured during ``run()`` so command handlers can
        # re-publish RelayNotify to the engine. None outside ``run()``.
        self._relay_writer: Optional[FrameWriter] = None
        # Inventory records this host does NOT manage as processes —
        # discovery outcomes like incompatible installs (verdict-rejected,
        # wrong manifest version, quarantined). Merged into EVERY
        # capabilities advertisement so a host-originated RelayNotify can
        # never erase them from the engine's inventory. Mirrors the
        # reference ``static_inventory_records``.
        self._static_inventory_records: List["InstalledCartridgeRecord"] = []

    def process_handle(self) -> CartridgeProcessHandle:
        """Return a thread-safe handle for sending commands (SyncRoster /
        KillCartridge) to this host. Must be obtained before ``run()``;
        the handle stays valid for the lifetime of ``run()``."""
        return CartridgeProcessHandle(self._command_queue)

    def set_static_inventory_records(self, records: List["InstalledCartridgeRecord"]) -> None:
        """Provide inventory records for cartridges this host does NOT
        manage as processes — discovery outcomes such as incompatible
        installs, carrying their ``attachment_error``. They are merged into
        every capabilities advertisement (initial and republished), so the
        engine's inventory — and therefore the UI — always shows every
        on-disk cartridge with its status. Mirrors the reference
        ``set_static_inventory_records``."""
        with self._lock:
            self._static_inventory_records = list(records)

    def _refuse_duplicates_locked(self) -> None:
        """Leave unattached every cartridge another artifact of whose full
        identity (registry, channel, id, version and directory SHA-256) is on
        this host. A call is addressed to a cartridge by its identity, so two
        of one identity cannot be addressed apart: each carries the
        attachment error ``Duplicate``, naming the identity and where each
        is, and none of their caps is advertised. One that is running drains
        its calls and is shut down, as a retired cartridge is. A cartridge
        whose twin has gone is attached again. Run after every change to the
        cartridges; caller must hold ``self._lock``. Mirrors the reference
        ``refuse_duplicates``."""
        addresses = [
            CartridgeAddress.of(c.installed_identity)
            if not c.removed and c.installed_identity is not None
            else None
            for c in self._cartridges
        ]
        for idx, cartridge in enumerate(self._cartridges):
            address = addresses[idx]
            if address is None:
                continue
            twins = [i for i, other in enumerate(addresses) if other == address]
            if len(twins) == 1:
                if cartridge.is_duplicate():
                    cartridge.installed_identity.attachment_error = None
                    cartridge.hello_failed = False
                    cartridge.retiring_since = None
                continue
            places = ", ".join(self._cartridges[i].location(i) for i in twins)
            message = (
                f"cartridge {address} is on this host {len(twins)} times ({places}): "
                "a call is addressed to a cartridge by its identity, so none of them is "
                "attached; remove all but one"
            )
            error = cartridge.installed_identity.attachment_error
            if not (cartridge.is_duplicate() and error.message == message):
                cartridge.record_attachment_error(CartridgeAttachmentErrorKind.DUPLICATE, message)
            cartridge.hello_failed = True
            if cartridge.running and cartridge.retiring_since is None:
                cartridge.retiring_since = time.monotonic()

    def register_cartridge(
        self,
        path: str,
        name: str,
        version: str,
        channel: CartridgeChannel,
        registry_url: Optional[str],
        cap_groups: List[Any],
    ) -> None:
        """Register a cartridge binary for on-demand spawning.

        ``cap_groups`` is the single source of truth for what caps this
        cartridge handles — populated at registration time (probe HELLO at
        discovery) and refreshed on each spawn/HELLO. The install identity
        is stamped from the binary: ``(name, version, channel, registry_url)``
        come from the cartridge's own manifest (the binary path has no bearing
        on them), and the sha256 is taken over the binary bytes. This mirrors
        the reference ``CartridgeHostRuntime::register_cartridge`` /
        ``new_registered_binary`` — advertisement is identity-gated, so a
        cartridge with no resolvable identity is dropped from every
        RelayNotify, never silently advertised under a synthetic id.

        Args:
            path: Path to the cartridge binary
            name: Cartridge id from its manifest
            version: Cartridge version from its manifest
            channel: Distribution channel from its manifest
            registry_url: Registry URL from its manifest (None ⇔ dev)
            cap_groups: Cap groups this cartridge handles.
        """
        with self._lock:
            cartridge_idx = len(self._cartridges)
            cartridge = _ManagedCartridge(path=path, cap_groups=cap_groups)
            cartridge.installed_identity = _installed_cartridge_record_from_binary(
                path, name, version, channel, registry_url
            )
            self._cartridges.append(cartridge)
            self._refuse_duplicates_locked()

    def register_cartridge_dir(
        self,
        entry_point: str,
        interpreter: Optional[str],
        version_dir: str,
        cartridge_id: str,
        channel: CartridgeChannel,
        registry_url: Optional[str],
        version: str,
        cap_groups: List[Any],
        bundle_sha256: Optional[str],
    ) -> None:
        """Register a directory-based cartridge for on-demand spawning.

        The ``version_dir`` must contain a valid ``cartridge.json`` with
        an entry point. Identity is computed from the directory tree hash,
        or, for a bundled cartridge, is ``bundle_sha256``: the hash its
        build's signed bundle manifest records, which the directory is held
        to each time the cartridge is started. A script entry is started
        under ``interpreter`` when its install recorded one. ``channel`` and
        ``registry_url`` come from ``cartridge.json`` (the host has already
        validated the charter rule); they propagate
        through ``InstalledCartridgeRecord`` to the engine's RelayNotify
        so consumers preserve the (registry, channel) provenance
        end-to-end. A directory that is unhashable at registration time is
        recorded as ``hello_failed`` so it drops out of the aggregate
        rather than being silently dropped. Mirrors the Rust
        ``register_cartridge_dir`` / ``new_registered_dir``.
        """
        with self._lock:
            cartridge_idx = len(self._cartridges)
            cartridge = _ManagedCartridge(path=entry_point, cap_groups=cap_groups)
            cartridge.interpreter = interpreter
            cartridge.cartridge_dir = version_dir
            cartridge.bundle_sha256 = bundle_sha256
            try:
                # A bundled cartridge's identity is the hash its build
                # recorded; its directory is held to it when the cartridge is
                # started, not here.
                if bundle_sha256 is not None:
                    sha256 = bundle_sha256
                else:
                    sha256 = hash_cartridge_directory(Path(version_dir))
                cartridge.installed_identity = InstalledCartridgeRecord(
                    registry_url=registry_url,
                    id=cartridge_id,
                    channel=channel.value,
                    version=version,
                    sha256=sha256,
                    cap_groups=list(cap_groups),
                    # Engine-spawned external cartridges are operational by
                    # construction: discovery validated the install context and
                    # probed the cartridge before this registration.
                    lifecycle=CartridgeLifecycle.OPERATIONAL,
                )
            except Exception as e:
                # Unhashable directory: record an identity carrying the
                # attachment error and mark the cartridge permanently failed so
                # it is excluded from the cap table and RelayNotify aggregate
                # (never hosted), but still surfaces the real reason. Mirrors
                # the reference new_registered_dir error path.
                import time
                cartridge.installed_identity = InstalledCartridgeRecord(
                    registry_url=registry_url,
                    id=cartridge_id,
                    channel=channel.value,
                    version=version,
                    sha256="",
                    cap_groups=list(cap_groups),
                    attachment_error=CartridgeAttachmentError(
                        kind=CartridgeAttachmentErrorKind.ENTRY_POINT_MISSING,
                        message=f"Cartridge directory not hashable at '{version_dir}': {e}",
                        detected_at_unix_seconds=int(time.time()),
                    ),
                    # attachment_error is set ⇒ lifecycle is irrelevant per the
                    # mutual-exclusivity contract; default to DISCOVERED (the
                    # safe sentinel) rather than asserting OPERATIONAL.
                    lifecycle=CartridgeLifecycle.DISCOVERED,
                )
                cartridge.hello_failed = True
            self._cartridges.append(cartridge)
            self._refuse_duplicates_locked()

    def attach_cartridge(self, cartridge_stdout, cartridge_stdin) -> int:
        """Attach a pre-connected cartridge (already running).

        Performs HELLO handshake immediately and returns the cartridge index.

        Args:
            cartridge_stdout: Cartridge's stdout stream (host reads from this)
            cartridge_stdin: Cartridge's stdin stream (host writes to this)

        Returns:
            Cartridge index

        Raises:
            AsyncHostError: If handshake fails
        """
        reader = FrameReader(cartridge_stdout)
        writer = FrameWriter(cartridge_stdin)

        try:
            result = handshake(reader, writer)
            verify_identity(reader, writer)
        except Exception as e:
            raise Handshake(f"handshake failed: {e}")

        cap_groups = _parse_cap_groups_from_manifest(result.manifest)

        with self._lock:
            cartridge_idx = len(self._cartridges)

            writer_q = queue.Queue(maxsize=64)
            cartridge = _ManagedCartridge()
            cartridge.writer = writer
            cartridge.writer_queue = writer_q
            cartridge.manifest = result.manifest
            cartridge.limits = result.limits
            cartridge.pool_states = result.pool_states
            cartridge.cap_groups = cap_groups
            cartridge.running = True
            cartridge.generation = 1
            # Derive the install identity from the HELLO manifest. Advertisement
            # is identity-gated, so without this the attached cartridge is
            # silently excluded from every RelayNotify and the engine can never
            # route to it (the dev/interop relay path).
            cartridge.installed_identity = _installed_cartridge_record_from_manifest(
                result.manifest
            )

            self._cartridges.append(cartridge)
            self._refuse_duplicates_locked()
            # Given its policy before anything is routed to it.
            self._give_policy_locked(cartridge_idx)

            self._rebuild_capabilities()

        # Start reader and writer threads
        threading.Thread(
            target=self._writer_loop, args=(writer, writer_q),
            daemon=True
        ).start()
        threading.Thread(
            target=self._reader_loop, args=(cartridge_idx, cartridge.generation, reader),
            daemon=True
        ).start()

        return cartridge_idx

    def capabilities(self) -> Optional[bytes]:
        """Return the aggregate capabilities of all running cartridges as JSON."""
        with self._lock:
            return self._capabilities

    def run(self, relay_read, relay_write, resource_fn: Optional[Callable] = None) -> None:
        """Run the main event loop, reading from relay and cartridges.

        Blocks until relay closes or a fatal error occurs.

        Args:
            relay_read: Relay stdout stream (host reads from this)
            relay_write: Relay stdin stream (host writes to this)
            resource_fn: Optional function returning resource state bytes
        """
        relay_reader = FrameReader(relay_read)
        relay_writer = FrameWriter(relay_write)
        # Bind the relay writer so command handlers (SyncRoster) and
        # cartridge HELLO/death can re-publish RelayNotify to the engine.
        self._relay_writer = relay_writer

        # Send the initial RelayNotify so the engine learns about
        # pre-registered cartridges (possibly an empty roster) without
        # waiting for the first cap change.
        with self._lock:
            self._rebuild_capabilities(emit=True)

        relay_queue = queue.Queue(maxsize=64)
        relay_done = threading.Event()
        relay_error = [None]

        def relay_reader_thread():
            try:
                while True:
                    frame = relay_reader.read()
                    if frame is None:
                        relay_done.set()
                        return
                    relay_queue.put(frame)
            except Exception as e:
                relay_error[0] = e
                relay_done.set()

        threading.Thread(target=relay_reader_thread, daemon=True).start()

        # Periodic runtime-stats refresh cadence. The reference republishes
        # RelayNotify on a ~2s stats interval so the engine sees current
        # request counts / memory / heartbeat ages even when no cap change
        # has fired. Only republished when at least one cartridge is running,
        # keeping idle hosts quiet.
        STATS_INTERVAL_SECONDS = 2.0
        last_stats_publish = time.monotonic()

        while True:
            # Periodic runtime-stats republish — mirrors the reference
            # ``stats_interval`` tick.
            now = time.monotonic()
            if now - last_stats_publish >= STATS_INTERVAL_SECONDS:
                last_stats_publish = now
                with self._lock:
                    # Retired-but-draining cartridges are reaped here: the
                    # tick is the host's regular opportunity to notice that
                    # the last in-flight request of a retired install has
                    # terminated.
                    self._reap_drained_cartridges_locked()
                    any_running = any(c.running for c in self._cartridges)
                    if any_running:
                        self._rebuild_capabilities(emit=True)

            # Drain external commands (SyncRoster / KillCartridge) first so
            # roster changes are reflected before processing relay traffic.
            try:
                while True:
                    cmd = self._command_queue.get_nowait()
                    self._handle_command(cmd, relay_writer)
            except queue.Empty:
                pass

            # Check relay done
            if relay_done.is_set() and relay_queue.empty():
                self._relay_writer = None
                self._kill_all_cartridges()
                if relay_error[0] is not None:
                    raise IoError(str(relay_error[0]))
                return

            # Try to get a relay frame or cartridge event (non-blocking check both)
            try:
                frame = relay_queue.get(timeout=0.01)
                self._handle_relay_frame(frame, relay_writer)
                continue
            except queue.Empty:
                pass

            try:
                event = self._event_queue.get_nowait()
                if isinstance(event, _StartEnded):
                    self._finish_start(event, relay_writer)
                    continue
                with self._lock:
                    is_current = (
                        0 <= event.cartridge_idx < len(self._cartridges)
                        and self._cartridges[event.cartridge_idx].generation == event.generation
                    )
                if not is_current:
                    continue
                if event.is_death:
                    self._handle_cartridge_death(
                        event.cartridge_idx, event.generation, event.stream_end, relay_writer
                    )
                elif event.frame is not None:
                    self._handle_cartridge_frame(event.cartridge_idx, event.frame, relay_writer)
            except queue.Empty:
                pass

    def set_policy(self, policy) -> None:
        """Give this host its policy (12.2 §Policy) and pass it to every
        cartridge it has connected. A host behind a relay is given it by the
        switch's POLICY frames instead; this is for the builder of a host that
        is told directly, before or instead of a relay."""
        with self._lock:
            self._set_policy_locked(policy)

    def _set_policy_locked(self, policy) -> None:
        self._policy = policy
        for idx in range(len(self._cartridges)):
            self._give_policy_locked(idx)

    def _give_policy_locked(self, cartridge_idx: int) -> None:
        """Send the current policy to one connected cartridge. Nothing to
        send before the host has one; a cartridge not connected has no writer
        and is given it when it connects."""
        if self._policy is None:
            return
        cartridge = self._cartridges[cartridge_idx]
        if cartridge.writer_queue is None:
            return
        cartridge.writer_queue.put(Frame.policy(self._policy))

    def _handle_relay_frame(self, frame: Frame, relay_writer: FrameWriter) -> None:
        """Route an incoming frame from the relay to the correct cartridge."""
        with self._lock:
            id_key = frame.id.to_string() if hasattr(frame.id, 'to_string') else str(frame.id)

            if frame.frame_type == FrameType.REQ:
                cap_urn = frame.cap or ""

                # Nothing is routed before the host has a policy to give the
                # cartridge first (12.2 §Policy). The switch sends one before
                # anything else, so this is a peer that skipped it.
                if self._policy is None:
                    err_frame = Frame.err(
                        frame.id, "PROTOCOL_VIOLATION", AttributionClass.INTERNAL,
                        f"request for '{cap_urn}' reached a host that has not been given a policy; "
                        "the switch sends Policy before it routes anything",
                    )
                    err_frame.routing_id = frame.routing_id
                    relay_writer.write(err_frame)
                    return

                # The switch names the cartridge every call is addressed
                # to, by its full identity, the identity probe included; the
                # host delivers the call there and chooses nothing of its
                # own. A REQ naming none, or naming one in words that are no
                # address, did not come from a switch: it is refused and
                # routed nowhere.
                try:
                    target, named = take_target_cartridge(frame)
                    why = None if named else f"names no cartridge ('{TARGET_CARTRIDGE_META}')"
                except ValueError as e:
                    target, why = None, str(e)
                if why is not None:
                    err_frame = Frame.err(
                        frame.id, "PROTOCOL_VIOLATION", AttributionClass.INTERNAL,
                        f"request for '{cap_urn}' {why}: the switch addresses every call to its cartridge",
                    )
                    err_frame.routing_id = frame.routing_id
                    relay_writer.write(err_frame)
                    return

                # What a call naming a cartridge that cannot serve it is told
                # (``namedRefusal``). Two artifacts of one identity are both
                # refused (``Duplicate``), so a name matches one cartridge at
                # most.
                cartridge_idx = next(
                    (
                        idx
                        for idx, c in enumerate(self._cartridges)
                        if not c.removed
                        and c.installed_identity is not None
                        and target.names(c.installed_identity)
                    ),
                    None,
                )
                if cartridge_idx is None:
                    refusal = ("CARTRIDGE_NOT_FOUND", f"Cartridge '{target}' not found on this host")
                else:
                    refusal = self._cartridges[cartridge_idx].named_refusal(target)
                if refusal is not None:
                    code, message = refusal
                    err_frame = Frame.err(frame.id, code, AttributionClass.ENVIRONMENT, message)
                    err_frame.routing_id = frame.routing_id
                    relay_writer.write(err_frame)
                    return
                cartridge = self._cartridges[cartridge_idx]

                # Start it if it is not running. It is started beside this
                # loop, and given this request and what follows once it is
                # ready; a start that fails answers them (``_finish_start``).
                if not cartridge.running and cartridge.starting is None:
                    self._begin_start_locked(cartridge_idx)

                self._request_routing[id_key] = _RoutingEntry(cartridge_idx=cartridge_idx, msg_id=frame.id)
                self._send_to_cartridge(cartridge_idx, frame)

            elif frame.frame_type in (
                FrameType.STREAM_START,
                FrameType.CHUNK,
                FrameType.STREAM_END,
                FrameType.CREDIT,
            ):
                # CREDIT rides the same continuation route as data frames
                # (reference PATH C adds ``FrameType::Credit`` to this arm): an
                # engine→cartridge grant targets the handler that is sending the
                # credited output stream, routed by its request id. Dropping it
                # here silently would starve the cartridge's credit gate and
                # deadlock any response larger than the initial window.
                entry = self._request_routing.get(id_key)
                if entry is not None:
                    self._send_to_cartridge(entry.cartridge_idx, frame)

            elif frame.frame_type.is_terminal():
                entry = self._request_routing.get(id_key)
                if entry is not None:
                    self._send_to_cartridge(entry.cartridge_idx, frame)
                    is_terminal = True
                    # Only remove routing on terminal frames if this is a PEER response
                    # (engine responding to a cartridge's peer invoke). For engine-initiated
                    # requests, the relay END is just the end of the request body — the
                    # cartridge still needs to respond, so routing must survive.
                    if is_terminal and id_key in self._peer_requests:
                        self._request_routing.pop(id_key, None)
                        self._peer_requests.pop(id_key, None)

            elif frame.frame_type == FrameType.HEARTBEAT:
                # Engine-level heartbeat — not forwarded to cartridges
                return

            elif frame.frame_type == FrameType.HELLO:
                raise Protocol("unexpected HELLO from relay")

            elif frame.frame_type in (FrameType.RELAY_NOTIFY, FrameType.RELAY_STATE):
                raise Protocol(f"relay frame {frame.frame_type} reached cartridge host")

            elif frame.frame_type == FrameType.POLICY:
                # The switch's policy: keep it and pass it to every connected
                # cartridge; one connected later is given it then.
                try:
                    policy = frame.host_policy()
                except ValueError as e:
                    raise Protocol(str(e)) from None
                self._set_policy_locked(policy)

    def _handle_cartridge_frame(self, cartridge_idx: int, frame: Frame, relay_writer: FrameWriter) -> None:
        """Process a frame from a cartridge."""
        with self._lock:
            id_key = frame.id.to_string() if hasattr(frame.id, 'to_string') else str(frame.id)

            if frame.frame_type == FrameType.HEARTBEAT:
                cartridge = self._cartridges[cartridge_idx]
                sent_at = cartridge.pending_heartbeats.pop(frame.id, None)
                if sent_at is not None:
                    # A response to our own probe: ingest the cartridge's
                    # self-reported meta. The cumulative protocol drop
                    # counter (L8) is the cartridge's running total — stored
                    # as-is, never merged or maxed. Mirrors the reference
                    # heartbeat-response handling.
                    if frame.meta:
                        drops_total = frame.meta.get("drops_total")
                        if isinstance(drops_total, int):
                            cartridge.protocol_drops_total = drops_total
                        # The pool-state map is MANDATORY on every
                        # heartbeat reply (see ``bifaci.pools``): a missing
                        # or malformed map is a protocol violation, never a
                        # default.
                        from capdag.bifaci.pools import decode_pool_states
                        pool_bytes = frame.pool_state_bytes()
                        if pool_bytes is None:
                            raise Protocol(
                                "Cartridge heartbeat reply missing required concurrency-pool state map"
                            )
                        try:
                            cartridge.pool_states = decode_pool_states(pool_bytes)
                        except ValueError as pool_err:
                            raise Protocol(
                                f"Cartridge heartbeat reply pool map: {pool_err}"
                            ) from pool_err
                else:
                    # Cartridge-initiated heartbeat request — respond locally,
                    # don't forward.
                    response = Frame.heartbeat(frame.id)
                    self._send_to_cartridge(cartridge_idx, response)

            elif frame.frame_type == FrameType.HELLO:
                # HELLO post-handshake — protocol violation, ignore
                return

            elif frame.frame_type in (FrameType.RELAY_NOTIFY, FrameType.RELAY_STATE, FrameType.POLICY):
                raise Protocol(
                    f"cartridge {cartridge_idx} sent {frame.frame_type.name} — cartridges must "
                    "never send relay frames or a policy"
                )

            elif frame.frame_type == FrameType.REQ:
                # Cartridge is invoking a peer cap (sending request to engine)
                self._request_routing[id_key] = _RoutingEntry(cartridge_idx=cartridge_idx, msg_id=frame.id)
                self._peer_requests[id_key] = True
                relay_writer.write(frame)

            elif frame.frame_type == FrameType.LOG:
                relay_writer.write(frame)

            elif frame.frame_type in (
                FrameType.STREAM_START,
                FrameType.CHUNK,
                FrameType.STREAM_END,
                FrameType.CREDIT,
            ):
                # A cartridge-originated CREDIT grant (crediting the engine's
                # request-body / peer-response streams) forwards outbound like
                # any other continuation frame — the reference forwards every
                # non-REQ cartridge frame to the relay. Silently dropping it
                # would stall flow control in the cartridge→engine direction.
                relay_writer.write(frame)

            elif frame.frame_type == FrameType.END:
                relay_writer.write(frame)
                if id_key not in self._peer_requests:
                    self._request_routing.pop(id_key, None)

            elif frame.frame_type == FrameType.ERR:
                relay_writer.write(frame)
                self._request_routing.pop(id_key, None)
                self._peer_requests.pop(id_key, None)

    def _handle_cartridge_death(
        self,
        cartridge_idx: int,
        generation: int,
        stream_end: _StreamEnd,
        relay_writer: FrameWriter,
    ) -> None:
        """Process a cartridge death event: its reader saw its output end as
        ``stream_end``."""
        with self._lock:
            if (
                cartridge_idx < 0
                or cartridge_idx >= len(self._cartridges)
                or self._cartridges[cartridge_idx].generation != generation
            ):
                return
            cartridge = self._cartridges[cartridge_idx]
            cartridge.generation += 1
            cartridge.running = False
            cartridge.pending_heartbeats.clear()

            if cartridge.writer_queue is not None:
                # Signal writer to stop
                cartridge.writer_queue.put(None)
                cartridge.writer_queue = None

            # How the process ended. A retired one is ended by the host; one
            # whose output ended on its own is given time to exit, since a
            # crash closes its output before it is collected; one that wrote
            # something that is not a frame is ended now.
            process = cartridge.process
            cartridge.process = None
            process_end: tuple
            if process is None:
                process_end = ("no_process",)
            else:
                wait = (
                    EXIT_WAIT_LIMIT
                    if not cartridge.retired and stream_end.kind in ("closed", "broken")
                    else 0.0
                )
                try:
                    returncode = process.wait(timeout=wait)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                    process_end = ("killed",)
                except OSError as error:
                    process.kill()
                    process.wait()
                    process_end = ("unknown", str(error))
                else:
                    process_end = ("exited", returncode)
            # The process has ended, so its stderr ends: what it wrote to the
            # last line is what the report quotes.
            stderr_tail = _stopped_stderr(cartridge, None)
            cartridge.stderr_thread = None

            # Send ERR for all pending requests routed to this cartridge
            failed_keys = []
            failed_entries = []
            for req_id, entry in self._request_routing.items():
                if entry.cartridge_idx == cartridge_idx:
                    failed_keys.append(req_id)
                    failed_entries.append(entry)

            # A retirement is not a crash: the deployment said this install is
            # no longer wanted. Reporting it as CARTRIDGE_DIED would tell the
            # operator a healthy process crashed. Both are Environment — the
            # cause is outside the engine either way.
            code = "CARTRIDGE_RETIRED" if cartridge.retired else "CARTRIDGE_DIED"
            if cartridge.retired:
                reason = (
                    f"cartridge {cartridge_idx} retired: it is no longer in the "
                    "host's desired roster"
                )
            else:
                reason = _death_report(cartridge.path, stream_end, process_end)
                if stderr_tail:
                    reason = f"{reason} stderr:\n{stderr_tail}"
            for i, key in enumerate(failed_keys):
                # A dead cartridge process is a runtime-environment
                # failure — Environment (docs/failure-taxonomy.md).
                err_frame = Frame.err(
                    failed_entries[i].msg_id,
                    code,
                    AttributionClass.ENVIRONMENT,
                    reason,
                )
                try:
                    relay_writer.write(err_frame)
                except Exception:
                    pass  # Relay might already be gone
                del self._request_routing[key]
                self._peer_requests.pop(key, None)

            self._rebuild_capabilities()

    def _send_to_cartridge(self, cartridge_idx: int, frame: Frame) -> None:
        """Send a frame to a cartridge via its writer queue, or keep it for a
        cartridge that is being started."""
        cartridge = self._cartridges[cartridge_idx]
        if cartridge.starting is not None:
            cartridge.starting.append(frame)
            return
        if cartridge.writer_queue is not None:
            try:
                cartridge.writer_queue.put_nowait(frame)
            except queue.Full:
                pass  # Cartridge probably dead, frame dropped

    def _writer_loop(self, writer: FrameWriter, q: queue.Queue) -> None:
        """Writer thread — reads frames from queue and writes to cartridge."""
        while True:
            frame = q.get()
            if frame is None:  # Shutdown sentinel
                return
            try:
                writer.write(frame)
            except Exception:
                return

    def _reader_loop(
        self, cartridge_idx: int, generation: int, reader: FrameReader
    ) -> None:
        """Reader thread — reads frames from cartridge and sends events."""
        while True:
            try:
                frame = reader.read()
                if frame is None:
                    self._event_queue.put(_CartridgeEvent(
                        cartridge_idx=cartridge_idx, generation=generation,
                        frame=None, is_death=True, stream_end=_StreamEnd.closed()
                    ))
                    return
                self._event_queue.put(_CartridgeEvent(
                    cartridge_idx=cartridge_idx, generation=generation,
                    frame=frame, is_death=False
                ))
            except Exception as error:
                self._event_queue.put(_CartridgeEvent(
                    cartridge_idx=cartridge_idx, generation=generation,
                    frame=None, is_death=True,
                    stream_end=_StreamEnd.from_read_error(error),
                ))
                return

    def _begin_start_locked(self, cartridge_idx: int) -> None:
        """Begin to start a registered cartridge (caller must hold lock). The
        start goes on beside the host's loop, on a thread of its own, and its
        end comes back as a :class:`_StartEnded` event. Mirrors the reference
        ``begin_start``."""
        cartridge = self._cartridges[cartridge_idx]
        cartridge.starting = []

        def run() -> None:
            try:
                ended = self._start_cartridge(cartridge_idx, cartridge)
            except Exception as e:  # a start always ends, with why
                ended = _StartEnded(cartridge_idx, failure=f"the cartridge could not be started: {e}")
            self._event_queue.put(ended)

        threading.Thread(target=run, daemon=True).start()

    def _start_cartridge(self, cartridge_idx: int, cartridge: "_ManagedCartridge") -> "_StartEnded":
        """Start a registered cartridge: hold a bundled one to its recorded
        hash, spawn its process, greet it, and check its identity. The host
        goes on meanwhile: its lock is not held. Mirrors the reference
        ``start_cartridge``."""

        def failed(why: str, kind: Optional[CartridgeAttachmentErrorKind]) -> "_StartEnded":
            return _StartEnded(cartridge_idx, failure=why, kind=kind)

        if not cartridge.path:
            return failed("cartridge has no path", None)

        # A bundled cartridge is held to the hash its build recorded each time
        # it is started: discovery took its caps from the signed manifest and
        # read none of its bytes, so this is where a changed bundle is caught,
        # just before the bytes run. A refusal is permanent for this host.
        if cartridge.bundle_sha256 is not None and cartridge.cartridge_dir is not None:
            record = cartridge.installed_cartridge_record()
            if record is None:
                raise RuntimeError(
                    "BUG: a directory-registered cartridge always carries its identity "
                    f"(path '{cartridge.path}')"
                )
            try:
                verify_content(
                    record.id, record.version, cartridge.cartridge_dir, cartridge.bundle_sha256
                )
            except BundleError as refusal:
                return failed(str(refusal), CartridgeAttachmentErrorKind.MISPLACED)

        try:
            # Through the launcher: a dev cartridge's entry may be a
            # script, and a published one is a binary.
            # The level this host listens at is the level the cartridge
            # sends its log at, as LOG frames (cartridge_log).
            # In a process group of its own, and ended with this process
            # however it ends (`launch.spawn`).
            proc = launch.spawn(
                launch.command(cartridge.path, cartridge.interpreter),
                env=cartridge_log.child_env(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except Exception as e:
            return failed(f"failed to start cartridge: {e}", CartridgeAttachmentErrorKind.ENTRY_POINT_MISSING)

        # From here the host stops the process when it ends or gives the start
        # up. One it gave up meanwhile is stopped here.
        with self._lock:
            if cartridge.starting is None:
                proc.kill()
                return failed("its start was given up", None)
            cartridge.process = proc
        cartridge.take_stderr_tail()
        cartridge.stderr_thread = _start_stderr_drain(cartridge, proc.stderr)

        reader = FrameReader(proc.stdout)
        writer = FrameWriter(proc.stdin)

        # The start — HELLO, then the identity check — has one deadline from
        # the spawn. A process that ends before it greets ends its output,
        # which ends the handshake at once.
        started: dict = {}

        def start() -> None:
            try:
                started["result"] = handshake(reader, writer)
                verify_identity(reader, writer)
            except Exception as e:  # the start's failure, said below
                started["error"] = e

        starter = threading.Thread(target=start, daemon=True)
        starter.start()
        starter.join(timeout=CARTRIDGE_START_TIMEOUT)
        if starter.is_alive():
            said = _stopped_stderr(cartridge, proc)
            starter.join()  # the process is stopped, so its output ends
            message = (
                f"Cartridge '{cartridge.path}' was started but did not greet its host "
                f"within {int(CARTRIDGE_START_TIMEOUT)} s, so it was stopped"
                + (f". stderr:\n{said}" if said else "")
            )
            return failed(message, CartridgeAttachmentErrorKind.HANDSHAKE_FAILED)
        if "error" in started:
            try:
                ended = f"ended while starting ({describe_exit(proc.wait(timeout=EXIT_WAIT_LIMIT))})"
            except subprocess.TimeoutExpired:
                ended = "did not start"
            message = _stopped_with_stderr(
                cartridge, proc, f"Cartridge '{cartridge.path}' {ended}: HELLO failed: {started['error']}"
            )
            return failed(message, CartridgeAttachmentErrorKind.HANDSHAKE_FAILED)
        result = started["result"]

        try:
            cap_groups = _parse_cap_groups_from_manifest(result.manifest)
        except Exception as e:
            return failed(_stopped_with_stderr(cartridge, proc, f"failed to parse manifest: {e}"), None)

        return _StartEnded(
            cartridge_idx, process=proc, result=result, cap_groups=cap_groups, reader=reader, writer=writer
        )

    def _finish_start(self, ended: "_StartEnded", relay_writer: FrameWriter) -> None:
        """The start of a cartridge ended. One that is ready is given the
        frames kept for it, after the policy; one that is not has the failure
        recorded against it, and each request kept for it is told that
        failure. Mirrors the reference ``finish_start``."""
        with self._lock:
            cartridge = self._cartridges[ended.cartridge_idx]
            kept = cartridge.starting
            cartridge.starting = None
            # One whose start was given up (its install was retired) has been
            # stopped, and its requests answered.
            if kept is None:
                return
            if ended.failure is not None:
                if ended.kind is not None:
                    cartridge.record_attachment_error(ended.kind, ended.failure)
                cartridge.hello_failed = True
                cartridge.last_death_message = ended.failure
                cartridge.process = None
                # The RelayNotify goes first: it carries the failure against
                # the cartridge, to a switch that reads the refusal next.
                self._rebuild_capabilities(emit=True)
                refused = ended.kind is CartridgeAttachmentErrorKind.MISPLACED
                self._refuse_kept_locked(
                    kept, "CARTRIDGE_REFUSED" if refused else "CARTRIDGE_UNAVAILABLE", ended.failure, relay_writer
                )
                return

            cartridge.manifest = ended.result.manifest
            cartridge.limits = ended.result.limits
            cartridge.pool_states = ended.result.pool_states
            cartridge.cap_groups = ended.cap_groups
            cartridge.running = True
            cartridge.generation += 1
            cartridge.writer = ended.writer
            # Room for the policy and what was kept, beside what follows.
            writer_q: queue.Queue = queue.Queue(maxsize=64 + 1 + len(kept))
            cartridge.writer_queue = writer_q
            # Given before the requests it was started for: the writer queue is
            # ordered, so the policy precedes them.
            self._give_policy_locked(ended.cartridge_idx)
            for frame in kept:
                self._send_to_cartridge(ended.cartridge_idx, frame)
            self._rebuild_capabilities(emit=True)

            threading.Thread(target=self._writer_loop, args=(ended.writer, writer_q), daemon=True).start()
            threading.Thread(
                target=self._reader_loop,
                args=(ended.cartridge_idx, cartridge.generation, ended.reader),
                daemon=True,
            ).start()

    def _refuse_kept_locked(self, kept: List[Frame], code: str, why: str, relay_writer: FrameWriter) -> None:
        """Answer each request among the frames kept for a cartridge with why
        it will not be started, and forget it (caller must hold lock)."""
        for frame in kept:
            if frame.frame_type != FrameType.REQ:
                continue
            self._request_routing.pop(frame.id.to_string(), None)
            err_frame = Frame.err(frame.id, code, AttributionClass.ENVIRONMENT, why)
            err_frame.routing_id = frame.routing_id
            relay_writer.write(err_frame)

    def _build_installed_cartridge_identities(self) -> List[dict]:
        """Build the ``installed_cartridges`` list for a RelayNotify
        payload.

        Identity gates advertisement: a cartridge with no resolvable
        ``installed_identity`` is NOT part of the inventory the engine can
        route to and is dropped. (Attached cartridges get a manifest-derived
        identity at attach time, so a missing identity here means a
        genuinely anchorless cartridge; we expose that by dropping it rather
        than fabricating a synthetic ``cartridge-N`` record that would hide
        the gap.)

        Retirement (``removed``) is NOT a failure — a roster-retired
        cartridge disappears from the inventory entirely, there is nothing
        to report. A cartridge whose HELLO permanently failed
        (``hello_failed``, e.g. a pre-v4 binary hard-rejected by the version
        check) STAYS in the inventory carrying a ``handshake_failed``
        attachment error and no cap_groups — never silently absent; failure
        is named, not hidden. Static inventory records (discovery outcomes
        this host doesn't manage as processes) are merged in on every call
        so a host-originated RelayNotify can never erase them from the
        engine's inventory. Mirrors the reference
        ``build_installed_cartridge_identities``."""
        import dataclasses

        installed: List[dict] = []
        for cartridge in self._cartridges:
            if cartridge.removed:
                continue
            rec = cartridge.installed_cartridge_record()
            if rec is None:
                continue
            pid = None
            if cartridge.process is not None:
                pid = cartridge.process.pid
            stats = CartridgeRuntimeStats(
                pools=dict(cartridge.pool_states),
                running=cartridge.running,
                pid=pid,
                protocol_drops_total=cartridge.protocol_drops_total,
            )
            if cartridge.hello_failed:
                # The reason recorded against the cartridge is the one
                # advertised; only a cartridge with none recorded is reported
                # as a failed handshake.
                error = rec.attachment_error or CartridgeAttachmentError(
                    kind=CartridgeAttachmentErrorKind.HANDSHAKE_FAILED,
                    message=cartridge.last_death_message or (
                        "HELLO handshake failed (protocol version mismatch or "
                        "malformed manifest) — rebuild the cartridge against the "
                        "current protocol"
                    ),
                    detected_at_unix_seconds=int(time.time()),
                )
                out = dataclasses.replace(
                    rec,
                    cap_groups=[],
                    attachment_error=error,
                    runtime_stats=stats,
                )
                installed.append(_installed_cartridge_record_to_wire(out))
                continue
            out = dataclasses.replace(
                rec,
                cap_groups=cartridge.cap_groups,
                runtime_stats=stats,
            )
            installed.append(_installed_cartridge_record_to_wire(out))
        # Discovery outcomes the host doesn't manage (incompatible installs)
        # ride every advertisement so no republish can erase them.
        for rec in self._static_inventory_records:
            installed.append(_installed_cartridge_record_to_wire(rec))
        return installed

    def _rebuild_capabilities(self, emit: bool = False) -> None:
        """Rebuild the aggregate capabilities JSON.

        The wire payload lives entirely inside
        ``installed_cartridges[*].cap_groups``. ``cap_groups`` is the
        single source of truth. When ``emit`` is True and a relay writer
        is bound (i.e. running in relay mode), a RelayNotify frame with
        the updated inventory is pushed to the engine so it sees
        added/removed cartridges without reconnecting. Mirrors the Rust
        ``rebuild_capabilities``.
        """
        installed = self._build_installed_cartridge_identities()

        if not installed:
            self._capabilities = None
        else:
            self._capabilities = json.dumps({"installed_cartridges": installed}).encode("utf-8")

        if emit and self._relay_writer is not None:
            payload = json.dumps({"installed_cartridges": installed}).encode("utf-8")
            # Advertise the host's REAL aggregate limits — the element-wise
            # minimum over every running cartridge's negotiated handshake
            # limits. The switch overwrites the master's limits on each
            # RelayNotify, so sending defaults here would clobber genuine
            # negotiations (and misreport initial_credit end-to-end).
            # Mirrors the reference ``aggregate_limits``.
            limits = self._aggregate_limits()
            notify = Frame.relay_notify(
                payload,
                limits.max_frame,
                limits.max_chunk,
                limits.max_reorder_buffer,
                limits.initial_credit,
            )
            try:
                self._relay_writer.write(notify)
            except Exception:
                # Relay closed — ignore, mirrors Rust's best-effort send.
                pass

    def _aggregate_limits(self) -> Limits:
        """Element-wise minimum over the negotiated limits of every running
        cartridge; defaults when none are running. This is what the host is
        actually able to honor across its fleet. Caller MUST hold
        ``self._lock``. Mirrors the reference ``aggregate_limits``."""
        limits = Limits.default()
        for cartridge in self._cartridges:
            if not cartridge.running:
                continue
            limits.max_frame = min(limits.max_frame, cartridge.limits.max_frame)
            limits.max_chunk = min(limits.max_chunk, cartridge.limits.max_chunk)
            limits.max_reorder_buffer = min(
                limits.max_reorder_buffer, cartridge.limits.max_reorder_buffer
            )
            limits.initial_credit = min(limits.initial_credit, cartridge.limits.initial_credit)
        return limits

    def _kill_all_cartridges(self) -> None:
        """Stop all managed cartridges."""
        with self._lock:
            for cartridge in self._cartridges:
                # One being started is stopped with it.
                cartridge.starting = None
                if cartridge.writer_queue is not None:
                    cartridge.writer_queue.put(None)
                    cartridge.writer_queue = None
                if cartridge.process is not None:
                    try:
                        cartridge.process.kill()
                    except Exception:
                        pass
                cartridge.running = False

    def _handle_command(self, cmd, relay_writer: FrameWriter) -> None:
        """Dispatch an external command delivered via the process handle."""
        kind = cmd[0]
        if kind == "sync_roster":
            self._sync_registered_roster(cmd[1])
        elif kind == "kill_cartridge":
            self._kill_cartridge_by_pid(cmd[1])

    def _kill_cartridge_by_pid(self, pid: int) -> None:
        with self._lock:
            for cartridge in self._cartridges:
                if cartridge.process is not None and cartridge.process.pid == pid:
                    try:
                        cartridge.process.kill()
                    except Exception:
                        pass

    def _in_flight_count_locked(self, cartridge: "_ManagedCartridge") -> int:
        """Requests this cartridge is currently serving. Killing mid-request
        strands the caller, so retirement must wait for these to finish.
        Caller must hold ``self._lock``. Mirrors the reference
        ``in_flight_count``."""
        idx = self._cartridges.index(cartridge)
        return sum(
            1 for entry in self._request_routing.values() if entry.cartridge_idx == idx
        )

    def _retire_kill_locked(self, cartridge: "_ManagedCartridge") -> None:
        """Kill a retired cartridge. Caller must hold ``self._lock``.
        Mirrors the reference ``retire_kill``."""
        cartridge.retiring_since = None
        cartridge.retired = True
        if cartridge.writer_queue is not None:
            cartridge.writer_queue.put(None)
            cartridge.writer_queue = None
        if cartridge.process is not None:
            try:
                cartridge.process.kill()
            except Exception:
                pass
            cartridge.process = None
        cartridge.running = False

    def _reap_drained_cartridges_locked(self) -> None:
        """Kill retired cartridges that finished draining, and any whose
        drain outlived ``RETIRE_DRAIN_TIMEOUT_SECONDS``. Called on the host's
        periodic tick. Caller must hold ``self._lock``. Mirrors the reference
        ``reap_drained_cartridges``."""
        now = time.monotonic()
        for cartridge in self._cartridges:
            if cartridge.retiring_since is None:
                continue
            if not cartridge.running:
                cartridge.retiring_since = None
                continue
            drained = self._in_flight_count_locked(cartridge) == 0
            expired = now - cartridge.retiring_since >= RETIRE_DRAIN_TIMEOUT_SECONDS
            if drained or expired:
                self._retire_kill_locked(cartridge)

    def _sync_registered_roster(self, desired: List[RegisteredDirSpec]) -> None:
        """Replace the live registered-dir roster with a freshly-discovered
        set and re-publish RelayNotify, so the engine sees added/removed
        cartridges without reconnecting — the parity path the daemon uses
        after a rescan (e.g. a registry verdict flipped a held cartridge to
        Listed).

        Running cartridges no longer in the set are killed and dropped from
        the inventory; survivors keep their live process and stats. Only
        dir-registered cartridges participate — attached/internal cartridges
        are left untouched. Mirrors the Rust ``sync_registered_roster``.
        """
        # A registered install is keyed by its identity and its version
        # directory: two directories may hold one identity, and each is its
        # own install (a host attaches neither of two that are twins).
        def roster_key(cartridge: "_ManagedCartridge"):
            rec = cartridge.installed_cartridge_record()
            if rec is None or cartridge.cartridge_dir is None:
                return None
            return (rec.registry_url, rec.channel, rec.id, rec.version, str(cartridge.cartridge_dir))

        def spec_key(spec: RegisteredDirSpec):
            return (spec.registry_url, spec.channel.value, spec.id, spec.version, str(spec.version_dir))

        desired_keys = {spec_key(spec) for spec in desired}

        new_specs: List[RegisteredDirSpec] = []
        with self._lock:
            # Retire registered-dir cartridges no longer desired. Only
            # already-``removed`` cartridges are skipped here — a cartridge
            # that failed HELLO but was never retired is still reconsidered
            # (it may match a desired spec again after a rebuild). Mirrors
            # the reference ``sync_registered_roster``.
            for cartridge in self._cartridges:
                if cartridge.removed:
                    continue
                # Only dir-registered cartridges with a resolvable identity;
                # attached/internal cartridges are not part of a dir roster
                # sync.
                key = roster_key(cartridge)
                if key is None:
                    continue
                if key in desired_keys:
                    continue  # still desired — keep, preserving any live process
                # Retire = stop giving it NEW work. Dropping it from the
                # inventory entirely (not a failure — nothing to report) does
                # that immediately; ``hello_failed`` also keeps it out of the
                # cap table / dispatch / spawn paths. Mirrors the reference
                # ``removed`` + ``hello_failed`` pair.
                cartridge.removed = True
                cartridge.hello_failed = True
                # One being started is stopped, and the requests that wait for
                # it are told why.
                if cartridge.starting is not None:
                    kept, cartridge.starting = cartridge.starting, None
                    if cartridge.process is not None:
                        cartridge.process.kill()
                        cartridge.process = None
                    self._refuse_kept_locked(
                        kept,
                        "CARTRIDGE_UNAVAILABLE",
                        "the cartridge was removed while it was being started",
                        self._relay_writer,
                    )
                if not cartridge.running:
                    continue
                if self._in_flight_count_locked(cartridge) == 0:
                    self._retire_kill_locked(cartridge)
                    continue
                # DRAIN. Killing here would ERR every in-flight request of a
                # cartridge that is healthy and doing exactly what it was
                # asked to do. It finishes, then dies (see
                # ``_reap_drained_cartridges_locked``).
                cartridge.retiring_since = time.monotonic()

            # A roster that flaps — retire, then restore the same identity
            # moments later, exactly what a transient registry outage
            # produces — must find the DRAINING process again rather than
            # leave it to die and spawn a second one beside it. Un-retiring
            # keeps the live process, its warm model, and its queue.
            for cartridge in self._cartridges:
                if cartridge.retiring_since is None:
                    continue
                if roster_key(cartridge) not in desired_keys:
                    continue
                cartridge.retiring_since = None
                cartridge.retired = False
                cartridge.removed = False
                cartridge.hello_failed = False

            # Compute which desired specs are not already registered. A
            # registered install that failed is registered afresh, so a
            # repaired one is tried again; the failed slot leaves the
            # inventory. Twins stay registered, each refused, until one of
            # them leaves the roster.
            present_keys = {
                roster_key(cartridge)
                for cartridge in self._cartridges
                if not cartridge.removed and (not cartridge.hello_failed or cartridge.is_duplicate())
            }
            for spec in desired:
                key = spec_key(spec)
                if key in present_keys:
                    continue
                for cartridge in self._cartridges:
                    if not cartridge.removed and cartridge.hello_failed and roster_key(cartridge) == key:
                        cartridge.removed = True
                new_specs.append(spec)

        # Register the new specs OUTSIDE the lock — register_cartridge_dir
        # takes the lock itself (and hashes the directory, which may be
        # slow). Re-entrant locking is avoided by deferring to it here.
        for spec in new_specs:
            self.register_cartridge_dir(
                spec.entry_point,
                spec.interpreter,
                spec.version_dir,
                spec.id,
                spec.channel,
                spec.registry_url,
                spec.version,
                spec.cap_groups,
                spec.bundle_sha256,
            )

        with self._lock:
            self._refuse_duplicates_locked()
            self._rebuild_capabilities(emit=True)


# =========================================================================
# Helpers
# =========================================================================

def _installed_cartridge_record_from_binary(
    path: str,
    name: str,
    version: str,
    channel: CartridgeChannel,
    registry_url: Optional[str],
) -> Optional["InstalledCartridgeRecord"]:
    """Build the install identity for a cartridge registered by binary path
    (on-demand spawn). The identity tuple ``(registry_url, channel, id,
    version)`` comes from the cartridge's manifest (supplied by the caller —
    the binary path has no bearing on them); the sha256 is taken over the
    binary bytes. Mirrors the reference
    ``installed_cartridge_record_from_binary``. Returns ``None`` if the binary
    is unreadable (the cartridge is then dropped from advertisement rather
    than advertised without a resolvable identity)."""
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError:
        return None
    sha256 = hashlib.sha256(data).hexdigest()
    return InstalledCartridgeRecord(
        registry_url=registry_url,
        id=name,
        channel=channel.value,
        version=version,
        sha256=sha256,
        # On-demand binary: not yet probed/verified at registration time.
        lifecycle=CartridgeLifecycle.DISCOVERED,
    )


def _installed_cartridge_record_from_manifest(
    manifest: bytes,
) -> Optional["InstalledCartridgeRecord"]:
    """Build the install identity for a cartridge attached over raw streams
    (no on-disk anchor: the dev/host-embedded/interop path).

    Advertisement is identity-gated — a cartridge with no identity is
    silently dropped from every RelayNotify (see
    ``_build_installed_cartridge_identities``), so an attached cartridge MUST
    carry a resolvable identity or the host advertises an empty inventory and
    the engine can never route to it. An attached cartridge has already
    completed HELLO + identity verification by the time this is called, so it
    is operational by construction; its identity is sourced from the manifest
    it sent during HELLO (the same ``(registry_url, channel, id, version)``
    tuple a registered install carries), with the sha256 taken over the
    manifest bytes (the only stable artefact available without a file on
    disk). Mirrors the reference ``installed_cartridge_record_from_manifest``.
    Returns ``None`` if the manifest does not parse, or declares a cap
    definition that breaks a definition rule (the caller still attaches; the
    record is honestly absent): an identity is not made out of a manifest
    nobody could take.
    """
    from capdag.bifaci.manifest import CapManifest, ManifestLoadError

    if not manifest:
        return None
    try:
        parsed = CapManifest.from_advertised(manifest)
    except ManifestLoadError:
        return None
    sha256 = hashlib.sha256(manifest).hexdigest()
    return InstalledCartridgeRecord(
        registry_url=parsed.registry_url,
        id=parsed.name,
        channel=parsed.channel,
        version=parsed.version,
        sha256=sha256,
        # Attached ⇒ HELLO + identity verification already succeeded.
        lifecycle=CartridgeLifecycle.OPERATIONAL,
    )


def _parse_cap_groups_from_manifest(manifest: bytes) -> List[Any]:
    """Parse the cartridge's cap_groups from a JSON manifest.

    Returns the list of ``cap_groups`` dicts as declared in the
    manifest. The flat cap-urn list is computed from these groups
    elsewhere — the engine reads ``installed_cartridges[*].cap_groups``
    and derives its own.
    """
    from capdag.standard.caps import CAP_IDENTITY, identity_urn

    if not manifest:
        return []

    parsed = json.loads(manifest)
    cap_groups = parsed.get("cap_groups")
    if not cap_groups:
        raise ValueError("Manifest missing required cap_groups array")

    # The identity cap, by equivalence: every declared cap is parsed, and one
    # that is no cap URN is an error naming it.
    identity = identity_urn()
    has_identity = False
    for group in cap_groups:
        for cap in group.get("caps", []):
            text = cap.get("urn")
            if not isinstance(text, str):
                raise ValueError(f"Manifest cap has no urn text: {cap!r}")
            try:
                parsed_cap = CapUrn.from_string(text)
            except CapUrnError as e:
                raise ValueError(f"Manifest cap '{text}' is no cap URN: {e}") from e
            if parsed_cap.is_equivalent(identity):
                has_identity = True

    if not has_identity:
        raise ValueError(f"Manifest missing required CAP_IDENTITY ({CAP_IDENTITY})")

    # The definitions the host is about to route by are held to the rules
    # here, not taken on the cartridge's word.
    from capdag.cap.definition import Cap
    from capdag.cap.validation import ValidationError, validate_cap_definition

    for group in cap_groups:
        for declared in group.get("caps", []):
            try:
                validate_cap_definition(Cap.from_dict(declared))
            except (ValidationError, ValueError, KeyError, TypeError) as error:
                raise ValueError(
                    f"Cartridge manifest declares an invalid cap definition: {error}"
                ) from error

    return cap_groups


# =========================================================================
# Cartridge host runtime — bounded routing tables with age-based GC
# =========================================================================
#
# This is the engine-side per-host runtime that routes frames between a
# relay connection and a single managed cartridge. The Python mirror does
# not yet host the full async run loop (that lives in CartridgeHost above
# for the relay-host path); what is ported here is the bounded routing-table
# subsystem, its garbage collector, and the protocol-v4 routing/terminal-
# bookkeeping algorithm that decides how a continuation frame is routed and
# when a routing entry is released — exercised in isolation by the
# routing-GC and routing-selection tests. It mirrors Rust
# ``CartridgeHostRuntime`` exactly: four routing maps each with a parallel
# ``*_touched`` clock map, a monotonic ``routing_touch_seq`` stamp, a GC
# that evicts the least-recently-touched entries when a table crosses the
# soft watermark (with a secondary hard-cap pass for extreme runaway), the
# v4 ``incoming_body_done`` / ``incoming_response_done`` terminal-drain
# markers, a per-reason drop counter, and the ``protocol_stats()``
# observability snapshot.


class CartridgeHostRuntime:
    """Engine-side runtime owning bounded routing tables for one host.

    Mirrors the Rust ``CartridgeHostRuntime`` routing-table discipline.
    Protocol v4 (L6/L8/L11): the ``incoming_rxids`` entry for a request
    lives from REQ until the request's RESPONSE terminal, not the
    request-body END — the body END only sets a body-done marker
    (``incoming_body_done``) so self-loop peer-response data frames fall
    through to ``outgoing_rids`` routing; the handler's response terminal
    passing outbound (plus body-done) is what releases the entry. A
    response terminating BEFORE the body END arrives (response-first race)
    is remembered in ``incoming_response_done`` so the body END releases the
    entry immediately. Keeping the entry alive through the response phase is
    what routes engine→cartridge CREDIT grants for the handler's output
    streams — without it, any response larger than the initial window
    deadlocks. A cartridge that creates many distinct request IDs without
    dying would still accumulate entries forever, so the GC evicts the
    oldest entries by touch-sequence once a table crosses its soft
    watermark.
    """

    # Generous cap on the per-host routing tables. ~14x headroom over a
    # long-session steady state (~568 entries) so the GC runs ahead of
    # bursts while still catching a runaway producer.
    ROUTING_TABLE_HARD_CAP: int = 8192
    # Soft watermark — when a table reaches this size, the GC fires and
    # evicts the oldest 25% by touch sequence. ~80% of the hard cap so the
    # GC runs ahead of the cap rather than spinning right at it.
    ROUTING_TABLE_SOFT_WATERMARK: int = 6553
    # Fraction of entries to drop in one GC pass.
    ROUTING_TABLE_GC_EVICTION_FRACTION: float = 0.25

    def __init__(self) -> None:
        # List 1: OUTGOING_RIDS — peer requests sent by cartridges
        # (RID -> cartridge_idx) plus its parallel touched clock.
        self.outgoing_rids: dict = {}
        self.outgoing_rids_touched: dict = {}
        # Bounded ring of RIDs whose routing entries were released by an
        # OBSERVED terminal — a completed request, a completed peer response,
        # or a cartridge death (which synthesizes the ERR terminal itself).
        # This is the discriminator between the two ways a frame can arrive
        # with no routing entry: a hit means the frame crossed its request's
        # terminal in flight (the ordinary teardown race of credit-based flow
        # control — counted as a benign straggler), a miss means the host never
        # routed this RID within the ring's horizon (no_route, a genuine
        # anomaly). GC evictions are deliberately NOT recorded here: an
        # evicted entry never saw its terminal, so a frame for it is real
        # routing loss and stays no_route beside the GC eviction counter.
        self.recent_released_rids: deque = deque()
        # List 2: INCOMING_RXIDS — incoming requests from relay
        # ((XID, RID) -> cartridge_idx). Continuations route by this table.
        self.incoming_rxids: dict = {}
        self.incoming_rxids_touched: dict = {}
        # Which incoming request spawned which outgoing peer RIDs
        # (parent (XID, RID) -> list of child peer RIDs) for cancel cascade.
        self.incoming_to_peer_rids: dict = {}
        self.incoming_to_peer_rids_touched: dict = {}
        # Max-seen seq per flow for cartridge-originated frames (FlowKey -> seq).
        self.outgoing_max_seq: dict = {}
        self.outgoing_max_seq_touched: dict = {}
        # Monotonic stamp source — a strict ordering, not wall-clock.
        self.routing_touch_seq: int = 0
        # Observability counters.
        self.routing_gc_runs_total: int = 0
        self.routing_gc_evicted_total: int = 0
        # Protocol v4 (L6): keys in ``incoming_rxids`` whose REQUEST BODY has
        # terminated (END/ERR delivered to the handler) while the entry
        # stays alive for the response phase. Data/terminal frames for a
        # body-done key are self-loop peer responses and route via
        # ``outgoing_rids``. Cleared with the entry.
        self.incoming_body_done: set = set()
        # Keys whose handler RESPONSE has terminated before the request
        # body END arrived (response-first race). When the body END then
        # arrives, the entry is released immediately. Cleared with the
        # entry.
        self.incoming_response_done: set = set()
        # Dropped-frame accounting (L8): unroutable continuations and
        # frames for dead cartridges are counted drops, never silent
        # losses.
        self.drops: DropCounters = DropCounters()
        # Benign post-terminal stragglers — the expected teardown race,
        # counted per frame type, never drops (nothing went wrong).
        self.stragglers: StragglerCounters = StragglerCounters()
        # Inventory records this host does NOT manage as processes —
        # discovery outcomes like incompatible installs. Merged into every
        # capabilities advertisement so a host-originated RelayNotify can
        # never erase them from the engine's inventory. Mirrors the
        # reference ``static_inventory_records``.
        self.static_inventory_records: List[Any] = []

    def set_static_inventory_records(self, records: List[Any]) -> None:
        """Provide inventory records for cartridges this host does NOT
        manage as processes — discovery outcomes such as incompatible
        installs, carrying their ``attachment_error``. Mirrors the
        reference ``set_static_inventory_records``."""
        self.static_inventory_records = list(records)

    def protocol_stats(self) -> HostProtocolStats:
        """Protocol observability snapshot (L8): drop counters,
        routing-table sizes, and GC totals for this host. Mirrors the
        reference ``protocol_stats``."""
        return HostProtocolStats(
            drops=self.drops.snapshot(),
            stragglers=self.stragglers.snapshot(),
            outgoing_rids=len(self.outgoing_rids),
            incoming_rxids=len(self.incoming_rxids),
            incoming_to_peer_rids=len(self.incoming_to_peer_rids),
            outgoing_max_seq=len(self.outgoing_max_seq),
            routing_gc_runs_total=self.routing_gc_runs_total,
            routing_gc_evicted_total=self.routing_gc_evicted_total,
        )

    # --- touch helpers (called on insert and on every read that hits) ---

    def touch_incoming_rxid(self, key) -> None:
        self.routing_touch_seq += 1
        self.incoming_rxids_touched[key] = self.routing_touch_seq

    def touch_outgoing_rid(self, rid) -> None:
        self.routing_touch_seq += 1
        self.outgoing_rids_touched[rid] = self.routing_touch_seq

    def touch_incoming_to_peer_rids(self, key) -> None:
        self.routing_touch_seq += 1
        self.incoming_to_peer_rids_touched[key] = self.routing_touch_seq

    def touch_outgoing_max_seq(self, key) -> None:
        self.routing_touch_seq += 1
        self.outgoing_max_seq_touched[key] = self.routing_touch_seq

    # --- v4 continuation-frame routing (PATH C) + terminal drain ---
    #
    # These implement the reference ``handle_relay_frame`` PATH C route
    # selection and terminal bookkeeping, and the ``handle_cartridge_frame``
    # response-terminal bookkeeping, as pure operations on the routing
    # tables — the counterpart of the full frame-I/O loop this class does
    # not yet host (see the module note above).

    def route_continuation_frame(
        self,
        xid,
        rid,
        frame_type: FrameType,
        credit_direction: Optional[CreditDirection] = None,
    ):
        """Resolve the cartridge index a continuation frame
        (STREAM_START/CHUNK/STREAM_END/END/ERR/CREDIT) from the relay
        routes to, and apply the v4 terminal bookkeeping.

        Route selection:
        - CREDIT routes by its mandatory direction (L11): a ``response``
          grant credits the HANDLER's output → incoming side; a ``request``
          grant credits the REQUESTER's argument streams → outgoing side.
          The (xid, rid) key alone cannot disambiguate this for self-loop
          peer calls. A CREDIT frame with no direction is a counted
          ``no_route`` drop (v4 requires ``credit_dir``).
        - Data/terminal frames prefer the incoming side while the request
          body is still flowing; after body END they are self-loop peer
          responses and fall through to the outgoing side.

        On a terminal frame (END/ERR): if routed via ``incoming_rxids``, the
        entry STAYS (the handler's response is still flowing and its output
        CREDIT grants route through it) unless the response already
        terminated first (response-first race), in which case it is
        released immediately. If routed via ``outgoing_rids``, a peer
        response completed — clean up.

        Returns ``(cartridge_idx, routed_via_incoming)``, or ``None`` when
        there is no routing entry for this key (already cleaned up) or a
        CREDIT frame carries no direction — both are counted ``no_route``
        drops, never silent losses.

        Mirrors the reference PATH C in ``handle_relay_frame``.
        """
        key = (xid, rid)

        if frame_type == FrameType.CREDIT:
            if credit_direction == CreditDirection.RESPONSE:
                prefer_incoming = True
            elif credit_direction == CreditDirection.REQUEST:
                prefer_incoming = False
            else:
                self.drops.record(DropReason.NO_ROUTE, frame_type)
                return None
        else:
            prefer_incoming = key not in self.incoming_body_done

        cartridge_idx = None
        routed_via_incoming = False
        if prefer_incoming and key in self.incoming_rxids:
            self.touch_incoming_rxid(key)
            cartridge_idx = self.incoming_rxids[key]
            routed_via_incoming = True
        elif rid in self.outgoing_rids:
            self.touch_outgoing_rid(rid)
            cartridge_idx = self.outgoing_rids[rid]
        elif key in self.incoming_rxids:
            # Fallback: no outgoing entry, so this cannot be a self-loop
            # peer response — route to the handler even post-body-END
            # (defensive; normal requests only ever see CREDIT here,
            # handled above).
            self.touch_incoming_rxid(key)
            cartridge_idx = self.incoming_rxids[key]
            routed_via_incoming = True

        if cartridge_idx is None:
            # Discriminate the teardown race from real routing loss: a RID
            # released by an observed terminal is a BENIGN post-terminal
            # straggler (the ordinary END/Credit race — nothing went wrong,
            # counted separately from drops); a RID this host never routed
            # is a genuine anomaly (no_route drop). Counted either way
            # (L6/L8), never a silent loss — and never conflated.
            self._account_unrouted(rid, frame_type)
            return None

        is_terminal = frame_type.is_terminal()
        if is_terminal:
            if routed_via_incoming:
                if key in self.incoming_response_done:
                    # Response already terminated (response-first race): the
                    # request is fully over — release.
                    self.incoming_response_done.discard(key)
                    self.incoming_rxids.pop(key, None)
                    self.incoming_rxids_touched.pop(key, None)
                    self.note_released_rid(rid)
                else:
                    self.incoming_body_done.add(key)
            else:
                # Peer response completed — clean up outgoing_rids.
                self.outgoing_rids.pop(rid, None)
                self.outgoing_rids_touched.pop(rid, None)
                self.note_released_rid(rid)

        return (cartridge_idx, routed_via_incoming)

    # How many terminal-released RIDs the discrimination ring retains
    # (mirrors the Rust host's RECENT_RELEASED_RIDS_CAP).
    RECENT_RELEASED_RIDS_CAP = 64

    def note_released_rid(self, rid) -> None:
        """Record that ``rid``'s routing entry was released by an observed
        terminal (see ``recent_released_rids``). Deduplicated; bounded at
        ``RECENT_RELEASED_RIDS_CAP``."""
        if rid in self.recent_released_rids:
            return
        if len(self.recent_released_rids) == self.RECENT_RELEASED_RIDS_CAP:
            self.recent_released_rids.popleft()
        self.recent_released_rids.append(rid)

    def recently_released_rid(self, rid) -> bool:
        """Whether ``rid``'s routing entry was recently released by a
        terminal — the benign-straggler / no_route discriminator for
        unroutable frames."""
        return rid in self.recent_released_rids

    def _account_unrouted(self, rid, frame_type: FrameType) -> None:
        """Account an unroutable frame for the narrow case it actually is: a
        rid a terminal just released is a BENIGN straggler (counted per
        frame type, never a drop); a rid this host never routed is a
        genuine ``no_route`` drop."""
        from capdag.bifaci.request_state import Disposition

        disposition = Disposition.of(False, self.recently_released_rid(rid))
        if disposition is Disposition.STRAGGLER:
            self.stragglers.record(frame_type)
        elif disposition is Disposition.NO_ROUTE:
            self.drops.record(DropReason.NO_ROUTE, frame_type)
        else:
            raise RuntimeError("BUG: a frame with no routing entry cannot be routed")

    def record_response_terminal(self, xid, rid) -> None:
        """Record that the handler's RESPONSE terminal (END/ERR) has passed
        outbound to the relay for request ``(xid, rid)``.

        The handler's RESPONSE terminal is the request's true end at this
        host (v4): once the body has completed too, release the incoming
        routing entry and its body-done marker. If the response terminates
        BEFORE the body END arrives (response-first race), remember it so
        the body END releases the entry immediately.

        Mirrors the reference response-terminal bookkeeping in
        ``handle_cartridge_frame``.
        """
        key = (xid, rid)
        if key in self.incoming_body_done:
            self.incoming_body_done.discard(key)
            self.incoming_rxids.pop(key, None)
            self.incoming_rxids_touched.pop(key, None)
            self.note_released_rid(rid)
        elif key in self.incoming_rxids:
            self.incoming_response_done.add(key)

    def remove_incoming_rxid(self, key) -> None:
        """Fully release an ``incoming_rxids`` entry and its v4 terminal
        markers (cartridge death / cancellation cleanup). Mirrors the
        reference cleanup sweep that clears ``incoming_body_done`` /
        ``incoming_response_done`` alongside ``incoming_rxids`` wherever the
        entry is removed."""
        self.incoming_rxids.pop(key, None)
        self.incoming_rxids_touched.pop(key, None)
        self.incoming_body_done.discard(key)
        self.incoming_response_done.discard(key)
        # A death/cancel sweep synthesizes the terminal for this request;
        # frames for it classify as benign stragglers, not routing anomalies.
        self.note_released_rid(key[1])

    # --- garbage collector ---

    def gc_routing_tables_if_needed(self) -> None:
        """Run the GC on any table that has crossed its soft watermark.

        Each table is GC'd independently (their key sets don't overlap so
        there's no benefit to ganging them).
        """
        if len(self.incoming_rxids) >= self.ROUTING_TABLE_SOFT_WATERMARK:
            self._gc_routing_table(self.incoming_rxids, self.incoming_rxids_touched)
        if len(self.outgoing_rids) >= self.ROUTING_TABLE_SOFT_WATERMARK:
            self._gc_routing_table(self.outgoing_rids, self.outgoing_rids_touched)
        if len(self.incoming_to_peer_rids) >= self.ROUTING_TABLE_SOFT_WATERMARK:
            self._gc_routing_table(
                self.incoming_to_peer_rids, self.incoming_to_peer_rids_touched
            )
        if len(self.outgoing_max_seq) >= self.ROUTING_TABLE_SOFT_WATERMARK:
            self._gc_routing_table(self.outgoing_max_seq, self.outgoing_max_seq_touched)

    def _gc_routing_table(self, primary: dict, touched: dict) -> None:
        """Drop the oldest ``GC_EVICTION_FRACTION`` of ``primary`` (and its
        matching ``touched`` entries) by touch-sequence ascending.

        Keys missing from ``touched`` are treated as oldest (sequence 0) —
        evicting them is safer than letting them linger.
        """
        before_count = len(primary)
        evict_count = max(
            1, int(before_count * self.ROUTING_TABLE_GC_EVICTION_FRACTION)
        )

        # Pick the oldest N by touched-at (ascending).
        candidates = sorted(
            primary.keys(), key=lambda k: touched.get(k, 0)
        )
        for key in candidates[:evict_count]:
            primary.pop(key, None)
            touched.pop(key, None)

        self.routing_gc_runs_total += 1
        self.routing_gc_evicted_total += evict_count

        # Secondary "hard cap" pass: if still at or above the hard cap
        # (extreme runaway), evict more aggressively until back under the
        # soft watermark. Bounded loop — a couple of iterations at most.
        while len(primary) >= self.ROUTING_TABLE_HARD_CAP:
            extra_evict = max(
                1, len(primary) - self.ROUTING_TABLE_SOFT_WATERMARK
            )
            extras = sorted(primary.keys(), key=lambda k: touched.get(k, 0))
            for key in extras[:extra_evict]:
                primary.pop(key, None)
                touched.pop(key, None)
            self.routing_gc_evicted_total += extra_evict
