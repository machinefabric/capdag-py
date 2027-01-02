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

import dataclasses
import hashlib
import json
import queue
import subprocess
import threading
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from capdag import _formal as model
from capdag.bifaci import launch
from capdag.bifaci.death import EXIT_WAIT_LIMIT, StreamEnd, death_report
from capdag.bifaci.frame import (
    AttributionClass,
    Frame,
    FlowKey,
    FrameType,
    Limits,
    DropReason,
    CreditDirection,
)
from capdag.bifaci.hosted import (
    CartridgeProcess,
    CartridgeStart,
    StartOutcome,
    StartSpec,
    attachment_error_now,
    start_hosted,
)
from capdag.bifaci.io import (
    FrameReader,
    FrameWriter,
    handshake,
    verify_identity,
    CborError,
)
from capdag.bifaci.relay_switch import (
    InstalledCartridgeRecord,
    CartridgeAttachmentError,
    CartridgeAttachmentErrorKind,
    CartridgeRuntimeStats,
    _extract_parent_rid,
    _installed_cartridge_record_to_wire,
)
from capdag.bifaci.cartridge_repo import CartridgeChannel
from capdag.bifaci.cartridge_address import (
    TARGET_CARTRIDGE_META,
    CartridgeAddress,
    take_target_cartridge,
)
from capdag.bifaci.cartridge_standing import cap_urns_of, twins_among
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
# Internal types
# =========================================================================

@dataclass
class _CartridgeEvent:
    """An event of a cartridge: a frame its reader read, the end of its output
    (``stream_end``), or what its start came to (``started``)."""
    cartridge_idx: int
    generation: int = 0
    frame: Optional[Frame] = None
    stream_end: Optional[StreamEnd] = None
    started: Optional[StartOutcome] = None


@dataclass
class RegisteredDirSpec:
    """A cartridge a host attaches by its version directory."""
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
    #: The SHA-256 of the directory, part of the cartridge's identity: the same
    #: version with other bytes is another cartridge.
    sha256: str
    #: It is a bundled cartridge, whose directory is held to ``sha256`` each
    #: time it is started.
    bundled: bool = False
    #: Its folder holds other files by now, those of an update that has not greeted
    #: yet, or is gone: a process it has goes on being called, and none is started
    #: for it.
    files_gone: bool = False

    def address(self) -> CartridgeAddress:
        """The cartridge's full identity."""
        return CartridgeAddress(
            registry_url=self.registry_url, channel=self.channel, id=self.id, version=self.version, sha256=self.sha256
        )


@dataclass
class RefusedCartridge:
    """An installed cartridge that is refused or held back."""
    #: What is announced of it, with its ``attachment_error``.
    record: InstalledCartridgeRecord
    #: Its folder, which tells it from a copy: both have one address.
    version_dir: str


@dataclass
class Roster:
    """What one discovery found, whole: everything installed, each attached or
    with why it is not. A host takes it in place of the one before
    (:meth:`CartridgeHost.take_roster`,
    :meth:`CartridgeProcessHandle.sync_roster`)."""
    #: The cartridges the host attaches, started when they are called.
    attached: List[RegisteredDirSpec] = field(default_factory=list)
    #: Each one refused or held back: never started, and announced with why.
    refused: List[RefusedCartridge] = field(default_factory=list)

    @classmethod
    def of(cls, discovered: List[Any]) -> "Roster":
        """The roster of what a discovery found."""
        from capdag.bifaci.cartridge_discovery import DiscoveredCartridgeDirectory

        roster = cls()
        for found in discovered:
            if isinstance(found, DiscoveredCartridgeDirectory):
                roster.attached.append(RegisteredDirSpec(
                    entry_point=str(found.entry_point),
                    interpreter=found.interpreter,
                    version_dir=str(found.version_dir),
                    id=found.id,
                    channel=found.channel,
                    registry_url=found.registry_url,
                    version=found.version,
                    cap_groups=found.cap_groups,
                    sha256=found.sha256,
                    bundled=found.bundled,
                    files_gone=found.files_gone,
                ))
            else:
                record = InstalledCartridgeRecord(
                    registry_url=found.registry_url,
                    id=found.id,
                    channel=found.channel.value,
                    version=found.version,
                    sha256=found.sha256,
                    attachment_error=found.error,
                    declared_caps=list(found.declared_caps),
                )
                roster.refused.append(RefusedCartridge(record, str(found.version_dir)))
        return roster


# How long a cartridge that may no longer be used keeps running to finish the
# requests it is already serving.
#
# Refusing or retiring one means "stop giving this install NEW work", not
# "destroy the work it is doing". It takes no call from then on, and is stopped
# when the last it serves has ended. This bound is a backstop for a cartridge
# that never finishes. Mirrors the reference ``RETIRE_DRAIN_TIMEOUT``.
RETIRE_DRAIN_TIMEOUT_SECONDS = 600.0

# How often a running host says again what it holds, with fresh runtime stats,
# while a cartridge runs, in seconds.
STATS_INTERVAL_SECONDS = 2.0


class CartridgeProcessHandle:
    """Thread-safe handle for sending commands to a running
    ``CartridgeHost``, each applied in the host's own loop. Obtained via
    ``process_handle()``."""

    def __init__(self, host: "CartridgeHost"):
        self._host = host
        self._deliver = host._deliver

    def sync_roster(self, roster: Roster) -> None:
        """Replace everything the host holds of the installed cartridges, in one
        step, and announce it once (:meth:`CartridgeHost.take_roster`)."""
        self._deliver(("roster", roster))

    def try_again(self, only: Optional[CartridgeAddress] = None) -> None:
        """Start at once the cartridge of this identity, or every one when ``only``
        is ``None``, whose last start failed and that nothing else refuses. Until
        that start has ended it stays not in use, with why, and calls that come are
        kept; then it is used, or refused anew. It does nothing to any other
        cartridge."""
        self._deliver(("try_again", only))

    def runs(self, cartridge: CartridgeAddress) -> bool:
        """Whether the cartridge of this identity has a process."""
        with self._host._lock:
            return any(
                each.running and each.installed_identity is not None and cartridge.names(each.installed_identity)
                for each in self._host._cartridges
            )

    def kill_cartridge(self, pid: int) -> None:
        """Request that the host kill a specific cartridge process by PID."""
        self._deliver(("kill_cartridge", pid))


def _refusal_said(why: CartridgeAttachmentError) -> Tuple[str, str]:
    """What a call addressed to a cartridge refused for ``why`` is told: the ERR's
    code and words. One that did not greet, or has not yet, or that cannot be started
    at all, is
    ``CARTRIDGE_UNAVAILABLE``; one the host refused — a twin of another artifact of
    its identity, a failed identity check, a disabled, misplaced or changed install
    — is ``CARTRIDGE_REFUSED``. Either way with the refusal's words."""
    unavailable = why.kind in (
        CartridgeAttachmentErrorKind.HANDSHAKE_FAILED,
        CartridgeAttachmentErrorKind.AWAITS_GREETING,
        CartridgeAttachmentErrorKind.MANIFEST_INVALID,
        CartridgeAttachmentErrorKind.INCOMPATIBLE,
        CartridgeAttachmentErrorKind.ENTRY_POINT_MISSING,
    )
    return ("CARTRIDGE_UNAVAILABLE" if unavailable else "CARTRIDGE_REFUSED", why.message)


class _ManagedCartridge:
    """A cartridge managed by the CartridgeHost."""

    def __init__(self, path: str = "", cap_groups: Optional[List[Any]] = None):
        self.path = path
        #: The interpreter a dev install recorded for its script entry; the
        #: entry is started under it. ``None`` for an entry that runs itself
        #: or runs under the interpreter PATH holds.
        self.interpreter: Optional[str] = None
        # The version directory of a cartridge registered from one; it takes
        # part in rosters. None for a binary or an attached connection.
        self.cartridge_dir: Optional[str] = None
        # A bundled cartridge: its directory is held to its identity's hash, the
        # one its build's signed bundle manifest records, each time it is
        # started, and one that was changed is refused there.
        self.bundled: bool = False
        # Its directory holds other files by now, those of an update that has not
        # greeted yet: no process is started from it.
        self.files_gone: bool = False
        # Where the cartridge stands with this host, its process and the calls it
        # serves (hosted.py): one state, decided by the model.
        self.hosted: model.Hosted = model.hosted_taken(True)
        # The running process; None while none runs.
        self.process: Optional[CartridgeProcess] = None
        # The start under way, and every frame that came for the cartridge
        # meanwhile, in order.
        self.start: Optional[CartridgeStart] = None
        self.kept: List[Frame] = []
        # When a cartridge that may no longer be used was left to finish the
        # calls it serves.
        self.draining_since: Optional[float] = None
        # The host itself refused it, as one of two artifacts of one identity
        # (``_refuse_twins_locked``): it is attached again when the other has
        # gone. A copy a discovery refused is not one.
        self.twin: bool = False
        # Why its last start failed, until one succeeds; None when it did not. A
        # look leaves it.
        self.start_failure: Optional[CartridgeAttachmentError] = None
        # Cartridge's cap_groups: the single source of truth for what
        # caps this cartridge claims — populated at registration
        # time (probe HELLO at discovery) and refreshed on each
        # spawn/HELLO. The flat cap-URN list is derived from these on
        # demand via ``cap_urns()``. Mirrors the Rust
        # ``ManagedCartridge.cap_groups`` design.
        self.cap_groups: List[Any] = list(cap_groups) if cap_groups else []
        # Resolved installed-cartridge identity (registry_url, id,
        # channel, version, sha256), with why it may not be used when it may
        # not. None for a cartridge that carries no on-disk anchor. Gates
        # whether the cartridge is announced at all.
        self.installed_identity: Optional["InstalledCartridgeRecord"] = None
        # Monotonic process identity. Reader events carry this generation so
        # a delayed event from a stopped process cannot affect its replacement.
        self.generation: int = 0
        # Cumulative protocol drop count self-reported by the cartridge as
        # ``drops_total`` in heartbeat response meta. ``None`` until the
        # first heartbeat round-trip carries the counter. Survives across
        # readings (each heartbeat carries the cartridge's running total).
        self.protocol_drops_total: Optional[int] = None
        # The cartridge's last-known concurrency-pool state map (see
        # ``bifaci.pools``): captured at HELLO and refreshed by every
        # heartbeat reply. This IS the capacity surface; there is no scalar.
        self.pool_states: Dict[str, Any] = {}
        # Pending host-initiated heartbeat probes sent to this cartridge
        # (MessageId -> monotonic sent time). A heartbeat frame whose id
        # matches an entry here is a RESPONSE to our own probe (ingest
        # self-reported meta); anything else is a cartridge-initiated
        # heartbeat request (echo immediately). Mirrors the reference
        # ``ManagedCartridge.pending_heartbeats``.
        self.pending_heartbeats: dict = {}

    @property
    def in_use(self) -> bool:
        """Whether the cartridge is used: its host attached it, and its last start
        did not fail."""
        return model.in_use(self.hosted)

    @property
    def attached(self) -> bool:
        """Whether nothing the host looked at refuses the cartridge. One whose start
        failed is attached, and not in use."""
        return isinstance(self.hosted.place, model.HostedPlaceAttached)

    @property
    def retired(self) -> bool:
        """Whether the host no longer holds the cartridge: it is in no
        announcement, and its slot waits for the same artifact to come back."""
        return isinstance(self.hosted.place, model.HostedPlaceRetired)

    @property
    def starting(self) -> bool:
        return isinstance(self.hosted.process, model.HostedProcessStarting)

    @property
    def running(self) -> bool:
        return isinstance(self.hosted.process, model.HostedProcessRunning)

    def refused_for(self, why: Optional[CartridgeAttachmentError]) -> None:
        """Record why the roster, or the host itself for a twin, refuses the
        cartridge; ``None`` when neither does. Every announcement carries it until
        the host looks again. That a start failed is apart from it
        (``start_failure``). A cartridge
        without an identity has no channel to report it under, and synthesizing
        one would collapse the release/nightly distinction at the wire boundary
        — so that is a bug, raised as one."""
        if self.installed_identity is None:
            raise RuntimeError(
                "BUG: a cartridge without an InstalledCartridgeRecord was refused "
                f"(path '{self.path}'). Channels are part of identity; we never synthesize "
                "one without channel info."
            )
        self.installed_identity.attachment_error = why

    def unusable(self) -> Tuple[str, str]:
        """What a call addressed to this cartridge, or kept for its start, is told
        when it may not be used: why it is refused, or that it is gone."""
        if self.retired:
            return ("CARTRIDGE_RETIRED", f"Cartridge '{self.path}' is no longer among what its host holds")
        return _refusal_said(self.refusal())

    def refusal(self) -> CartridgeAttachmentError:
        """Why this cartridge, which is not in use, is not: what refuses it, as long
        as something does, and else why its last start failed."""
        error = self.installed_identity.attachment_error if self.installed_identity else None
        error = error or self.start_failure
        if error is None:
            raise RuntimeError(f"BUG: the cartridge at '{self.path}' is not in use, and no reason was recorded")
        return error

    def stopped(self) -> str:
        """What the calls of this cartridge are told when its host stops its
        process, because it may no longer be used."""
        if self.retired:
            return f"Cartridge {self.path} retired: it is no longer in the host's desired roster."
        return f"Cartridge {self.path} was stopped: {self.refusal().message}"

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
        return cap_urns_of(self.cap_groups)


# =========================================================================
# CartridgeHost — multi-cartridge relay-based host
# =========================================================================

class _HostEnded(Exception):
    """The relay closed: the host's loop ends."""


class CartridgeHost:
    """Manages N cartridges, each called by its full identity.

    Cartridges are either registered (started when a call needs them) or
    attached (pre-connected). The switch names the cartridge of each REQ; its
    continuation frames follow it by ``(XID, RID)``. Where each cartridge stands,
    when it is started and stopped, and what becomes of the calls that wait is
    the proved model's (hosted.py).

    Matches the Rust CartridgeHostRuntime and Go CartridgeHost architectures.

    **Routing.** The ``incoming_rxids`` entry for a request lives from REQ until
    the request's RESPONSE terminal, not the request-body END — the body END only
    sets a body-done marker (``incoming_body_done``) so self-loop peer-response
    data frames fall through to ``outgoing_rids`` routing; the handler's response
    terminal passing outbound (plus body-done) is what releases the entry. A
    response terminating BEFORE the body END arrives (response-first race) is
    remembered in ``incoming_response_done`` so the body END releases the entry
    immediately. Keeping the entry alive through the response phase is what
    routes engine→cartridge CREDIT grants for the handler's output streams —
    without it, any response larger than the initial window deadlocks. A
    cartridge that creates many distinct request IDs without dying would still
    accumulate entries forever, so the GC evicts the oldest entries by
    touch-sequence once a table crosses its soft watermark.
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

    def __init__(self, discovered: bool = True):
        self._cartridges: List[_ManagedCartridge] = []
        # What this host allows its cartridges to do (12.2 §Policy): given by
        # the relay's POLICY frames, or by set_policy for a host its builder
        # tells directly. Sent to each cartridge before anything is routed to
        # it; None until the first one, and no routed request is served then.
        self._policy = None
        self._capabilities: Optional[bytes] = None
        self._lock = threading.Lock()
        # What the loop takes, in order: ("relay", frame), ("relay_closed",
        # error), ("event", _CartridgeEvent), ("roster", Roster) and
        # ("kill_cartridge", pid).
        self._inbox: queue.Queue = queue.Queue(maxsize=1024)
        # Set when run() has ended: what a reader or a start still has to say
        # then is nobody's.
        self._ended = threading.Event()
        # The relay's writer while run() is under way; None before.
        self._relay_writer: Optional[FrameWriter] = None
        # The records of the roster's cartridges this host was never given to
        # run: those it refuses or holds back, each with its
        # ``attachment_error``. Announced with the others, each time.
        self._refused: List["InstalledCartridgeRecord"] = []
        # Whether what this host holds is the outcome of a look at what is
        # installed. False only on a host made by ``awaiting_discovery``, until
        # its first roster.
        self._discovered = discovered
        # Starts a cartridge (``hosted.start_hosted``).
        self._start_cartridge = lambda spec, start: start_hosted(spec, start, _parse_cap_groups_from_manifest)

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
        # The last sequence number a cartridge sent on each flow that has not
        # ended (FlowKey -> seq): the ERR this host ends a flow with, for a
        # cartridge that no longer can, is the next.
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
        # Requests in ``incoming_rxids`` whose answer has ended: their cartridge
        # no longer serves them. Cleared with the entry.
        self._incoming_ended: set = set()
        # Dropped-frame accounting (L8): unroutable continuations and
        # frames for dead cartridges are counted drops, never silent
        # losses.
        self.drops: DropCounters = DropCounters()
        # Benign post-terminal stragglers — the expected teardown race,
        # counted per frame type, never drops (nothing went wrong).
        self.stragglers: StragglerCounters = StragglerCounters()

    @classmethod
    def awaiting_discovery(cls) -> "CartridgeHost":
        """A host whose cartridges are still being looked for: it announces
        nothing installed and that it has not looked, until it is given its
        roster."""
        return cls(discovered=False)

    def process_handle(self) -> CartridgeProcessHandle:
        """A thread-safe handle for sending commands to this host's loop. It
        stays valid for the lifetime of ``run()``."""
        return CartridgeProcessHandle(self)

    def _deliver(self, item: tuple) -> None:
        """Hand ``item`` to the loop, waiting for room; once the host has ended it
        is nobody's."""
        while not self._ended.is_set():
            try:
                self._inbox.put(item, timeout=0.5)
                return
            except queue.Full:
                continue

    def take_roster(self, roster: Roster) -> None:
        """Give a host that is not running yet what discovery found.
        :meth:`CartridgeProcessHandle.sync_roster` gives it to a running one."""
        with self._lock:
            if self._relay_writer is not None:
                raise RuntimeError(
                    "BUG: take_roster on a running host; its handle's sync_roster gives it a roster in its own loop"
                )
        self._sync_roster(roster)

    def announcement(self) -> dict:
        """What the host announces: everything it knows to be installed, each
        attached or with why it is not."""
        with self._lock:
            return self._announcement_locked()

    def _announcement_locked(self) -> dict:
        return {
            "discovered": self._discovered,
            "installed_cartridges": self._build_installed_cartridge_identities(),
            "host_protocol_stats": self.protocol_stats().to_dict(),
        }

    def _refuse_twins_locked(self) -> None:
        """Leave unattached every cartridge another artifact of whose full
        identity (registry, channel, id, version and directory SHA-256) is on
        this host: which those are is the model's
        (``formal/CapDAG/Registry/Standing.lean``, ``twinsOf``). A call is
        addressed to a cartridge by its identity, so two of one identity cannot
        be addressed apart: each carries the attachment error ``Duplicate``,
        naming the identity and where each is, and none of their caps is
        advertised. Only those the host would attach are asked about: one
        refused for a reason of its own keeps that reason. A cartridge whose twin
        has gone is attached again. Run after every change to the cartridges;
        caller must hold ``self._lock``."""
        held = [
            idx
            for idx, c in enumerate(self._cartridges)
            if (c.attached or c.twin) and not c.retired and c.installed_identity is not None
        ]
        twins = {
            held[at]: message
            for at, message in twins_among(
                [CartridgeAddress.of(self._cartridges[idx].installed_identity) for idx in held],
                lambda at: self._cartridges[held[at]].location(held[at]),
            )
        }
        for idx in held:
            cartridge = self._cartridges[idx]
            if idx in twins:
                if not cartridge.twin or cartridge.installed_identity.attachment_error.message != twins[idx]:
                    cartridge.refused_for(attachment_error_now(CartridgeAttachmentErrorKind.DUPLICATE, twins[idx]))
                cartridge.twin = True
                if cartridge.attached:
                    self._hosted_on_locked(idx, model.HostedEventRefuse(False))
            elif cartridge.twin:
                cartridge.twin = False
                cartridge.refused_for(None)
                self._hosted_on_locked(idx, model.HostedEventAttach())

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
            cartridge = _ManagedCartridge(path=path, cap_groups=cap_groups)
            cartridge.installed_identity = _installed_cartridge_record_from_binary(
                path, name, version, channel, registry_url
            )
            self._cartridges.append(cartridge)
            self._refuse_twins_locked()

    def register_cartridge_dir(self, spec: RegisteredDirSpec) -> None:
        """Register a directory-based cartridge for on-demand spawning. Its
        identity's hash is the one discovery took of its directory, or, for a
        bundled one, the one its build's signed bundle manifest records, which
        the directory is held to each time the cartridge is started. Mirrors the
        Rust ``register_cartridge_dir``."""
        with self._lock:
            self._register_cartridge_dir_locked(spec)
            self._refuse_twins_locked()

    def _register_cartridge_dir_locked(self, spec: RegisteredDirSpec) -> None:
        if not spec.sha256:
            raise ValueError(
                f"cartridge '{spec.id}' at '{spec.version_dir}' is registered without the hash of its "
                "directory, which is part of its identity"
            )
        cartridge = _ManagedCartridge(path=spec.entry_point, cap_groups=spec.cap_groups)
        cartridge.interpreter = spec.interpreter
        cartridge.cartridge_dir = str(spec.version_dir)
        cartridge.bundled = spec.bundled
        cartridge.files_gone = spec.files_gone
        cartridge.installed_identity = InstalledCartridgeRecord(
            registry_url=spec.registry_url,
            id=spec.id,
            channel=spec.channel.value,
            version=spec.version,
            sha256=spec.sha256,
        )
        self._cartridges.append(cartridge)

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
        process = CartridgeProcess("", None, FrameReader(cartridge_stdout), FrameWriter(cartridge_stdin))
        try:
            result = handshake(process.reader, process.writer)
            verify_identity(process.reader, process.writer)
        except Exception as e:
            raise Handshake(f"handshake failed: {e}")
        process.manifest, process.limits, process.pool_states = result.manifest, result.limits, result.pool_states
        process.cap_groups = _parse_cap_groups_from_manifest(result.manifest)

        with self._lock:
            cartridge_idx = len(self._cartridges)
            cartridge = _ManagedCartridge()
            # Derive the install identity from the HELLO manifest. Advertisement
            # is identity-gated, so without this the attached cartridge is
            # silently excluded from every RelayNotify and the engine can never
            # route to it (the dev/interop relay path).
            cartridge.installed_identity = _installed_cartridge_record_from_manifest(result.manifest)
            self._cartridges.append(cartridge)
            # It comes started and checked: its start is over, and no call
            # waited. It is given its policy before anything is routed to it.
            self._hosted_on_locked(cartridge_idx, model.HostedEventCall())
            self._hosted_on_locked(cartridge_idx, model.HostedEventStarted(0))
            self._take_process_locked(cartridge_idx, process)
            self._refuse_twins_locked()
            self._rebuild_capabilities()
        return cartridge_idx

    # --- one cartridge: its standing, its process, its calls (hosted.py) ---

    def _hosted_on_locked(self, idx: int, event: Any) -> "model.HostedAct":
        """Take one event of a cartridge to the model and carry out what it says
        of the process; what it says of a call is the caller's, who has the
        call. Caller holds ``self._lock``."""
        cartridge = self._cartridges[idx]
        turn = model.hosted_on(cartridge.hosted, event)
        cartridge.hosted = turn.next
        if isinstance(turn.act, model.HostedActStop):
            self._lose_process_locked(idx)
            self._end_calls_locked(idx, "CARTRIDGE_RETIRED", AttributionClass.ENVIRONMENT, cartridge.stopped())
        elif isinstance(turn.act, model.HostedActDrain) and cartridge.draining_since is None:
            cartridge.draining_since = time.monotonic()
        if cartridge.attached or not cartridge.running:
            cartridge.draining_since = None
        return turn.act

    def _begin_start_locked(self, idx: int) -> None:
        """Start the cartridge's process beside the loop, which hears what it
        came to (:meth:`_start_ended_locked`). Caller holds ``self._lock``."""
        cartridge = self._cartridges[idx]
        start = cartridge.start = CartridgeStart()
        identity = cartridge.installed_identity
        spec = StartSpec(
            path=cartridge.path,
            interpreter=cartridge.interpreter,
            bundled=cartridge.bundled,
            dir=cartridge.cartridge_dir or "",
            id=identity.id if identity else "",
            version=identity.version if identity else "",
            sha256=identity.sha256 if identity else "",
        )

        def run() -> None:
            outcome = self._start_cartridge(spec, start)
            self._deliver(("event", _CartridgeEvent(idx, started=outcome)))
            if self._ended.is_set() and outcome.process is not None:
                outcome.process.discard()

        threading.Thread(target=run, name="cartridge-start", daemon=True).start()

    def _start_ended_locked(self, idx: int, outcome: StartOutcome) -> None:
        """A cartridge's start has ended. Caller holds ``self._lock``."""
        cartridge = self._cartridges[idx]
        if cartridge.start is not outcome.start:
            raise RuntimeError(f"BUG: a start of cartridge {idx} ended that is not the one under way")
        cartridge.start = None
        kept, cartridge.kept = cartridge.kept, []
        if outcome.refused is not None:
            cartridge.start_failure = outcome.refused
            self._hosted_on_locked(idx, model.HostedEventStartFailed())
            self._refuse_kept_locked(idx)
            return
        calls = sum(1 for frame in kept if frame.frame_type == FrameType.REQ)
        act = self._hosted_on_locked(idx, model.HostedEventStarted(calls))
        if isinstance(act, model.HostedActDeliverKept):
            cartridge.start_failure = None
            self._take_process_locked(idx, outcome.process)
            for frame in kept:
                cartridge.process.writer_queue.put(frame)
            self._rebuild_capabilities(emit=True)
        else:
            outcome.process.discard()
            self._refuse_kept_locked(idx)

    def _refuse_kept_locked(self, idx: int) -> None:
        """Tell the calls kept for a start why the cartridge cannot serve them.
        What the host holds is said first, so whoever hears the refusal has the
        reason with the cartridge. Caller holds ``self._lock``."""
        self._rebuild_capabilities(emit=True)
        code, message = self._cartridges[idx].unusable()
        self._end_calls_locked(idx, code, AttributionClass.ENVIRONMENT, message)

    def _take_process_locked(self, idx: int, process: CartridgeProcess) -> None:
        """Make ``process`` the cartridge's: its policy goes first, before
        anything routed. Caller holds ``self._lock``."""
        cartridge = self._cartridges[idx]
        cartridge.generation += 1
        cartridge.process = process
        cartridge.pool_states = process.pool_states
        cartridge.cap_groups = process.cap_groups
        self._give_policy_locked(idx)
        if process.writer is not None:
            threading.Thread(target=self._writer_loop, args=(process.writer, process.writer_queue), daemon=True).start()
        if process.reader is not None:
            threading.Thread(
                target=self._reader_loop, args=(idx, cartridge.generation, process.reader), daemon=True
            ).start()

    def _lose_process_locked(self, idx: int) -> None:
        """Take the process from its cartridge and end it: what its reader still
        delivers is nobody's. Caller holds ``self._lock``."""
        cartridge = self._cartridges[idx]
        process, cartridge.process = cartridge.process, None
        cartridge.generation += 1
        cartridge.pending_heartbeats.clear()
        if process is not None:
            process.discard()

    def _end_calls_locked(self, idx: int, code: str, attribution: AttributionClass, message: str) -> None:
        """End every call a cartridge was serving, or that waited for its start,
        and every call it had made, each with an ERR saying why. Caller holds
        ``self._lock``."""
        for key in [key for key, at in self.incoming_rxids.items() if at == idx]:
            # One whose answer has already ended is only released.
            if key not in self._incoming_ended:
                self._send_err_locked(key[1], key[0], code, attribution, message)
            self.remove_incoming_rxid(key)
        for rid in [rid for rid, at in self.outgoing_rids.items() if at == idx]:
            self._send_err_locked(rid, None, code, attribution, message)
            self._remove_outgoing_rid(rid)

    def _send_err_locked(self, rid, xid, code: str, attribution: AttributionClass, message: str) -> None:
        """Answer a request with an ERR. A relay that has closed has nobody to
        hear it, and its reader ends the host."""
        if self._relay_writer is None:
            raise RuntimeError("BUG: an ERR for the relay of a host that has none: nothing can be under way before run()")
        err = Frame.err(rid, code, attribution, message)
        err.routing_id = xid
        err.seq = self._end_flow(err)
        self._write_relay(err)

    def _write_relay(self, frame: Frame) -> None:
        try:
            self._relay_writer.write(frame)
        except (OSError, ValueError, CborError):
            pass  # the relay closed mid-write: its reader ends the host

    def _call_ended_locked(self, key) -> None:
        """The answer to a request has ended: its cartridge serves one call less,
        and one that waited for its last is stopped. Caller holds
        ``self._lock``."""
        idx = self.incoming_rxids.get(key)
        if idx is None or key in self._incoming_ended:
            return
        self._incoming_ended.add(key)
        if idx < len(self._cartridges) and self._cartridges[idx].running:
            self._hosted_on_locked(idx, model.HostedEventEnded())

    def _cancel_locked(self, frame: Frame) -> None:
        """The switch cancels a request, for a stated reason. A call still kept
        for a start is taken out and never delivered; the start goes on. A
        running one is told, and ends the call itself, and the calls the request
        made are cancelled under the same reason; or, when the reason says so,
        its process is killed, with every call it served. Caller holds
        ``self._lock``."""
        key = (frame.routing_id, frame.id)
        idx = self.incoming_rxids.get(key)
        if idx is None:
            return
        self.touch_incoming_rxid(key)
        reason = frame.cancel_reason()
        cartridge = self._cartridges[idx]
        terminal = (reason.terminal_code(), reason.terminal_class(), reason.terminal_message())
        if cartridge.starting:
            if not isinstance(self._hosted_on_locked(idx, model.HostedEventKeptCancelled()), model.HostedActEndKept):
                raise RuntimeError(f"BUG: cartridge {idx} is starting, and the model keeps no call for it")
            cartridge.kept = [kept for kept in cartridge.kept if (kept.routing_id, kept.id) != key]
            self._send_err_locked(frame.id, frame.routing_id, *terminal)
            self.remove_incoming_rxid(key)
        elif reason.force_kill:
            self._hosted_on_locked(idx, model.HostedEventDied())
            self._lose_process_locked(idx)
            self._end_calls_locked(idx, *terminal)
            self._rebuild_capabilities(emit=True)
        else:
            self._send_to_cartridge(idx, frame)
            for peer in self.incoming_to_peer_rids.get(key, ()):
                self._write_relay(Frame.cancel(peer, dataclasses.replace(reason, force_kill=False)))

    def _expire_drains_locked(self, now: float) -> None:
        """Stop the cartridges that were given
        :data:`RETIRE_DRAIN_TIMEOUT_SECONDS` to finish their calls and have not.
        Called on the host's periodic tick. Caller holds ``self._lock``."""
        for idx, cartridge in enumerate(self._cartridges):
            since = cartridge.draining_since
            if since is not None and now - since >= RETIRE_DRAIN_TIMEOUT_SECONDS:
                self._hosted_on_locked(idx, model.HostedEventExpired())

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

        # Send the initial RelayNotify so the engine learns about
        # pre-registered cartridges (possibly an empty roster) without
        # waiting for the first cap change.
        with self._lock:
            self._relay_writer = FrameWriter(relay_write)
            self._rebuild_capabilities(emit=True)

        def relay_reader_thread():
            error = None
            try:
                while (frame := relay_reader.read()) is not None:
                    self._deliver(("relay", frame))
            except Exception as e:
                error = e
            self._deliver(("relay_closed", error))

        threading.Thread(target=relay_reader_thread, daemon=True).start()

        next_stats = time.monotonic() + STATS_INTERVAL_SECONDS
        try:
            while True:
                try:
                    item = self._inbox.get(timeout=max(0.0, next_stats - time.monotonic()))
                except queue.Empty:
                    item = None
                if item is not None:
                    self._take(item)
                # Say again what is so with fresh stats, so the engine sees
                # current request counts and memory also when nothing else
                # changed. Only while a cartridge runs, keeping idle hosts quiet.
                now = time.monotonic()
                if now >= next_stats:
                    next_stats = now + STATS_INTERVAL_SECONDS
                    with self._lock:
                        self._expire_drains_locked(now)
                        if any(c.running for c in self._cartridges):
                            self._rebuild_capabilities(emit=True)
        except _HostEnded:
            return
        finally:
            self._end_all()

    def _take(self, item: tuple) -> None:
        """Take one item of the inbox."""
        kind, what = item
        if kind == "relay":
            self._handle_relay_frame(what, self._relay_writer)
        elif kind == "event":
            self._handle_event(what)
        elif kind == "roster":
            self._sync_roster(what)
        elif kind == "try_again":
            self._try_again(what)
        elif kind == "kill_cartridge":
            self._kill_cartridge_by_pid(what)
        elif what is not None:
            raise IoError(str(what))
        else:
            raise _HostEnded()

    def _handle_event(self, event: _CartridgeEvent) -> None:
        """Take an event of a cartridge. One of a process the cartridge no longer
        has is nobody's."""
        with self._lock:
            if event.started is not None:
                self._start_ended_locked(event.cartridge_idx, event.started)
                return
            if self._cartridges[event.cartridge_idx].generation != event.generation:
                return
        if event.stream_end is not None:
            self._handle_cartridge_death(event.cartridge_idx, event.generation, event.stream_end, self._relay_writer)
        else:
            self._handle_cartridge_frame(event.cartridge_idx, event.frame, self._relay_writer)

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
        process = self._cartridges[cartridge_idx].process
        if process is not None:
            process.writer_queue.put(Frame.policy(self._policy))

    def _called_locked(self, target: CartridgeAddress) -> Optional[int]:
        """The cartridge a call naming ``target`` is for: the attached one, which a
        refused or retired artifact of the same identity does not shut out; else
        one that is refused, else one that is retired, for what the call is told
        (:meth:`_ManagedCartridge.unusable`). Two artifacts of one identity are
        never both attached. ``None`` when the host holds none. Caller holds
        ``self._lock``."""
        named = [
            idx for idx, c in enumerate(self._cartridges)
            if c.installed_identity is not None and target.names(c.installed_identity)
        ]
        return min(
            named,
            key=lambda idx: (not self._cartridges[idx].attached, self._cartridges[idx].retired),
            default=None,
        )

    def _handle_relay_frame(self, frame: Frame, relay_writer: FrameWriter) -> None:
        """Route an incoming frame from the relay to its cartridge."""
        with self._lock:
            self._relay_writer = relay_writer
            if frame.frame_type == FrameType.REQ:
                self._handle_req_locked(frame)

            elif frame.frame_type in (
                FrameType.STREAM_START,
                FrameType.CHUNK,
                FrameType.STREAM_END,
                FrameType.END,
                FrameType.ERR,
                FrameType.CREDIT,
            ):
                # CREDIT rides the same continuation route as data frames: an
                # engine→cartridge grant targets the cartridge that is sending
                # the credited stream. Dropping it here silently would starve the
                # cartridge's credit gate and deadlock any response larger than
                # the initial window.
                direction = frame.credit_direction_value() if frame.frame_type == FrameType.CREDIT else None
                routed = self.route_continuation_frame(frame.routing_id, frame.id, frame.frame_type, direction)
                if routed is not None:
                    self._send_to_cartridge(routed[0], frame)

            elif frame.frame_type == FrameType.LOG:
                # LOG of a peer response, for the cartridge that made the peer
                # request. A best-effort side channel: one that crossed its
                # request's terminal is a benign straggler.
                idx = self.outgoing_rids.get(frame.id)
                if idx is None:
                    self._account_unrouted(frame.id, frame.frame_type)
                else:
                    self._send_to_cartridge(idx, frame)

            elif frame.frame_type == FrameType.CANCEL:
                self._cancel_locked(frame)

            elif frame.frame_type == FrameType.CLOSE_STREAM:
                # The tap-off (15.2 §Runs Stop): told to the cartridge that
                # handles the request, which closes the request's live inputs and
                # ends it itself, later. Never cascaded, and no routing state
                # changes. For a call kept for a start it is kept with the call.
                key = (frame.routing_id, frame.id)
                if key in self.incoming_rxids:
                    self.touch_incoming_rxid(key)
                    self._send_to_cartridge(self.incoming_rxids[key], frame)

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

    def _handle_req_locked(self, frame: Frame) -> None:
        """Take a call: delivered to the cartridge the switch names, kept while
        that starts, or answered with why not. Caller holds ``self._lock``."""
        cap_urn = frame.cap or ""

        def refuse(code: str, attribution: AttributionClass, message: str) -> None:
            self._send_err_locked(frame.id, frame.routing_id, code, attribution, message)
            # The call has ended: the rest of its frames are stragglers.
            self.note_released_rid(frame.id)

        # Nothing is routed before the host has a policy to give the cartridge
        # first (12.2 §Policy). The switch sends one before anything else, so
        # this is a peer that skipped it.
        if self._policy is None:
            refuse(
                "PROTOCOL_VIOLATION", AttributionClass.INTERNAL,
                f"request for '{cap_urn}' reached a host that has not been given a policy; "
                "the switch sends Policy before it routes anything",
            )
            return

        # The switch names the cartridge every call is addressed to, by its full
        # identity, the identity request included; the host delivers the call
        # there and chooses nothing of its own. A REQ naming none, or naming one
        # in words that are no address, did not come from a switch: it is
        # refused and routed nowhere.
        try:
            target, named = take_target_cartridge(frame)
            why = None if named else f"names no cartridge ('{TARGET_CARTRIDGE_META}')"
        except ValueError as e:
            target, why = None, str(e)
        if why is not None:
            refuse(
                "PROTOCOL_VIOLATION", AttributionClass.INTERNAL,
                f"request for '{cap_urn}' {why}: the switch addresses every call to its cartridge",
            )
            return

        idx = self._called_locked(target)
        if idx is None:
            # One the last roster refuses, and that was never taken up, is told
            # why as well.
            for record in self._refused:
                if target.names(record):
                    code, message = _refusal_said(record.attachment_error)
                    refuse(code, AttributionClass.ENVIRONMENT, message)
                    return
            refuse("CARTRIDGE_NOT_FOUND", AttributionClass.ENVIRONMENT, f"Cartridge '{target}' not found on this host")
            return
        called = self._cartridges[idx]
        if called.in_use and called.files_gone and not called.running:
            # It would have to be started, and its files are not there: the call is
            # not kept for the update, which is another cartridge.
            identity = called.installed_identity
            refuse(
                "CARTRIDGE_UNAVAILABLE", AttributionClass.ENVIRONMENT,
                f"{identity.id} {identity.version} is being replaced by an update. Try again in a moment.",
            )
            return
        act = self._hosted_on_locked(idx, model.HostedEventCall())
        if isinstance(act, model.HostedActRefuseCall):
            code, message = self._cartridges[idx].unusable()
            refuse(code, AttributionClass.ENVIRONMENT, message)
            return
        if isinstance(act, model.HostedActStart):
            self._begin_start_locked(idx)
        key = (frame.routing_id, frame.id)
        self.incoming_rxids[key] = idx
        self.touch_incoming_rxid(key)
        self.gc_routing_tables_if_needed()
        self._send_to_cartridge(idx, frame)

    def _handle_cartridge_frame(self, cartridge_idx: int, frame: Frame, relay_writer: FrameWriter) -> None:
        """Process a frame from a cartridge."""
        with self._lock:
            self._relay_writer = relay_writer
            cartridge = self._cartridges[cartridge_idx]
            if frame.frame_type == FrameType.HEARTBEAT:
                if cartridge.pending_heartbeats.pop(frame.id, None) is None:
                    # Cartridge-initiated heartbeat request — respond locally,
                    # don't forward.
                    self._send_to_cartridge(cartridge_idx, Frame.heartbeat(frame.id))
                    return
                # A response to our own probe: ingest the cartridge's
                # self-reported meta. The cumulative protocol drop counter (L8)
                # is the cartridge's running total — stored as-is, never merged
                # or maxed. Mirrors the reference heartbeat-response handling.
                if frame.meta:
                    drops_total = frame.meta.get("drops_total")
                    if isinstance(drops_total, int):
                        cartridge.protocol_drops_total = drops_total
                    # The pool-state map is MANDATORY on every heartbeat reply
                    # (see ``bifaci.pools``): a missing or malformed map is a
                    # protocol violation, never a default.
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

            elif frame.frame_type == FrameType.HELLO:
                # HELLO post-handshake — protocol violation, ignore
                return

            elif frame.frame_type in (FrameType.RELAY_NOTIFY, FrameType.RELAY_STATE, FrameType.POLICY):
                raise Protocol(
                    f"cartridge {cartridge_idx} sent {frame.frame_type.name} — cartridges must "
                    "never send relay frames or a policy"
                )

            elif frame.frame_type == FrameType.REQ:
                # A peer request of the cartridge; what answers it comes back by
                # its RID. It is a child of the call it was made for, and is
                # cancelled with it.
                self.outgoing_rids[frame.id] = cartridge_idx
                self.touch_outgoing_rid(frame.id)
                parent = _extract_parent_rid(frame.meta)
                for key, at in self.incoming_rxids.items():
                    if parent is not None and key[1] == parent and at == cartridge_idx:
                        self.incoming_to_peer_rids.setdefault(key, []).append(frame.id)
                        self.touch_incoming_to_peer_rids(key)
                        break
                self._note_seq(frame)
                self.gc_routing_tables_if_needed()
                self._write_relay(frame)

            else:
                # Everything else a cartridge says of a request, its CREDIT
                # grants included, goes out as it is. The end of an answer is
                # the call's.
                self._write_relay(frame)
                if not frame.frame_type.is_terminal():
                    if frame.is_flow_frame():
                        self._note_seq(frame)
                        self.gc_routing_tables_if_needed()
                else:
                    self._end_flow(frame)
                    self._call_ended_locked((frame.routing_id, frame.id))
                    self.record_response_terminal(frame.routing_id, frame.id)

    def _handle_cartridge_death(
        self,
        cartridge_idx: int,
        generation: int,
        stream_end: StreamEnd,
        relay_writer: FrameWriter,
    ) -> None:
        """A cartridge's process has ended on its own: its reader saw its output
        end as ``stream_end``. The host ends one itself without waiting to hear
        of it (:meth:`_lose_process_locked`)."""
        with self._lock:
            self._relay_writer = relay_writer
            cartridge = self._cartridges[cartridge_idx]
            if cartridge.generation != generation:
                return
            process = cartridge.process

            # How the process ended. One whose output ended on its own is given
            # time to exit, since a crash closes its output before it is
            # collected; one that wrote something that is not a frame is ended
            # now.
            popen = process.popen
            process_end: tuple
            if popen is None:
                process_end = ("no_process",)
            else:
                wait = EXIT_WAIT_LIMIT if stream_end.kind in ("closed", "broken") else 0.0
                try:
                    returncode = launch.collect(popen, wait)
                except subprocess.TimeoutExpired:
                    launch.end(popen)
                    popen.wait()
                    process_end = ("killed",)
                except OSError as error:
                    launch.end(popen)
                    popen.wait()
                    process_end = ("unknown", str(error))
                else:
                    process_end = ("exited", returncode)
            # The process has ended, so its stderr ends: what it wrote to the
            # last line is what the report quotes.
            reason = death_report(cartridge.path, stream_end, process_end)
            stderr_tail = process.last_stderr()
            if stderr_tail:
                reason = f"{reason} stderr:\n{stderr_tail}"

            self._hosted_on_locked(cartridge_idx, model.HostedEventDied())
            self._lose_process_locked(cartridge_idx)
            self._end_calls_locked(cartridge_idx, "CARTRIDGE_DIED", AttributionClass.ENVIRONMENT, reason)
            self._rebuild_capabilities(emit=True)

    def _send_to_cartridge(self, cartridge_idx: int, frame: Frame) -> None:
        """Give a frame to a cartridge, or keep it, in order, while the cartridge
        starts. One for a cartridge with no process has nobody left to read it:
        its calls were ended with the process."""
        cartridge = self._cartridges[cartridge_idx]
        if cartridge.starting:
            cartridge.kept.append(frame)
        elif cartridge.process is not None:
            cartridge.process.writer_queue.put(frame)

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
        ended = None
        while ended is None and not self._ended.is_set():
            frame = None
            try:
                frame = reader.read()
                if frame is None:
                    ended = StreamEnd.closed()
            except Exception as error:
                ended = StreamEnd.from_read_error(error)
            self._deliver(("event", _CartridgeEvent(cartridge_idx, generation, frame, ended)))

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

        A cartridge the host no longer holds is not announced: there is nothing
        to report. One that may not be used STAYS, with why, and carries no
        cap_groups, so it is never routable; the caps the host knows of it are
        named in ``declared_caps``. Those the host was never given to run are
        announced with the others, each time. Mirrors the reference
        ``build_installed_cartridge_identities``."""
        installed: List[dict] = []
        serving = Counter(self.incoming_rxids.values())
        calling = Counter(self.outgoing_rids.values())
        for idx, cartridge in enumerate(self._cartridges):
            if cartridge.retired:
                continue
            rec = cartridge.installed_identity
            if rec is None:
                continue
            popen = cartridge.process.popen if cartridge.process is not None else None
            stats = CartridgeRuntimeStats(
                pools=dict(cartridge.pool_states),
                running=cartridge.running,
                pid=popen.pid if popen is not None else None,
                active_request_count=serving[idx],
                peer_request_count=calling[idx],
                protocol_drops_total=cartridge.protocol_drops_total,
            )
            if cartridge.in_use:
                out = dataclasses.replace(rec, cap_groups=cartridge.cap_groups, runtime_stats=stats)
            else:
                out = dataclasses.replace(
                    rec, attachment_error=cartridge.refusal(), cap_groups=[], declared_caps=cartridge.cap_urns(),
                    runtime_stats=stats,
                )
            installed.append(_installed_cartridge_record_to_wire(out))
        for rec in self._refused:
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
        announcement = self._announcement_locked()
        payload = json.dumps(announcement).encode("utf-8")
        self._capabilities = payload if announcement["installed_cartridges"] else None

        if emit and self._relay_writer is not None:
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
            self._write_relay(notify)

    def _aggregate_limits(self) -> Limits:
        """Element-wise minimum over the negotiated limits of every running
        cartridge; defaults when none are running. This is what the host is
        actually able to honor across its fleet. Caller MUST hold
        ``self._lock``. Mirrors the reference ``aggregate_limits``."""
        limits = Limits.default()
        for cartridge in self._cartridges:
            if cartridge.process is None:
                continue
            negotiated = cartridge.process.limits
            limits.max_frame = min(limits.max_frame, negotiated.max_frame)
            limits.max_chunk = min(limits.max_chunk, negotiated.max_chunk)
            limits.max_reorder_buffer = min(
                limits.max_reorder_buffer, negotiated.max_reorder_buffer
            )
            limits.initial_credit = min(limits.initial_credit, negotiated.initial_credit)
        return limits

    def _end_all(self) -> None:
        """End every process and every start: run() has ended, and nobody is left
        to be told of their calls."""
        with self._lock:
            self._ended.set()
            self._relay_writer = None
            for cartridge in self._cartridges:
                if cartridge.start is not None:
                    cartridge.start.abandon()
                if cartridge.process is not None:
                    cartridge.process.discard()
                    cartridge.process = None
                cartridge.generation += 1
            # A start that ended just before is in the inbox.
            while True:
                try:
                    kind, what = self._inbox.get_nowait()
                except queue.Empty:
                    return
                if kind == "event" and what.started is not None and what.started.process is not None:
                    what.started.process.discard()

    def _kill_cartridge_by_pid(self, pid: int) -> None:
        with self._lock:
            for cartridge in self._cartridges:
                process = cartridge.process
                if process is not None and process.popen is not None and process.popen.pid == pid:
                    launch.end(process.popen)

    def _try_again(self, only: Optional[CartridgeAddress]) -> None:
        """Start the cartridges whose last start failed
        (:meth:`CartridgeProcessHandle.try_again`). It announces nothing: what each
        start comes to is announced when it ends."""
        with self._lock:
            for idx, cartridge in enumerate(self._cartridges):
                identity = cartridge.installed_identity
                if only is not None and (identity is None or not only.names(identity)):
                    continue
                if cartridge.files_gone:
                    # Its directory holds the files of another by now.
                    continue
                if isinstance(self._hosted_on_locked(idx, model.HostedEventAgain()), model.HostedActStart):
                    self._begin_start_locked(idx)

    def _sync_roster(self, roster: Roster) -> None:
        """Make what a look at the installed cartridges came to what this host
        holds, whole and in one step, and announce it once. An installed
        cartridge is the same one when its full identity, its directory and its
        bytes are: the same version with other bytes is another, which is started
        anew while the old one finishes its calls.

        A cartridge that may be used is attached, and keeps a process it has; one
        that was refused may be started again, unless its last start failed: that
        stays so, with why, until it is tried again
        (:meth:`CartridgeProcessHandle.try_again`). One that may not be used takes no
        new call and stops when its last has ended, a disabled one at once. One
        that is gone does the same and leaves the announcement. Only cartridges
        registered from a directory take part; attached connections do not."""
        for each in roster.refused:
            if each.record.attachment_error is None:
                raise ValueError(f"cartridge {CartridgeAddress.of(each.record)} is refused in the roster without why")
        usable = {(spec.address(), str(spec.version_dir)): spec for spec in roster.attached}
        refused = {(CartridgeAddress.of(each.record), each.version_dir): each.record for each in roster.refused}
        with self._lock:
            held, shown = set(), set()
            for idx, cartridge in enumerate(self._cartridges):
                if cartridge.installed_identity is None or cartridge.cartridge_dir is None:
                    continue
                key = CartridgeAddress.of(cartridge.installed_identity), cartridge.cartridge_dir
                spec = usable.get(key)
                if spec is not None:
                    held.add(key)
                    # How it is started is in its cartridge.json, which its
                    # identity leaves out: its next start is as it is installed
                    # now.
                    cartridge.path, cartridge.interpreter = spec.entry_point, spec.interpreter
                    cartridge.files_gone = spec.files_gone
                    if not cartridge.running:
                        cartridge.cap_groups = list(spec.cap_groups)
                    # One refused as a twin is attached again when its twin has
                    # gone (_refuse_twins_locked).
                    if not cartridge.attached and (cartridge.retired or not cartridge.twin):
                        cartridge.twin = False
                        cartridge.refused_for(None)
                        self._hosted_on_locked(idx, model.HostedEventAttach())
                elif key in refused:
                    shown.add(key)
                    error = refused[key].attachment_error
                    cartridge.twin = False
                    cartridge.refused_for(error)
                    self._hosted_on_locked(
                        idx, model.HostedEventRefuse(error.kind is CartridgeAttachmentErrorKind.DISABLED)
                    )
                elif not cartridge.retired:
                    self._hosted_on_locked(idx, model.HostedEventRetire())
            for key, spec in usable.items():
                if key not in held:
                    self._register_cartridge_dir_locked(spec)
            self._refused = [record for key, record in refused.items() if key not in shown]
            self._discovered = True
            self._refuse_twins_locked()
            self._rebuild_capabilities(emit=True)

    # --- routing tables ---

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

    def _note_seq(self, frame: Frame) -> None:
        """Record the sequence number a cartridge sent a flow's frame with."""
        flow = FlowKey.from_frame(frame)
        self.outgoing_max_seq[flow] = frame.seq
        self.routing_touch_seq += 1
        self.outgoing_max_seq_touched[flow] = self.routing_touch_seq

    def _end_flow(self, frame: Frame) -> int:
        """Forget the flow of ``frame``, and give the sequence number that would
        have come next on it."""
        flow = FlowKey.from_frame(frame)
        self.outgoing_max_seq_touched.pop(flow, None)
        return self.outgoing_max_seq.pop(flow, -1) + 1

    # --- v4 continuation-frame routing (PATH C) + terminal drain ---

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
                    self.remove_incoming_rxid(key)
                else:
                    self.incoming_body_done.add(key)
            else:
                # Peer response completed — clean up outgoing_rids.
                self._remove_outgoing_rid(rid)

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
            self.remove_incoming_rxid(key)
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
        self._incoming_ended.discard(key)
        self.incoming_to_peer_rids.pop(key, None)
        self.incoming_to_peer_rids_touched.pop(key, None)
        # A death/cancel sweep synthesizes the terminal for this request;
        # frames for it classify as benign stragglers, not routing anomalies.
        self.note_released_rid(key[1])

    def _remove_outgoing_rid(self, rid) -> None:
        """:meth:`remove_incoming_rxid` for a request a cartridge made."""
        self.outgoing_rids.pop(rid, None)
        self.outgoing_rids_touched.pop(rid, None)
        self.note_released_rid(rid)

    # --- garbage collector ---

    def gc_routing_tables_if_needed(self) -> None:
        """Run the GC on any table that has crossed its soft watermark.

        Each table is GC'd independently (their key sets don't overlap so
        there's no benefit to ganging them).
        """
        if len(self.incoming_rxids) >= self.ROUTING_TABLE_SOFT_WATERMARK:
            self._gc_routing_table(
                self.incoming_rxids, self.incoming_rxids_touched, evicting=self._evicting_incoming
            )
        if len(self.outgoing_rids) >= self.ROUTING_TABLE_SOFT_WATERMARK:
            self._gc_routing_table(self.outgoing_rids, self.outgoing_rids_touched)
        if len(self.incoming_to_peer_rids) >= self.ROUTING_TABLE_SOFT_WATERMARK:
            self._gc_routing_table(
                self.incoming_to_peer_rids, self.incoming_to_peer_rids_touched
            )
        if len(self.outgoing_max_seq) >= self.ROUTING_TABLE_SOFT_WATERMARK:
            self._gc_routing_table(self.outgoing_max_seq, self.outgoing_max_seq_touched)

    def _evicting_incoming(self, key) -> None:
        """A request the GC forgets is no longer counted as served."""
        self._call_ended_locked(key)
        self._incoming_ended.discard(key)
        self.incoming_body_done.discard(key)
        self.incoming_response_done.discard(key)

    def _gc_routing_table(self, primary: dict, touched: dict, evicting: Callable = lambda key: None) -> None:
        """Drop the oldest ``GC_EVICTION_FRACTION`` of ``primary`` (and its
        matching ``touched`` entries) by touch-sequence ascending.

        Keys missing from ``touched`` are treated as oldest (sequence 0) —
        evicting them is safer than letting them linger. ``evicting`` is told of
        each key while its entry is still there.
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
            evicting(key)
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
                evicting(key)
                primary.pop(key, None)
                touched.pop(key, None)
            self.routing_gc_evicted_total += extra_evict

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
    completed HELLO + identity verification by the time this is called; its identity is sourced from the manifest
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
    )


class IncompatibleManifest(ValueError):
    """A manifest that parses, and that this host cannot route by: it declares no
    identity capability, or a cap definition that breaks a rule."""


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
        raise IncompatibleManifest(f"Manifest missing required CAP_IDENTITY ({CAP_IDENTITY})")

    # The definitions the host is about to route by are held to the rules
    # here, not taken on the cartridge's word.
    from capdag.cap.definition import Cap
    from capdag.cap.validation import ValidationError, validate_cap_definition

    for group in cap_groups:
        for declared in group.get("caps", []):
            try:
                validate_cap_definition(Cap.from_dict(declared))
            except (ValidationError, ValueError, KeyError, TypeError) as error:
                raise IncompatibleManifest(
                    f"Cartridge manifest declares an invalid cap definition: {error}"
                ) from error

    return cap_groups
