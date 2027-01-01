"""RelaySwitch — Cap-aware routing multiplexer for multiple RelayMasters.

RelaySwitch sits above multiple RelayMasters and provides deterministic
request routing based on cap URN matching. It plays the same role for RelayMasters
that CartridgeHost plays for cartridges.

## Architecture

```text
┌─────────────────────────────┐
│   Test Engine / API Client  │
└──────────────┬──────────────┘
               │
┌──────────────▼──────────────┐
│       RelaySwitch            │
│  • Aggregates capabilities   │
│  • Routes REQ by cap URN     │
│  • Routes frames by req_id   │
│  • Tracks peer requests      │
└─┬───┬───┬───┬───────────────┘
  │   │   │   │
  ▼   ▼   ▼   ▼
 RM  RM  RM  RM   (RelayMasters)
```

No fallbacks. No heuristics. No special cases. Just deterministic frame routing
based on URN matching and request ID tracking.
"""

import json
import logging
import threading
import queue
from typing import Any, Callable, Optional, List, Set, Tuple, Dict
from dataclasses import dataclass, field

from capdag.bifaci.frame import (
    AttributionClass, CancelReason,
    FlowKey, Frame, FrameType, Limits, MessageId, DropReason, SeqAssigner,
    DEFAULT_MAX_FRAME, DEFAULT_MAX_CHUNK, DEFAULT_MAX_REORDER_BUFFER,
)
from capdag.bifaci.io import FrameReader, FrameWriter, HandshakeError, identity_probe_frames
from capdag.bifaci.io import ProtocolError as FrameProtocolError
from capdag.bifaci.request_state import (
    AdmissionController,
    AdmissionError,
    AdmissionKey,
    Disposition,
    PoolKey,
    FrameDirection,
    RequestState,
    RequestStateError,
    RequestTable,
    RequestTableSnapshot,
    RoutingEntry,
    TerminalKind,
    TerminatedSummary,
)
from capdag.bifaci.stats import (
    DropCounters,
    DropSnapshot,
    HostProtocolStats,
    StragglerCounters,
    StragglerSnapshot,
)
from capdag.bifaci.cartridge_address import (
    CartridgeAddress,
    TARGET_CARTRIDGE_META,
)
from capdag import _formal as model
from capdag.bifaci.host_view import HostClock, HostQuestion, HostState, timer
from capdag.standard.caps import CAP_IDENTITY
from capdag.urn.cap_urn import CapUrn

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _RouteEntry:
    """One cap of one attached cartridge in the switch's cap table: the cap,
    the master that reaches the cartridge, and the cartridge's identity."""
    cap: CapUrn
    master_idx: int
    cartridge: CartridgeAddress


@dataclass(frozen=True)
class Route:
    """Where a call goes: the cartridge chosen for it, the cap of that
    cartridge that serves it, and the master that reaches the cartridge."""
    master_idx: int
    cap: str
    cartridge: CartridgeAddress


# =============================================================================
# ERROR TYPES
# =============================================================================

class RelaySwitchError(Exception):
    """Base error for RelaySwitch"""
    pass


class NoHandlerError(RelaySwitchError):
    """No master found for capability"""
    def __init__(self, cap_urn: str):
        super().__init__(f"No handler for cap: {cap_urn}")
        self.cap_urn = cap_urn


class InvalidRequestError(RelaySwitchError):
    """A request, or the cap it prefers, names no cap URN: the request is
    malformed, never one that nothing serves."""
    pass


def _request_cap(text: str) -> CapUrn:
    """The cap a request names, parsed where the request arrives: text that
    is no cap URN is a malformed request, never one that nothing serves."""
    try:
        return CapUrn.from_string(text)
    except Exception as e:
        raise InvalidRequestError(f"'{text}' is no cap URN: {e}") from e


def _preferred_cap(text: Optional[str]) -> Optional[CapUrn]:
    """The cap a request prefers, parsed as :func:`_request_cap` parses its
    cap; ``None`` when it prefers none."""
    if text is None:
        return None
    try:
        return CapUrn.from_string(text)
    except Exception as e:
        raise InvalidRequestError(f"the preferred cap '{text}' is no cap URN: {e}") from e


class UnknownRequestError(RelaySwitchError):
    """Unknown request ID"""
    def __init__(self, request_id: str):
        super().__init__(f"Unknown request ID: {request_id}")
        self.request_id = request_id


class ProtocolError(RelaySwitchError):
    """Protocol violation"""
    pass


class AllMastersUnhealthyError(RelaySwitchError):
    """All masters are unhealthy"""
    def __init__(self):
        super().__init__("All relay masters are unhealthy")


class CartridgeUnavailableError(RelaySwitchError):
    """The cartridge that would serve this request left its host's inventory
    and did not come back within the admission grace window.

    Distinct from ProtocolError because nothing violated the protocol — the
    deployment changed under a valid request, which is an ``environment``
    failure, not an engine defect (docs/failure-taxonomy.md)."""


# =============================================================================
# CARTRIDGE ATTACHMENT ERRORS
# =============================================================================

from enum import Enum


class CartridgeAttachmentErrorKind(str, Enum):
    """Kinds of attachment failure for a cartridge. Matches the
    ``CartridgeAttachmentErrorKind`` enum defined in ``cartridge.proto``;
    this enum is the authoritative, language-neutral domain definition.
    The value is the snake_case wire form."""

    #: Manifest parsed but violates the cartridge schema (missing required
    #: CAP_IDENTITY, min_app_version not met, old-format cap_groups, ...).
    INCOMPATIBLE = "incompatible"
    #: cartridge.json or HELLO manifest failed to parse as JSON, or lacked
    #: required top-level fields.
    MANIFEST_INVALID = "manifest_invalid"
    #: HELLO handshake did not complete (timeout, bad frame sequence, I/O).
    HANDSHAKE_FAILED = "handshake_failed"
    #: CAP_IDENTITY echo protocol check failed.
    IDENTITY_REJECTED = "identity_rejected"
    #: Entry point binary missing or not executable.
    ENTRY_POINT_MISSING = "entry_point_missing"
    #: Cartridge repeatedly crashed the host during discovery; quarantined.
    QUARANTINED = "quarantined"
    #: On-disk install context disagrees with the cartridge.json the
    #: cartridge declares — slug folder mismatch, channel folder mismatch,
    #: or name/version directory mismatch. Structurally well-formed but
    #: cannot be trusted because its placement does not match what it
    #: claims to be. Distinct from QUARANTINED and MANIFEST_INVALID.
    #: Recovery is "reinstall".
    #:
    #: This was BAD_INSTALLATION and meant two unrelated things: this one,
    #: and "the registry does not list this version" — now NOT_LISTED. One
    #: kind covering two situations with different remedies cannot state
    #: either of them.
    MISPLACED = "misplaced"
    #: The cartridge's registry verified, and does not list this
    #: (channel, id, version): the artefact says it came from somewhere that
    #: has never heard of it. Distinct from REGISTRY_UNVERIFIED, where the
    #: registry's answer could not be obtained or could not be trusted —
    #: there we do not know, here we do. Recovery is "wait for the publish,
    #: or rebuild as dev".
    NOT_LISTED = "not_listed"
    #: Operator explicitly disabled this cartridge through the host UI.
    DISABLED = "disabled"
    #: The cartridge declares a non-null registry_url and that registry's
    #: verdict does not permit attaching (RegistryVerdictState.permits_attachment),
    #: so its provenance claim is unconfirmed and it is held back. WHY belongs to the REGISTRY, not the cartridge:
    #: a RegistryVerdict is one fact per registry URL, shared by every
    #: cartridge from it, and consumers join on registry_url to state it
    #: once. The kind this replaces carried its own reason, called itself
    #: REGISTRY_UNREACHABLE, and so reported a signature the build could not
    #: read as a network outage with "check your connection" as the remedy.
    REGISTRY_UNVERIFIED = "registry_unverified"
    #: The cartridge was built against a different fabric registry manifest
    #: version than this engine is pinned to.
    FABRIC_MANIFEST_VERSION_MISMATCH = "fabric_manifest_version_mismatch"
    #: Another artifact of this cartridge's full identity (registry, channel,
    #: id, version and directory SHA-256) is on the same host. A call is
    #: addressed to a cartridge by its identity, so the two cannot be
    #: addressed apart and the host attaches neither: each carries this
    #: error, naming the identity and where both are.
    DUPLICATE = "duplicate"


@dataclass
class CartridgeAttachmentError:
    """Structured per-cartridge attachment failure."""

    kind: CartridgeAttachmentErrorKind
    message: str
    #: Unix timestamp seconds when the failure was first detected.
    detected_at_unix_seconds: int = 0


# =============================================================================
# DATA STRUCTURES
# =============================================================================

@dataclass
class SocketPair:
    """Socket pair for master connection.

    ``id`` is the stable identity of the cardinality slot this socket
    fills. The relay's ``add_master`` reattach-by-id contract uses it
    on subsequent reconnects to find the slot to reattach to —
    preserving slot indices across the death-and-reconnect cycle.
    Re-adding the same id while the slot is still connected is a
    wiring bug and is rejected.
    """
    id: str
    read: object  # file-like object for reading
    write: object  # file-like object for writing


@dataclass
class CartridgeRuntimeStats:
    """Live runtime statistics from the owning host. Mirrors the reference
    ``CartridgeRuntimeStats``. Absent (``None``) for cartridges that are not
    yet running (e.g. dir-registered, spawn-on-demand)."""

    #: The cartridge's full concurrency-pool state map (``bifaci.pools``):
    #: declared/configured/available/active/queued per pool — singleton
    #: pools keyed by cap URN, declared shared pools, and ``all``. This IS
    #: the capacity surface; there is no scalar.
    pools: Dict[str, Any] = field(default_factory=dict)
    running: bool = False
    pid: Optional[int] = None
    active_request_count: int = 0
    peer_request_count: int = 0
    memory_footprint_mb: int = 0
    memory_rss_mb: int = 0
    last_heartbeat_unix_seconds: Optional[int] = None
    restart_count: int = 0
    #: Cumulative protocol drop count self-reported by the cartridge as
    #: ``drops_total`` in heartbeat response meta (writer-gate post-terminal
    #: drops, closed-channel sends, …). ``None`` until the first heartbeat
    #: round-trip carries the counter — never a fabricated zero. Mirrors the
    #: reference ``CartridgeRuntimeStats.protocol_drops_total`` (L8).
    protocol_drops_total: Optional[int] = None


@dataclass
class InstalledCartridgeRecord:
    """Identity of an installed cartridge.

    `(registry_url, channel, id, version)` is the install's full
    identity. Each ``(registry, channel)`` is an independent
    namespace; installs of the same id+version from different
    registries × channels coexist on disk under different top-level
    slug folders.

    ``registry_url`` is ``Optional[str]``: ``None`` ⇔ dev install
    (cartridge built locally without ``MFR_CARTRIDGE_REGISTRY_URL``); non-None
    ⇔ verbatim URL the cartridge was published from. Compared
    byte-wise; never normalized.

    ``cap_groups`` carries the cartridge's manifest cap_groups so the
    engine can register content-inspection adapters per cartridge. The
    flat cap-urn snapshot is computed from these groups, never stored
    alongside them on the wire.

    ``attachment_error`` is why this cartridge may not be used, and absent
    when it is attached and may be called. Held back, for want of its
    registry's answer, is the kind ``registry_unverified``; every other kind is
    a refusal. Such a record carries no ``cap_groups``; ``declared_caps`` are
    the caps its host knows it declares, as URNs, which name the cartridge that
    would have served and route nothing. An attached one carries no
    ``declared_caps``. ``runtime_stats`` carries live host-side stats. These
    mirror the reference ``InstalledCartridgeRecord`` wire shape.
    """
    registry_url: Optional[str]
    id: str
    channel: str
    version: str
    sha256: str
    cap_groups: List[Any] = field(default_factory=list)
    attachment_error: Optional[CartridgeAttachmentError] = None
    runtime_stats: Optional[CartridgeRuntimeStats] = None
    declared_caps: List[str] = field(default_factory=list)

    def cap_urns(self) -> List[str]:
        """Flat de-duplicated cap-URN view across this cartridge's
        groups, preserving first-seen order. Each URN is parsed and
        re-serialized so the returned strings are in canonical form
        regardless of how the cartridge authored them on the wire.
        Canonical form is what `find_master_for_cap` matches against
        — without this, two-equal-but-differently-spelled URNs route
        independently and dispatch silently misses the candidate."""
        seen = set()
        out: List[str] = []
        for group in self.cap_groups:
            caps = group.get("caps", []) if isinstance(group, dict) else []
            for cap in caps:
                raw = cap.get("urn", "") if isinstance(cap, dict) else ""
                if not raw:
                    continue
                # Canonicalize via parse + re-serialize. Failure here
                # means the cartridge advertised an invalid URN —
                # surface it loudly rather than silently passing the
                # raw string through.
                try:
                    canonical = CapUrn.from_string(raw).to_string()
                except Exception:
                    raise ProtocolError(
                        f"installed_cartridges entry advertises invalid cap URN: {raw!r}"
                    )
                if canonical in seen:
                    continue
                seen.add(canonical)
                out.append(canonical)
        return out


@dataclass
class MasterFrame:
    """Frame received from a master"""
    master_idx: int
    frame: Optional[Frame]
    error: Optional[Exception]
    #: The connection of the slot it came on.
    connection: int


@dataclass
class RelaySwitchProtocolStats:
    """The switch's protocol observability snapshot (L8): live request state,
    recent terminations, and per-reason drop counters. Field names are the
    mirror contract. Mirrors the reference ``RelaySwitchProtocolStats``.

    ``hosts`` is per-master host protocol stats (drops, routing-table sizes,
    GC totals), keyed by master id, as reported in each host's latest
    RelayNotify. A master that has not yet advertised host stats is absent
    — never a zeroed placeholder.
    """
    requests: RequestTableSnapshot
    drops: DropSnapshot
    # Benign post-terminal stragglers — the expected teardown crossing,
    # counted per frame type. Separate from drops: nothing went wrong.
    stragglers: StragglerSnapshot = field(default_factory=StragglerSnapshot)
    hosts: Dict[str, "HostProtocolStats"] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "requests": self.requests.to_dict(),
            "drops": self.drops.to_dict(),
            "stragglers": self.stragglers.to_dict(),
            "hosts": {k: v.to_dict() for k, v in self.hosts.items()},
        }


def _extract_parent_rid(meta: Optional[Dict[str, Any]]) -> Optional[MessageId]:
    """Extract the ``parent_rid`` cancel-cascade marker from a REQ's meta, if
    present. The value is CBOR-decoded already: 16-byte ``bytes``/``bytearray``
    for a UUID rid, or ``int`` for a Uint rid. Any other shape (or absence) is
    "no parent" — never an error, since most REQs are not peer calls."""
    if not meta:
        return None
    raw = meta.get("parent_rid")
    if isinstance(raw, (bytes, bytearray)) and len(raw) == 16:
        return MessageId(bytes(raw))
    if isinstance(raw, int):
        return MessageId(raw)
    return None


# =============================================================================
# RELAY SWITCH
# =============================================================================

class RelaySwitch:
    """Cap-aware routing multiplexer for multiple RelayMasters.

    Routes requests based on cap URN matching and tracks bidirectional request/response flows.
    """

    def __init__(self, sockets: List[SocketPair], policy, clock: HostClock = HostClock()):
        """Create a RelaySwitch from socket pairs.

        Each ``SocketPair`` carries an ``id`` that is the stable
        identity of its cardinality slot. ``add_master`` uses the id
        to reattach a reconnecting host to the same slot index —
        preserving the routing entries keyed by index. Duplicate
        ids in the constructor list are a wiring bug and surface as
        a hard ``ProtocolError`` (without this guard the first
        reconnect would reattach to whichever slot is found first
        by the linear scan, leaving the other never ready
        forever — the exact bug class this contract closes).

        Every host joins with the first RelayNotify it sends; joining waits
        for no answer of its cartridges. A host's caps are routed once it has
        answered (``subscribe_capabilities`` tells when).

        Args:
            sockets: List of socket pairs (one per master). Each
                pair's ``id`` must be unique within the list.
            policy: What the cartridges behind the switch may do (12.2
                §Policy): sent to each master before anything else, so no
                master is ever connected without one.
            clock: The times the switch asks its hosts by.

        Raises:
            RelaySwitchError: If construction fails (including
                duplicate ids).
        """
        if not sockets:
            raise ProtocolError("RelaySwitch requires at least one master")

        # Reject duplicate ids up front.
        seen_ids = set()
        for sp in sockets:
            if sp.id in seen_ids:
                raise ProtocolError(
                    f"RelaySwitch.__init__: duplicate master id {sp.id!r} in cardinality list — "
                    f"each slot must have a unique stable id"
                )
            seen_ids.add(sp.id)

        self._masters: List[_MasterConnection] = []
        # One entry per cap of every attached cartridge of every ready
        # host, in attach order: the cartridges a call can be routed to.
        self._cap_table: List[_RouteEntry] = []
        # Unified per-request state (L7): routing, origin, peer markers,
        # cancel-cascade children, external response channel, per-stream flow
        # stats, and the rid→xid index — one entry, one registration, one
        # termination. Replaces the smeared routing/peer/parent maps. Guarded
        # by `self._lock` (the table itself is unsynchronized, mirroring the
        # reference `RwLock<RequestTable>`).
        self._requests: RequestTable = RequestTable()
        # Switch-side pool-chain admission (see ``bifaci.pools``): a
        # dispatch is held against its cap's whole pool chain; a bounded
        # pool limits how many requests the switch dispatches through it at
        # a time. Mirrors the reference RelaySwitch.admission.
        self._admission: AdmissionController = AdmissionController()
        # Dropped-frame accounting (L8): unroutable/post-terminal frames are
        # counted drops, never silent losses and never protocol errors.
        self._drops: DropCounters = DropCounters()
        # Benign post-terminal stragglers — the expected teardown race,
        # counted per frame type, never drops (nothing went wrong).
        self._stragglers: StragglerCounters = StragglerCounters()
        self._aggregate_capabilities: bytes = b""
        self._aggregate_installed_cartridges: List[InstalledCartridgeRecord] = []
        self._negotiated_limits: Limits = Limits.default()
        self._lock = threading.Lock()
        # Serialises ``add_master`` calls so the master_idx reservation
        # for an append is race-free, and so the reattach branch sees a
        # stable ``self._masters`` snapshot across the I/O.
        self._add_master_lock = threading.Lock()
        # What the engine allows the cartridges behind this switch to do
        # (12.2 §Policy). Guarded by _add_master_lock.
        self._policy = policy
        self._clock = clock

        # Channel for reader threads to send frames
        self._frame_queue: queue.Queue = queue.Queue()

        # Routable-capability watch (the union of the ready hosts' cap URNs). This
        # is the engine-readiness signal: a cap appears here only once its
        # host is ready. Initialised to the empty
        # JSON array so a subscriber that arrives before the first rebuild
        # still gets a well-formed snapshot.
        self._routable_caps_bytes: bytes = json.dumps([]).encode("utf-8")
        self._capabilities_watch = _CapabilityWatch(self._routable_caps_bytes)

        self._xid_counter: int = 0
        # Background-pump bookkeeping (the pump drains master frames; started on
        # demand via ``start_background_pump``).
        self._pump_started = False
        self._pump_stop = False

        # Every host's opening is read, and its policy sent, before any is
        # joined: a host that cannot open ends the construction with nothing
        # started.
        openings = [
            self._open_host(sock_pair, f"master {idx}") for idx, sock_pair in enumerate(sockets)
        ]
        with self._lock:
            for sock_pair, opening in zip(sockets, openings):
                self._masters.append(_MasterConnection(id=sock_pair.id))
                self._join_host_locked(len(self._masters) - 1, opening)

    def _open_host(self, sock_pair: SocketPair, who: str) -> "_Opening":
        """Read what a host opens its connection with, and send it the policy:
        that goes first, before a question or anything routed, and the host
        gives it to each cartridge it connects."""
        reader = FrameReader(sock_pair.read)
        writer = FrameWriter(sock_pair.write)
        frame = reader.read()
        if frame is None or frame.frame_type != FrameType.RELAY_NOTIFY:
            raise ProtocolError(f"{who}: Expected RelayNotify during handshake")
        manifest, limits = _read_relay_notify(frame, who)
        writer.write(Frame.policy(self._policy))
        return _Opening(reader, writer, manifest, limits)

    def _join_host_locked(self, master_idx: int, opening: "_Opening") -> None:
        """Join an opened host in its slot: what it announced is taken, and its
        reader started. One whose announcement cannot be read joins too, not
        ready, with why. Caller holds ``self._lock``."""
        slot = self._masters[master_idx]
        slot.connection += 1
        slot.socket_writer = _MasterWriter(opening.writer)
        slot.detached = False
        try:
            self._host_announced_locked(master_idx, opening.manifest, opening.limits)
        except ProtocolError as why:
            self._host_malformed_locked(master_idx, str(why))
            logger.error("[RelaySwitch] host '%s' joined and is not ready: %s", slot.id, why)
        # It waits for the lock this call holds before it takes its first frame.
        slot.reader_handle = threading.Thread(
            target=self._reader_loop, args=(master_idx, slot.connection, opening.reader), daemon=True
        )
        slot.reader_handle.start()

    def policy(self):
        """The policy in force (12.2 §Policy)."""
        with self._add_master_lock:
            return self._policy

    def set_policy(self, policy) -> None:
        """Replace the policy and send it to every attached master, whose
        hosts pass it to their cartridges (12.2 §Policy). Setting the policy
        in force sends nothing. A master that is not attached is given the
        current policy when it attaches; a send that fails is raised, naming
        the masters it failed on."""
        with self._add_master_lock:
            if self._policy == policy:
                return
            self._policy = policy
            failures = []
            with self._lock:
                for idx, master in enumerate(self._masters):
                    if master.detached:
                        continue
                    try:
                        master.socket_writer.write(Frame.policy(policy))
                    except Exception as e:
                        failures.append(f"master {idx}: {e}")
            if failures:
                raise ProtocolError(
                    f"the policy '{policy.network.as_str()}' did not reach every master: {'; '.join(failures)}"
                )

    def add_master(self, sock_pair: SocketPair) -> int:
        """Attach a (re)connecting host to a slot.

        ``sock_pair.id`` is the stable identity of the cardinality
        slot:

        - **Existing slot whose connection is gone** → reattach in place
          at the existing slot index. The dead master's reader
          thread has already exited on EOF; the new connection
          installs a fresh writer / reader thread. ``request_routing`` and
          ``cap_table`` entries keyed by ``master_idx`` stay coherent because
          the index does not change.

        - **Existing slot, connected** → caller bug
          (the same master must not be added twice). Surface as a
          ``ProtocolError`` so the wiring mistake is fixed
          instead of silently growing zombie slots.

        - **No existing slot with that id** → append a fresh slot
          at ``len(self._masters)``. The reader thread is spawned
          with that index baked in.

        Joining waits for no answer: the host's caps are routed once it has
        answered. Returns the slot index (stable across reattach).
        """
        with self._add_master_lock:
            # Existing-slot lookup under the lock so the linear scan
            # observes a stable ``self._masters``.
            existing_idx: Optional[int] = None
            with self._lock:
                for idx, master in enumerate(self._masters):
                    if master.id == sock_pair.id:
                        # Attachment is decided by the SOCKET, never by
                        # whether the host is ready: one that has not answered
                        # yet is attached, and reattaching over it would strand
                        # the host on the other end.
                        if not master.detached:
                            state = "ready" if master.ready() else "connected but not ready"
                            raise ProtocolError(
                                f"add_master: id {sock_pair.id!r} is already attached to a "
                                f"{state} slot at index {idx} — cardinality violation "
                                f"(each id may only be attached once at a time)"
                            )
                        existing_idx = idx
                        break

            # Reserve the slot index. For the append case this is
            # the current length under ``_add_master_lock``; for
            # reattach it is the existing slot index. The reader
            # thread captures this value so per-frame routing
            # always carries the right index.
            with self._lock:
                master_idx = existing_idx if existing_idx is not None else len(self._masters)

            # set_policy holds _add_master_lock, which this call holds, so the
            # policy sent here is the one in force.
            opening = self._open_host(sock_pair, f"master {master_idx}")
            with self._lock:
                if existing_idx is None:
                    # Append. The captured ``master_idx`` MUST equal
                    # the new length; if not, a concurrent appender
                    # bypassed ``_add_master_lock``, which is a
                    # protocol violation.
                    if len(self._masters) != master_idx:
                        raise ProtocolError(
                            f"add_master: append-index race for id {sock_pair.id!r}: "
                            f"reserved {master_idx} but len(masters) is now {len(self._masters)} "
                            f"(a concurrent caller bypassed _add_master_lock)"
                        )
                    self._masters.append(_MasterConnection(id=sock_pair.id))
                else:
                    slot = self._masters[master_idx]
                    if slot.id != sock_pair.id:
                        raise ProtocolError(
                            f"add_master: reattach-id mismatch at index {master_idx}: "
                            f"expected {sock_pair.id!r} but found {slot.id!r}"
                        )
                    # The end of the former connection may still wait to be
                    # read: what it left is ended before the new one begins.
                    self._master_died_locked(master_idx, None)
                self._join_host_locked(master_idx, opening)
            return master_idx

    def slot_accepts_attach(self, master_id: str) -> bool:
        """Whether ``add_master(id)`` is legitimate RIGHT NOW: no slot
        carries this id, or the slot's connection is gone (its reader
        thread exited, or a death was declared). A host that reconnects
        on every control-plane event must ask this BEFORE dialling —
        ``add_master`` can only learn the answer after consuming a fresh
        socket, and a socket dialled into an attached slot is a duplicate
        connection the host side has to refuse. A slot whose host has not
        answered yet, with its socket open, is still attached. Mirrors the reference ``slot_accepts_attach``."""
        with self._lock:
            for master in self._masters:
                if master.id == master_id:
                    return master.detached
            return True

    def _reader_loop(self, master_idx: int, connection: int, reader: FrameReader):
        """Reader thread of one connection of a master: every frame goes to the
        frame queue, and the first error or the end of the stream ends it. The
        slot is detached the moment its socket is gone, whenever the queue gets
        to it.

        What the host announces, and its answers to the switch's questions, are
        taken here, in the order the host sent them: whether a host is ready
        waits for nobody to drain the queue. An announcement is handed on for
        who watches."""
        while True:
            try:
                frame = reader.read()
                error = None
            except Exception as e:
                frame, error = None, e
            if frame is None:
                with self._lock:
                    master = self._masters[master_idx]
                    if master.connection == connection:
                        master.detached = True
                        self._forget_host_locked(master_idx)
                        self._rebuild_routing_locked()
                self._frame_queue.put(MasterFrame(master_idx, None, error, connection))
                return
            with self._lock:
                if self._masters[master_idx].connection != connection:
                    return
                if self._take_host_frame_locked(master_idx, frame):
                    continue
            self._frame_queue.put(MasterFrame(master_idx, frame, None, connection))

    # -- Hosts: what each announces, and whether it answers (host_view) --

    def _take_host_frame_locked(self, master_idx: int, frame: Frame) -> bool:
        """Apply a frame by which a host speaks for itself: what it announces,
        and its answer to a question. Returns whether that was all there is to
        it: an announcement that could be read is also handed on, for who
        watches. Caller holds ``self._lock``."""
        if frame.frame_type == FrameType.RELAY_NOTIFY:
            try:
                manifest, limits = _read_relay_notify(frame, f"master {master_idx}")
                self._host_announced_locked(master_idx, manifest, limits)
            except ProtocolError as why:
                self._host_malformed_locked(master_idx, str(why))
                logger.error("[RelaySwitch] host '%s' is not ready: %s", self._masters[master_idx].id, why)
                return True
            return False
        question = self._question_of_locked(frame)
        if question is None:
            return False
        self._requests.record_frame(question.key, FrameDirection.INBOUND, frame)
        self._question_frame_locked(question, frame)
        return True

    def _host_announced_locked(self, master_idx: int, manifest: bytes, limits: Limits) -> None:
        """Take what a host announces, whole: it replaces what the host
        announced before. ``ProtocolError`` says why one cannot be read, and
        nothing is changed then (:meth:`_host_malformed_locked`). Caller holds ``self._lock``."""
        master = self._masters[master_idx]
        try:
            said = _parse_relay_notify_payload(manifest)
            capacities = self._master_admission(master_idx, said.installed_cartridges)
        except ProtocolError as why:
            raise ProtocolError(f"master '{master.id}' {why}") from why
        master.installed_cartridges = said.installed_cartridges
        master.discovered = said.discovered
        master.host_protocol_stats = said.host_protocol_stats
        master.limits = limits
        self._configure_master_admission_locked(master_idx, capacities)
        attached = [
            str(CartridgeAddress.of(record))
            for record in master.installed_cartridges
            if record.attachment_error is None
        ]
        # What was said of a cartridge the host no longer attaches is forgotten
        # with its question.
        master.host.malformed = ""
        master.host.no_answers = {
            cartridge: why for cartridge, why in master.host.no_answers.items() if cartridge in attached
        }
        self._host_viewed_locked(master_idx, model.host_announced(master.host.view, attached))

    def _host_malformed_locked(self, master_idx: int, why: str) -> None:
        """Take an announcement that could not be read, for ``why``: its host's
        cartridges stay in the inventory and none is routed to, until it
        announces again. Caller holds ``self._lock``."""
        host = self._masters[master_idx].host
        host.malformed = why
        host.no_answers = {}
        self._host_viewed_locked(master_idx, model.HostStep(model.host_malformed(host.view), None))

    def _host_viewed_locked(self, master_idx: int, step: "model.HostStep") -> None:
        """Carry out a step of the model on a host: questions it no longer waits
        for are dropped, the one it asks is sent, the clock is set, and what is
        routed follows. Caller holds ``self._lock``."""
        master = self._masters[master_idx]
        host = master.host
        was_silent = model.host_silent(host.view)
        asked = False
        while True:
            host.view = step.view
            waiting = {question.cartridge for question in step.view.asked if question.opened}
            for cartridge, question in list(host.questions.items()):
                if cartridge not in waiting:
                    self._close_question_locked(question)
            if step.ask is None:
                break
            asked = True
            try:
                self._ask_host_locked(master_idx, step.ask)
                break
            except (ProtocolError, OSError, ValueError) as e:
                host.no_answers[step.ask] = f"the identity request could not be sent: {e}"
                step = model.host_answered(host.view, step.ask, False)
        if host.view.heard:
            host.no_answers = {}
        # The clock runs while there is one to ask, also, where the host attaches
        # nothing for now, until what it was asked before is cleared; and begins
        # anew when one was just asked, or when the last of them gave no answer.
        waits = not master.detached and not host.view.unreadable and (not master.ready() or bool(host.view.asked))
        if host.tick is not None and (not waits or asked or (not was_silent and model.host_silent(host.view))):
            host.tick.cancel()
            host.tick = None
        if waits and host.tick is None:
            self._set_host_tick_locked(master_idx)
        self._rebuild_routing_locked()

    def _set_host_tick_locked(self, master_idx: int) -> None:
        host = self._masters[master_idx].host

        def passed() -> None:
            with self._lock:
                if self._masters[master_idx].host is not host or host.tick is not ticking:
                    return
                host.tick = None
                self._host_tick_locked(master_idx)

        ticking = host.tick = timer(self._clock.ask_next, passed)

    def _host_tick_locked(self, master_idx: int) -> None:
        """Time has passed without an answer. Caller holds ``self._lock``."""
        self._host_viewed_locked(master_idx, model.host_tick(self._masters[master_idx].host.view))

    def _ask_host_locked(self, master_idx: int, cartridge: str) -> None:
        """Ask a host whether it answers, by calling the identity capability of
        ``cartridge``, one it attaches. The request is registered in the request
        table as any other (L7), carrying its question, so what comes back is
        routed by the one table. Caller holds ``self._lock``."""
        master = self._masters[master_idx]
        target = next(
            (
                address
                for address in map(CartridgeAddress.of, master.installed_cartridges)
                if str(address) == cartridge
            ),
            None,
        )
        if target is None:
            raise RuntimeError(f"BUG: host '{master.id}' is asked through {cartridge}, which it does not hold")
        question = HostQuestion(master_idx, target, (self._next_xid_locked(), MessageId.new_uuid()))
        xid, rid = question.key
        state = RequestState(
            routing=RoutingEntry(source_master_idx=None, destination_master_idx=master_idx),
            origin=None,
            external_channel=None,
            is_peer=False,
            initial_credit=self._master_initial_credit_locked(master_idx),
        ).with_cap_urn(CAP_IDENTITY)
        state.host_question = question
        try:
            self._requests.register(question.key, state)
        except RequestStateError as e:
            raise ProtocolError(str(e)) from e
        master.host.questions[cartridge] = question
        frames = identity_probe_frames(rid, xid)
        target.stamp(frames[0])
        for frame in frames:
            master.socket_writer.write(frame)

        def silent() -> None:
            with self._lock:
                if self._masters[master_idx].host.questions.get(cartridge) is question:
                    self._host_answered_locked(question, False, f"no answer within {self._clock.silence:g} s")

        question.silence = timer(self._clock.silence, silent)

    def _close_question_locked(self, question: HostQuestion) -> None:
        """End a question: its request leaves the table, and what still comes
        for it is a straggler. Caller holds ``self._lock``."""
        if question.silence is not None:
            question.silence.cancel()
        self._requests.terminate(question.key, TerminalKind.END)
        questions = self._masters[question.master_idx].host.questions
        if questions.get(str(question.cartridge)) is question:
            del questions[str(question.cartridge)]

    def _host_answered_locked(self, question: HostQuestion, answered: bool, why: str) -> None:
        """What came of a question: whether the host answered, and if not, why
        that was no answer. Caller holds ``self._lock``."""
        host = self._masters[question.master_idx].host
        cartridge = str(question.cartridge)
        if not answered:
            host.no_answers[cartridge] = why
        self._host_viewed_locked(question.master_idx, model.host_answered(host.view, cartridge, answered))

    def _question_of_locked(self, frame: Frame) -> Optional[HostQuestion]:
        """The question ``frame`` answers, when it answers one. Caller holds
        ``self._lock``."""
        if frame.routing_id is None:
            return None
        state = self._requests.get((frame.routing_id, frame.id))
        return None if state is None else state.host_question

    def _question_frame_locked(self, question: HostQuestion, frame: Frame) -> None:
        """Take a frame that answers a question. The echo is an answer, and so is
        the host's refusal of that cartridge (``proves_host``): either way the
        whole path to the host works. Any other error, or a wrong echo, is none.
        Caller holds ``self._lock``."""
        try:
            done = question.echo.accept(frame)
        except HandshakeError as e:
            refused = frame.frame_type == FrameType.ERR and model.proves_host(frame.error_code() or "")
            self._host_answered_locked(question, refused, str(e))
            return
        if done:
            self._host_answered_locked(question, True, "")

    def _forget_host_locked(self, master_idx: int) -> None:
        """End what was under way on a host's connection, which is gone. Caller
        holds ``self._lock``."""
        master = self._masters[master_idx]
        for question in list(master.host.questions.values()):
            self._close_question_locked(question)
        if master.host.tick is not None:
            master.host.tick.cancel()
        master.host = HostState()

    def capabilities(self) -> bytes:
        """Get aggregate capabilities (union of all masters)"""
        with self._lock:
            return bytes(self._aggregate_capabilities)

    def subscribe_capabilities(self) -> "_CapabilityWatchReceiver":
        """Subscribe to changes in the *routable* capability set.

        The returned receiver yields the current routable-cap bytes (a JSON
        array of cap URNs) immediately on ``borrow()`` and a fresh snapshot
        every time the routable set changes — including when a host answers and
        its caps become routable. An engine-facing relay uses this to advertise
        what can be called, not mere inventory presence.

        A cap only appears once its host is ready — unlike
        :meth:`installed_cartridges`, which is the inventory view, whatever
        host is ready.
        """
        return self._capabilities_watch.subscribe()

    def routable_capabilities(self) -> bytes:
        """Current routable-cap bytes, of the ready hosts (JSON array of cap URNs).

        This is the synchronous counterpart to :meth:`subscribe_capabilities`
        and the snapshot the watch persists/delivers. Distinct from
        :meth:`capabilities`, which returns the (unfiltered) inventory manifest.
        """
        with self._lock:
            return bytes(self._routable_caps_bytes)

    def limits(self) -> Limits:
        """Get negotiated limits (minimum across all masters)"""
        with self._lock:
            return self._negotiated_limits

    def installed_cartridges(self) -> List[InstalledCartridgeRecord]:
        """Every installed cartridge the hosts announced, each as its host gave it."""
        with self._lock:
            return list(self._aggregate_installed_cartridges)

    def set_terminate_observer(
        self, observer: Optional[Callable[[TerminatedSummary], None]]
    ) -> None:
        """Install a termination observer on the request table (L8): called
        with every termination's summary, under the table guard — must be
        cheap. Lets a caller accumulate complete per-run history without
        missing terminations between ``protocol_stats()`` polls (the ring
        evicts at 64). Installing replaces any previously-installed observer.
        Mirrors the reference ``RelaySwitch::set_terminate_observer``.
        """
        with self._lock:
            self._requests.set_terminate_observer(observer)

    def protocol_stats(self) -> RelaySwitchProtocolStats:
        """Protocol observability snapshot (L8): every live request's phase,
        age, per-stream flow counters, and children; the recently-terminated
        ring; and the per-reason drop totals. Poll this to understand the
        state of communications and the flow of requests through the switch.

        ``hosts`` is per-master host protocol stats, keyed by master id, as
        reported in each host's latest RelayNotify. A master that has not
        yet advertised host stats is absent — never a zeroed placeholder.
        """
        with self._lock:
            hosts: Dict[str, HostProtocolStats] = {}
            for master in self._masters:
                if master.host_protocol_stats is not None:
                    hosts[master.id] = master.host_protocol_stats
            return RelaySwitchProtocolStats(
                requests=self._requests.snapshot(),
                drops=self._drops.snapshot(),
                stragglers=self._stragglers.snapshot(),
                hosts=hosts,
            )

    def stop_request_feeds(self, rid: MessageId) -> bool:
        """STOP a feed-bearing request's live inputs (15.2 §Runs Stop): send a
        CLOSE_STREAM frame to the request's destination WITHOUT touching
        host-side request state. The cartridge runtime closes the request's
        open taps and the request then ends NATURALLY — END after the drain.
        Not a cancel in any form: contrast ``cancel_request``, which
        terminates host state, cascades to children, and delivers a terminal
        ERR.

        Returns whether the request was live and the stop was sent. A request
        the switch does not know (already terminated) is not stopped, and the
        caller must not claim that it was."""
        with self._lock:
            xid = self._requests.xid_for_rid(rid)
            if xid is None:
                return False
            state = self._requests.get((xid, rid))
            if state is None:
                return False
            close_frame = Frame.close_stream(rid, None)
            close_frame.routing_id = xid
            try:
                self._masters[state.routing.destination_master_idx].socket_writer.write(close_frame)
            except Exception:
                return False
            return True

    def is_request_live(self, rid: MessageId) -> bool:
        """Whether a RID is live in the request table."""
        with self._lock:
            return self._requests.xid_for_rid(rid) is not None

    def recent_terminal_of_rid(self, rid: MessageId) -> Optional[TerminatedSummary]:
        """How a recently terminated RID ended, or None while it is live or
        once it has aged out of the terminated ring."""
        with self._lock:
            return self._requests.recent_terminal_of_rid(rid)

    def cancel_request(self, rid: MessageId, reason: CancelReason) -> None:
        """Cancel a specific in-flight request by request ID, for a stated
        reason.

        1. Terminates the request as cancelled WITH the reason FIRST — one
           atomic removal yields the destination, the children for the
           cascade, and the external channel for the final ERR (L7), and
           records the attribution on the summary. A concurrent terminal for
           the same key loses the race and is simply a no-op here.
        2. Sends the Cancel frame (attribution in meta, force_kill) to the
           destination master.
        3. Recursively cancels the child peer calls recorded on the entry,
           under the same reason.
        4. Sends the terminal ERR to the external response channel if
           present, in the reason's own words: CANCELLED/user for an
           operator's cancel, ABORTED_COLLATERAL with the originating
           failure's class for collateral, ABORTED with the host's class for
           a host abort — so "cancelled" is never said of an abort.

        The reason is optional attribution, never a precondition: an
        unattributed reason cancels all the same. Closing a live input
        without cancelling is ``stop_request_feeds``.
        """
        with self._lock:
            self._cancel_request_locked(rid, reason)

    def _cancel_request_locked(self, rid: MessageId, reason: CancelReason) -> None:
        """Cancel a request. Must be called with self._lock held."""
        xid = self._requests.xid_for_rid(rid)
        if xid is None:
            return

        key = (xid, rid)
        state = self._requests.terminate_cancelled(key, reason)
        if state is None:
            return

        # Send Cancel frame to destination
        cancel_frame = Frame.cancel(rid, reason)
        cancel_frame.routing_id = xid
        try:
            self._masters[state.routing.destination_master_idx].socket_writer.write(cancel_frame)
        except Exception:
            pass

        # Recursively cancel children, under the same reason
        for _child_xid, child_rid in state.children:
            self._cancel_request_locked(child_rid, reason)

        # Send the terminal ERR to the external response channel if present.
        # The send result is discarded, not drop-counted: only the primary
        # response-forwarding path in `_handle_master_frame` counts
        # channel_closed drops (mirrors the reference's `let _ = tx.send(...)`).
        if state.external_channel is not None:
            err_frame = Frame.err(
                rid,
                reason.terminal_code(),
                reason.terminal_class(),
                reason.terminal_message(),
            )
            err_frame.routing_id = xid
            try:
                state.external_channel(err_frame)
            except Exception:
                pass

    def cancel_all_requests(self, reason: CancelReason) -> List[MessageId]:
        """Cancel all external-origin (engine-initiated) in-flight requests,
        for a stated reason. Returns the list of cancelled request IDs."""
        with self._lock:
            # Snapshot all external-origin (origin is None) rids before mutating
            rids = [rid for _xid, rid in self._requests.keys_where(lambda s: s.origin is None)]

            for rid in rids:
                self._cancel_request_locked(rid, reason)

            return rids

    @staticmethod
    def _admission_key(master_idx: int, record: "InstalledCartridgeRecord") -> AdmissionKey:
        """Stable admission identity for one installed cartridge behind one
        master. Mirrors the reference ``RelaySwitch::admission_key``."""
        return AdmissionKey(
            master_idx=master_idx,
            registry_url=record.registry_url,
            channel=record.channel,
            id=record.id,
            version=record.version,
            sha256=record.sha256,
        )

    def _master_admission(
        self, master_idx: int, cartridges: List["InstalledCartridgeRecord"]
    ) -> Dict[AdmissionKey, Dict[str, int]]:
        """The admission slots of the cartridges a master attaches, each with
        the capacities of its pools. ``ProtocolError`` says why its announcement
        cannot be taken: an attached cartridge without its runtime stats or its
        pools, or one attached twice."""
        slots: Dict[AdmissionKey, Dict[str, int]] = {}
        for record in cartridges:
            # A cartridge its host did not attach is not in the cap table, so
            # no call is admitted against it.
            if record.attachment_error is not None:
                continue
            if record.runtime_stats is None:
                raise ProtocolError(
                    f"cartridge '{record.id}' on master {master_idx} is missing "
                    "mandatory v4 runtime_stats"
                )
            key = self._admission_key(master_idx, record)
            # Two artifacts of one identity on a master are refused by its
            # host when they attach, so each key here is one cartridge.
            if key in slots:
                raise ProtocolError(
                    f"master {master_idx} advertises cartridge {CartridgeAddress.of(record)} attached twice: "
                    "a host refuses two artifacts of one identity"
                )
            slots[key] = _pool_capacities(record.runtime_stats, record.id)
        return slots

    def _configure_master_admission_locked(
        self, master_idx: int, slots: Dict[AdmissionKey, Dict[str, int]]
    ) -> None:
        """Refresh every admission slot this master advertises and mark the
        rest of its slots unavailable. Caller must hold ``self._lock``.
        Mirrors ``configure_master_admission``."""
        for key, capacities in slots.items():
            self._admission.configure_pools(key, capacities)
        self._admission.reconcile_master(master_idx, set(slots))

    def _cap_admission_target_locked(self, route: "Route") -> List[Tuple[PoolKey, int]]:
        """The pool CHAIN a call routed by ``route`` is admitted against: the
        chosen cartridge's, for the cap of it that serves the call — each
        (install, pool) permit domain in order (singleton, declared pools,
        ``all``), paired with that pool's effective capacity (0 =
        unlimited). Caller must hold ``self._lock``. Mirrors
        ``cap_admission_target``."""
        master_idx = route.master_idx
        if master_idx < 0 or master_idx >= len(self._masters):
            raise ProtocolError(f"selected master index {master_idx} no longer exists")
        cartridge = next(
            (
                record
                for record in self._masters[master_idx].installed_cartridges
                if record.attachment_error is None and route.cartridge.names(record)
            ),
            None,
        )
        if cartridge is None:
            raise ProtocolError(
                f"master {master_idx} no longer carries cartridge {route.cartridge}, "
                f"chosen for cap '{route.cap}'"
            )
        if cartridge.runtime_stats is None:
            raise ProtocolError(
                f"cartridge '{cartridge.id}' on master {master_idx} is missing mandatory "
                "v4 runtime_stats"
            )
        key = self._admission_key(master_idx, cartridge)
        self._admission.configure_pools(
            key, _pool_capacities(cartridge.runtime_stats, cartridge.id)
        )
        return _admission_chain(key, cartridge.runtime_stats, route.cap, cartridge.id)

    def admission_capacity_for_cap(self, cap_urn: str) -> int:
        """Authoritative minimum effective capacity across the pool chain
        serving a cap (0 = every pool unlimited). A positive capacity is an
        execution boundary: callers must not pre-acquire that request as
        part of a multi-cap live pipeline, because the permit represents
        actively owned pool slots. Mirrors ``admission_capacity_for_cap``."""
        request = _request_cap(cap_urn)
        with self._lock:
            route = self._find_route_for_cap(request, None)
            if route is None:
                raise NoHandlerError(cap_urn)
            chain = self._cap_admission_target_locked(route)
        bounded = [capacity for _, capacity in chain if capacity > 0]
        return min(bounded) if bounded else 0

    def _acquire_cap_admission(self, cap_urn: str, preferred_cap: Optional[str]):
        """Choose the cartridge that will serve ``cap_urn`` and take its
        whole pool CHAIN, waiting for capacity. Returns the permit and the
        route it was taken for: the call goes to that cartridge. Called
        WITHOUT ``self._lock``: acquiring can block, and blocking under the
        switch lock would deadlock every path that must run for a slot to be
        released."""
        request = _request_cap(cap_urn)
        preferred = _preferred_cap(preferred_cap)
        with self._lock:
            route = self._find_route_for_cap(request, preferred)
            if route is None:
                raise NoHandlerError(cap_urn)
            chain = self._cap_admission_target_locked(route)
        try:
            return self._admission.acquire([key for key, _ in chain]), route
        except AdmissionError as e:
            raise CartridgeUnavailableError(str(e)) from e

    def send_to_master(self, frame: Frame, preferred_cap: Optional[str] = None) -> None:
        """Send a frame to the appropriate master (engine → cartridge direction)

        Routes REQ by cap URN. Routes continuation frames by request ID.

        Args:
            frame: The frame to send
            preferred_cap: Optional capability URN for exact routing.
                          When provided, routes to the master whose registered cap
                          is equivalent to this URN. When None, uses standard
                          accepts + closest-specificity routing.

        Raises:
            NoHandlerError: No master found for cap
            UnknownRequestError: Unknown request ID for continuation frame
        """
        # A REQ takes an admission permit BEFORE the switch lock: acquiring can
        # block waiting for a slot, and blocking under ``self._lock`` would
        # deadlock every path that must run for a slot to be released. Route
        # resolution needs the lock, so the sequence is resolve → release →
        # acquire → relock → register, exactly as the reference orders it.
        permit = None
        route = None
        if frame.frame_type == FrameType.REQ:
            # The switch alone names the cartridge a call goes to.
            if frame.meta is not None and TARGET_CARTRIDGE_META in frame.meta:
                raise ProtocolError(
                    f"REQ for '{frame.cap}' names its cartridge ('{TARGET_CARTRIDGE_META}'): "
                    "the switch addresses every call itself"
                )
            permit, route = self._acquire_cap_admission(frame.cap, preferred_cap)
        admitted = False
        try:
            self._send_to_master_admitted(frame, route, permit)
            admitted = True
        finally:
            # Any failure past the acquire must give the slot back, or a
            # bounded cartridge loses capacity permanently.
            if permit is not None and not admitted:
                permit.release()

    def _send_to_master_admitted(
        self,
        frame: Frame,
        route: Optional["Route"],
        permit,
    ) -> None:
        """The locked half of :meth:`send_to_master`, with the REQ's admission
        permit (if any) already taken for the cartridge ``route`` chose."""
        with self._lock:
            if frame.frame_type == FrameType.REQ:
                # The REQ goes to the cartridge it was admitted against,
                # through the master that reaches it, and names it.
                dest_idx = route.master_idx
                if dest_idx < 0 or dest_idx >= len(self._masters):
                    raise ProtocolError(f"selected master index {dest_idx} no longer exists")
                route.cartridge.stamp(frame)

                # Assign a fresh XID and register the request (origin=None:
                # external caller via send_to_master; no response channel —
                # responses return via read_from_masters). Duplicate
                # registration is a protocol violation and fails hard (L7).
                xid = self._next_xid_locked()
                frame.routing_id = xid
                key = (xid, frame.id)
                state = RequestState(
                    routing=RoutingEntry(source_master_idx=None, destination_master_idx=dest_idx),
                    origin=None,
                    external_channel=None,
                    is_peer=False,
                    initial_credit=self._master_initial_credit_locked(dest_idx),
                ).with_cap_urn(frame.cap)
                # The request table owns the permit now: it is released when the
                # request terminates (End | Err | Cancelled | MasterDied).
                state.admission_permit = permit
                try:
                    self._requests.register(key, state)
                except RequestStateError as e:
                    raise ProtocolError(str(e)) from e

                self._masters[dest_idx].socket_writer.write(frame)

            elif frame.frame_type in (FrameType.STREAM_START, FrameType.CHUNK,
                                     FrameType.STREAM_END, FrameType.END, FrameType.ERR,
                                     FrameType.CANCEL, FrameType.CLOSE_STREAM, FrameType.CREDIT):
                # Continuation/control frames from the engine: look up XID
                # from RID if missing, then the destination — one table read.
                # Unknown RID is a hard error back to the caller: the engine
                # is a direct API client and must observe that the request no
                # longer exists (already terminated) so it stops sending.
                if frame.routing_id is not None:
                    xid = frame.routing_id
                else:
                    xid = self._requests.xid_for_rid(frame.id)
                    if xid is None:
                        raise UnknownRequestError(frame.id.to_string())
                    frame.routing_id = xid

                key = (xid, frame.id)
                entry = self._requests.get(key)
                if entry is None:
                    raise UnknownRequestError(frame.id.to_string())

                # RECORD the outbound frame in the request's flow ledger.
                # Engine-originated grants and chunks are half of every
                # stream's credit arithmetic; skipping them made the snapshot
                # ledger read healthy streams as deep-negative.
                self._requests.record_frame(key, FrameDirection.OUTBOUND, frame)

                dest_idx = entry.routing.destination_master_idx
                self._masters[dest_idx].socket_writer.write(frame)

            else:
                # Other frame types pass through to first master (or error)
                if self._masters:
                    self._masters[0].socket_writer.write(frame)

    def read_from_masters(self) -> Optional[Frame]:
        """Read the next frame from any master (cartridge → engine direction).

        Blocks until a frame is available. Returns None when all masters have closed.
        Peer requests (cartridge → cartridge) are handled internally and not returned.
        """
        while True:
            # Block on queue - reader threads send frames here
            result_frame, all_closed = self._take_master_frame(self._frame_queue.get())
            if result_frame is not None:
                return result_frame
            if all_closed:
                return None

    def _take_master_frame(self, item: "MasterFrame") -> Tuple[Optional[Frame], bool]:
        """Take one item of the frame queue: the frame for the engine, if it is
        one, and whether the end it was left no host connected. What a host's
        former connection still delivers was ended when it connected anew."""
        with self._lock:
            if self._masters[item.master_idx].connection != item.connection:
                return None, False
            if item.frame is None:
                self._master_died_locked(item.master_idx, item.error)
                return None, all(m.detached for m in self._masters)
        if item.frame.frame_type == FrameType.RELAY_NOTIFY:
            # Its reader took it; it is handed on for who watches.
            return item.frame, False
        return self._handle_master_frame(item.master_idx, item.frame), False

    def start_background_pump(self) -> None:
        """Spawn the persistent background drain pump.

        ``_frame_queue`` accumulates inbound frames from every connected
        master (RelayNotify capability updates, peer invocations, responses).
        Without a running drain, the queue fills and none of them is routed.
        This pump runs for the
        switch's lifetime and feeds frames through ``_handle_master_frame``
        (the same dispatch path ``read_from_masters`` uses); pass-through
        frames returned by the handler are discarded because no single
        consumer owns them.

        Run EITHER this pump OR ``read_from_masters`` — not both — since they
        share the single ``_frame_queue`` consumer. Idempotent: a second call
        is a no-op.
        """
        with self._lock:
            if self._pump_started:
                return
            self._pump_started = True
        t = threading.Thread(target=self._background_pump_loop, daemon=True)
        t.start()
        self._pump_thread = t

    def _background_pump_loop(self) -> None:
        while not self._pump_stop:
            # Pass-through frames are discarded — the pump has no engine
            # consumer.
            self._take_master_frame(self._frame_queue.get())

    def _account_unrouted_frame_locked(self, frame: Frame) -> None:
        """Account a flow frame that found no routing state, for the narrow
        case it actually is: when the terminated ledger vouches the request
        JUST terminated, the frame is a BENIGN post-terminal straggler — the
        expected teardown crossing, counted per frame type and never a drop.
        Otherwise the RID is one the table never knew: a genuine routing
        anomaly, counted as a ``no_route`` drop. Caller holds ``self._lock``.
        (matches Rust RelaySwitch::account_unrouted_frame)"""
        disposition = Disposition.of(False, self._requests.recently_terminated_rid(frame.id))
        if disposition is Disposition.STRAGGLER:
            self._stragglers.record(frame.frame_type)
        elif disposition is Disposition.NO_ROUTE:
            self._drops.record(DropReason.NO_ROUTE, frame.frame_type)
        else:
            raise RuntimeError("BUG: a frame with no routing state cannot be routed")

    def _master_initial_credit_locked(self, dest_idx: int) -> int:
        """The destination master's negotiated initial credit — the ledger
        seed for requests routed to it (``RequestState.initial_credit``).
        When the slot has already detached (a resolve/attach race — the
        registration that follows will fail on delivery), the switch-level
        negotiated minimum is the correct window bound. Caller holds
        ``self._lock``."""
        if 0 <= dest_idx < len(self._masters):
            return self._masters[dest_idx].limits.initial_credit
        return self._negotiated_limits.initial_credit

    def _next_xid_locked(self) -> MessageId:
        """Allocate a fresh routing id (xid). Caller MUST hold ``_lock``."""
        self._xid_counter += 1
        return MessageId(self._xid_counter)

    def _next_xid(self) -> MessageId:
        """Allocate a fresh routing id (xid). Caller must NOT hold ``_lock``."""
        with self._lock:
            return self._next_xid_locked()

    def _find_route_for_cap(
        self, request: CapUrn, preferred: Optional[CapUrn] = None
    ) -> Optional["Route"]:
        """The cartridge a call for ``request`` is routed to, chosen among
        the cap-table entries of every attached cartridge, in attach order,
        by the proved rule (:meth:`CapUrn.select_route`): the first entry
        whose cap serves the call and is equivalent to ``preferred``, when it
        names one and one is there; otherwise the one the proved ranking
        chooses, of equals the first attached.

        ``None`` when nothing serves the call. A route names the master and
        the cartridge, so one identity attached on two masters is addressed
        apart; two artifacts of one identity on one host are refused by that
        host when they attach and are never in the table. Caller must hold
        ``self._lock``.
        Mirrors the reference ``find_route_for_cap``.
        """
        chosen = CapUrn.select_route([entry.cap for entry in self._cap_table], request, preferred)
        if chosen is None:
            return None
        entry = self._cap_table[chosen]
        return Route(master_idx=entry.master_idx, cap=entry.cap.to_string(), cartridge=entry.cartridge)

    def _handle_master_frame(self, source_idx: int, frame: Frame) -> Optional[Frame]:
        """Handle a frame from a master. Returns frame to return to engine, or None if handled internally."""
        with self._lock:
            if frame.frame_type == FrameType.REQ:
                # Peer request: cartridge → cartridge via switch (no
                # preference). A cap that is no cap URN is a malformed
                # request, never one nothing serves.
                route = self._find_route_for_cap(_request_cap(frame.cap), None)
                if route is None:
                    raise NoHandlerError(frame.cap)
                dest_idx = route.master_idx

                # Assign the XID and register the peer request under the
                # unified table (L7): origin = the source master (so the
                # eventual response routes back here), is_peer marks the
                # special cleanup semantics.
                xid = self._next_xid_locked()
                frame.routing_id = xid
                rid = frame.id
                key = (xid, rid)
                state = RequestState(
                    routing=RoutingEntry(source_master_idx=source_idx, destination_master_idx=dest_idx),
                    origin=source_idx,
                    external_channel=None,
                    is_peer=True,
                    initial_credit=self._master_initial_credit_locked(dest_idx),
                ).with_cap_urn(frame.cap)
                try:
                    self._requests.register(key, state)
                except RequestStateError as e:
                    raise ProtocolError(str(e)) from e

                # Track parent→child for the cancel cascade.
                parent_rid = _extract_parent_rid(frame.meta)
                if parent_rid is not None:
                    parent_xid = self._requests.xid_for_rid(parent_rid)
                    if parent_xid is not None:
                        self._requests.link_child((parent_xid, parent_rid), key)

                route.cartridge.stamp(frame)
                self._masters[dest_idx].socket_writer.write(frame)

                # Do NOT return to engine (internal routing)
                return None

            elif frame.frame_type in (FrameType.STREAM_START, FrameType.CHUNK,
                                     FrameType.STREAM_END, FrameType.END,
                                     FrameType.ERR, FrameType.LOG, FrameType.CREDIT):
                if frame.routing_id is not None:
                    # ========================================
                    # HAS XID = RESPONSE (route back to origin)
                    # ========================================
                    xid = frame.routing_id
                    rid = frame.id
                    key = (xid, rid)
                    kind = TerminalKind.of_frame(frame.frame_type)
                    is_terminal = kind is not None

                    # Record flow stats, resolve the return path, and — on
                    # terminal — remove the whole entry atomically (L7). A
                    # frame for a released key is a counted no_route drop,
                    # never a protocol error and never silent (L8).
                    self._requests.record_frame(key, FrameDirection.INBOUND, frame)
                    if is_terminal:
                        state = self._requests.terminate(key, kind)
                        if state is None:
                            # Classify by the terminated ring: a frame for a
                            # request that JUST terminated is a benign
                            # straggler; only a RID the table never knew is
                            # a routing anomaly (no_route drop).
                            self._account_unrouted_frame_locked(frame)
                            return None
                    else:
                        state = self._requests.get(key)
                        if state is None:
                            self._account_unrouted_frame_locked(frame)
                            return None

                    if state.origin is None:
                        # External caller (via send_to_master, or a manually
                        # registered response channel).
                        channel = state.external_channel
                        if channel is not None:
                            try:
                                channel(frame)
                            except Exception:
                                self._drops.record(DropReason.CHANNEL_CLOSED, frame.frame_type)
                                # A dead consumer on a LIVE request means the
                                # caller abandoned it. Nobody can ever read this
                                # response — cancel upstream so the cartridge
                                # stops producing for a dead channel, instead of
                                # letting the request run to completion and
                                # counting a drop for every remaining frame.
                                # Terminal frames need no cancel: the entry is
                                # already terminated. Dispatched off-lock
                                # (`_handle_master_frame` holds `self._lock` for
                                # its whole body and `cancel_request` re-acquires
                                # it — `threading.Lock` is not reentrant).
                                if not is_terminal:
                                    threading.Thread(
                                        target=self.cancel_request,
                                        args=(
                                            rid,
                                            CancelReason.host(
                                                AttributionClass.INTERNAL,
                                                "response channel receiver gone: the caller abandoned the request",
                                            ),
                                        ),
                                        daemon=True,
                                    ).start()
                            return None
                        else:
                            # No response channel (sent via send_to_master, not
                            # a registered external caller). Strip XID and
                            # return to caller — final leg.
                            frame.routing_id = None
                            return frame
                    else:
                        # Route back to source master — KEEP XID.
                        self._masters[state.origin].socket_writer.write(frame)
                        return None
                else:
                    # ========================================
                    # NO XID = REQUEST CONTINUATION
                    # ========================================
                    # Frame has no XID, so it's a request continuation
                    # (peer-call argument streams / grants) flowing to the
                    # destination. An unknown RID means the request already
                    # terminated: counted drop (L6), not an error.
                    rid = frame.id
                    xid = self._requests.xid_for_rid(rid)
                    if xid is None:
                        self._account_unrouted_frame_locked(frame)
                        return None
                    key = (xid, rid)
                    self._requests.record_frame(key, FrameDirection.INBOUND, frame)
                    state = self._requests.get(key)
                    if state is None:
                        self._account_unrouted_frame_locked(frame)
                        return None
                    frame.routing_id = xid
                    self._masters[state.routing.destination_master_idx].socket_writer.write(frame)
                    return None

            elif frame.frame_type in (FrameType.CANCEL, FrameType.CLOSE_STREAM):
                # Cancel / CloseStream from cartridge — route to destination
                # like a continuation frame. Cartridge is cancelling (or
                # closing the live input of) its own peer call. Unknown RID
                # means the request already completed: a well-defined no-op
                # (silently ignored, never an error).
                rid = frame.id
                if frame.routing_id is not None:
                    xid = frame.routing_id
                else:
                    xid = self._requests.xid_for_rid(rid)
                    if xid is None:
                        return None
                    frame.routing_id = xid
                key = (xid, rid)
                state = self._requests.get(key)
                if state is None:
                    return None
                self._masters[state.routing.destination_master_idx].socket_writer.write(frame)
                return None

            else:
                # Unknown frame type - return to engine
                return frame

    def _handle_master_death(self, master_idx: int, error: Optional[BaseException] = None):
        """Handle master death (:meth:`_master_died_locked`)."""
        with self._lock:
            self._master_died_locked(master_idx, error)

    def _master_died_locked(self, master_idx: int, error: Optional[BaseException]) -> None:
        """A master's connection is gone: no call is routed to it, what its host
        was asked is forgotten, and every pending request routed to it ends with
        an ERR. ``error`` is what ended it, when reading it failed; it says so in
        why the host is not ready. Caller holds ``self._lock``."""
        master = self._masters[master_idx]
        # The slot is DETACHED from here on: it is reattachable to
        # ``add_master`` / ``slot_accepts_attach``.
        master.detached = True
        master.closed_by = None if error is None else str(error)
        self._forget_host_locked(master_idx)
        # Every slot behind this master goes unavailable. Queued work is
        # NOT failed here: it rides the admission grace window in case the
        # master reconnects.
        self._admission.disable_master(master_idx)

        # Find all pending requests routed to this master.
        dead_keys = self._requests.keys_where(
            lambda s: s.routing.destination_master_idx == master_idx
        )

        # Terminate each pending request (MasterDied) and deliver a
        # synthetic ERR to whoever was waiting on it. terminate()
        # atomically removes ALL state for the key (L7) and hands back
        # the origin + channel needed for delivery.
        for key in dead_keys:
            state = self._requests.terminate(key, TerminalKind.MASTER_DIED)
            if state is None:
                continue  # raced another terminal — already fully cleaned

            xid, rid = key
            # A dead relay master is a runtime-environment failure —
            # Environment (docs/failure-taxonomy.md).
            err_frame = Frame.err(rid, "MASTER_DIED", AttributionClass.ENVIRONMENT, f"Relay master {master_idx} connection closed")
            err_frame.routing_id = xid

            if state.origin is None:
                # Send result discarded, not drop-counted — matches
                # `cancel_request` and the reference's `let _ = tx.send(...)`.
                if state.external_channel is not None:
                    try:
                        state.external_channel(err_frame)
                    except Exception:
                        pass
            else:
                src_idx = state.origin
                if 0 <= src_idx < len(self._masters) and not self._masters[src_idx].detached:
                    try:
                        self._masters[src_idx].socket_writer.write(err_frame)
                    except Exception:
                        pass

        self._rebuild_routing_locked()

    def _rebuild_routing_locked(self) -> None:
        """Derive what the switch shows and routes by from what its hosts last
        announced and whether each is ready. ``_rebuild_capabilities`` reads the
        inventory, so that is rebuilt first. Caller holds ``self._lock``."""
        self._rebuild_cap_table()
        self._rebuild_installed_cartridges()
        self._rebuild_capabilities()
        self._rebuild_limits()

    def _rebuild_cap_table(self):
        """Rebuild the cap table: one entry per cap of exactly what each ready
        host's last announcement attaches, in attach order."""
        self._cap_table.clear()
        for idx, master in enumerate(self._masters):
            routed = master.routed()
            if routed:
                for cartridge in master.installed_cartridges:
                    address = CartridgeAddress.of(cartridge)
                    if str(address) not in routed:
                        continue
                    # Each cap was checked when the master's RelayNotify was
                    # read: one that is no cap URN refuses the RelayNotify
                    # whole, so every cap here parses.
                    for cap in cartridge.cap_urns():
                        self._cap_table.append(
                            _RouteEntry(cap=CapUrn.from_string(cap), master_idx=idx, cartridge=address)
                        )

    def _rebuild_installed_cartridges(self):
        """Rebuild the aggregate installed-cartridge inventory.

        The inventory aggregate is the "what is physically installed and known
        to any master" view, whatever host is ready. Filtering by that caused the "all cartridges disappeared" symptom on
        every transient master flap (reconnect, restart, RelayNotify race at
        startup). Reachability lives in
        ``InstalledCartridgeRecord.runtime_stats.running`` per cartridge, not
        in whether its host happens not to be ready this tick.

        Dedup is on the FULL identity tuple
        ``(registry_url, channel, id, version, sha256)``: two installs of the
        same id+version from different registries or channels are distinct
        cartridges with their own process and on-disk tree; collapsing them
        would make the second invisible to the engine. One host may refuse a
        copy of a cartridge another host serves: both records stay, the
        attached one first, or the refusal would be said nowhere.
        """
        records: List[InstalledCartridgeRecord] = []
        for master in self._masters:
            for ic in master.installed_cartridges:
                records.append(ic)
        # Sort by the identity tuple. ``registry_url`` is Optional; None sorts
        # before any Some (matching the reference ``Option<String>`` ordering).
        records.sort(key=lambda ic: (
            0 if ic.registry_url is None else 1,
            ic.registry_url or "",
            ic.channel,
            ic.id,
            ic.version,
            ic.sha256,
            ic.attachment_error is not None,
        ))
        result: List[InstalledCartridgeRecord] = []
        seen: set = set()
        for ic in records:
            key = (
                ic.registry_url, ic.channel, ic.id, ic.version, ic.sha256,
                ic.attachment_error is not None,
            )
            if key in seen:
                continue
            seen.add(key)
            result.append(ic)
        self._aggregate_installed_cartridges = result

    def _rebuild_capabilities(self):
        """Rebuild aggregate capabilities manifest.

        The wire payload now carries caps inside
        ``installed_cartridges[*].cap_groups``; the relay republishes
        the union of every host's installed cartridges so the
        engine sees one combined view and derives the flat cap-urn list
        itself.
        """
        installed = [_installed_cartridge_record_to_wire(ic)
                     for ic in self._aggregate_installed_cartridges]

        manifest = {
            # Every host has looked, or this announcement does not say so.
            "discovered": all(master.discovered for master in self._masters),
            "installed_cartridges": installed,
        }
        self._aggregate_capabilities = json.dumps(manifest).encode("utf-8")

        # Routable-capability set: the union of the ready hosts' cap URNs (the
        # JSON array of *routable* caps). This is the engine-readiness signal,
        # distinct from the inventory manifest above. Fire the watch only when
        # the routable set actually CHANGES so a host's answer wakes the engine,
        # without a notify storm from unrelated rebuilds. ``send_replace``
        # persists the value across zero-subscriber windows.
        routable = sorted({entry.cap.to_string() for entry in self._cap_table})
        new_routable = json.dumps(routable).encode("utf-8")
        if new_routable != self._routable_caps_bytes:
            self._routable_caps_bytes = new_routable
            self._capabilities_watch.send_replace(new_routable)

    def _rebuild_limits(self):
        """Rebuild negotiated limits (minimum across all masters)"""
        min_frame = 2**63 - 1
        min_chunk = 2**63 - 1
        min_reorder = 2**63 - 1

        for master in self._masters:
            if master.ready():
                if master.limits.max_frame < min_frame:
                    min_frame = master.limits.max_frame
                if master.limits.max_chunk < min_chunk:
                    min_chunk = master.limits.max_chunk
                if master.limits.max_reorder_buffer < min_reorder:
                    min_reorder = master.limits.max_reorder_buffer

        if min_frame == 2**63 - 1:
            min_frame = DEFAULT_MAX_FRAME
        if min_chunk == 2**63 - 1:
            min_chunk = DEFAULT_MAX_CHUNK
        if min_reorder == 2**63 - 1:
            min_reorder = DEFAULT_MAX_REORDER_BUFFER

        self._negotiated_limits = Limits(max_frame=min_frame, max_chunk=min_chunk, max_reorder_buffer=min_reorder)


# =============================================================================
# INTERNAL TYPES
# =============================================================================

class _CapabilityWatchReceiver:
    """A subscriber handle for :class:`_CapabilityWatch`.

    Mirrors the read side of a Rust ``tokio::sync::watch::Receiver`` closely
    enough for the routable-capability signal: ``borrow()`` returns the latest
    value seen so far (the current snapshot at subscribe time, then every
    replacement delivered since), and ``changed(timeout)`` blocks for the next
    replacement. The receiver is seeded with the watch's current value at
    subscribe time, so the snapshot persists across zero-subscriber windows —
    the ``send_replace`` semantics the engine-readiness signal depends on.
    """

    def __init__(self, initial: bytes):
        self._q: "queue.Queue[bytes]" = queue.Queue()
        self._latest = initial

    def borrow(self) -> bytes:
        """Return the most recent value, draining any pending replacements."""
        try:
            while True:
                self._latest = self._q.get_nowait()
        except queue.Empty:
            pass
        return self._latest

    def changed(self, timeout: Optional[float] = None) -> bytes:
        """Block until the next replacement arrives and return it.

        Raises ``queue.Empty`` if ``timeout`` elapses first.
        """
        value = self._q.get(timeout=timeout)
        self._latest = value
        return value

    def _offer(self, value: bytes) -> None:
        self._q.put(value)


class _CapabilityWatch:
    """A minimal ``tokio::sync::watch``-equivalent with ``send_replace``
    semantics.

    The watch always stores the latest value, so a subscriber that arrives
    AFTER a replacement still observes the current snapshot on its first
    ``borrow()`` — unlike a plain broadcast, which would have dropped the
    value when there were momentarily zero receivers. This is exactly the
    synchronous-construction case: capabilities are rebuilt inside
    ``__init__`` before any subscriber exists, and the routable set must not
    be silently lost.
    """

    def __init__(self, initial: bytes):
        self._lock = threading.Lock()
        self._value = initial
        self._receivers: List[_CapabilityWatchReceiver] = []

    def send_replace(self, value: bytes) -> None:
        with self._lock:
            self._value = value
            receivers = list(self._receivers)
        for r in receivers:
            r._offer(value)

    def subscribe(self) -> _CapabilityWatchReceiver:
        with self._lock:
            r = _CapabilityWatchReceiver(self._value)
            self._receivers.append(r)
            return r

    def current(self) -> bytes:
        with self._lock:
            return self._value


class _MasterWriter:
    """Writes the frames a switch sends one host, over one connection: it numbers
    each request's frames in the order they are written, from 0, which is what the
    relay at the other end checks. Whatever number a frame came with, from the
    engine or another host, was that connection's. Used under the switch's
    lock."""

    def __init__(self, writer: FrameWriter):
        self._writer = writer
        self._seq = SeqAssigner()

    def write(self, frame: Frame) -> None:
        """Number ``frame`` and write it. The end of a request ends its
        numbers."""
        self._seq.assign(frame)
        try:
            self._writer.write(frame)
        finally:
            if frame.frame_type.is_terminal():
                self._seq.remove(FlowKey.from_frame(frame))


@dataclass
class _MasterConnection:
    """Connection to a single RelayMaster.

    ``id`` is the stable identity of this slot. Once set at slot
    creation it is never overwritten; reattach-by-id matches against
    it. Re-adding the same id while it is connected is rejected at the
    add path. A slot is made before its host joins it.
    """
    id: str
    socket_writer: Optional["_MasterWriter"] = None
    limits: Limits = field(default_factory=Limits.default)
    #: What the host last announced, as it announced it: the switch writes
    #: nothing of its own into it.
    installed_cartridges: List[InstalledCartridgeRecord] = field(default_factory=list)
    discovered: bool = False
    #: What the switch holds of the host on its present connection: what it
    #: attaches, and whether it has answered.
    host: HostState = field(default_factory=HostState)
    #: Counts the connections this slot has had: what a former one still
    #: delivers is not the present one's.
    connection: int = 0
    reader_handle: Optional[threading.Thread] = None
    #: True while the slot has no connection: before its host joins, and once
    #: its reader saw the end or its death was declared. This alone decides
    #: attachment, never whether the host is ready.
    detached: bool = True
    #: What ended the last connection, when reading it failed.
    closed_by: Optional[str] = None
    #: Latest per-host protocol stats (drops, routing-table sizes, GC totals)
    #: reported by this master's RelayNotify. ``None`` until the first
    #: advertisement that carries them — the field is a per-republish
    #: refresh, not a requirement on every RelayNotify. Retained (not
    #: parsed-and-discarded) so ``protocol_stats().hosts`` can name the host
    #: behind a drop. Mirrors the reference ``MasterConnection.host_protocol_stats``.
    host_protocol_stats: Optional[HostProtocolStats] = None

    def ready(self) -> bool:
        """Whether calls go to this host: its connection is open, its last
        announcement could be read, and it has answered or attaches nothing."""
        return not self.detached and model.host_ready(self.host.view)

    def routed(self) -> Set[str]:
        """The cartridges calls go to on this host, by their addresses."""
        return set() if self.detached else set(model.host_routes(self.host.view))

    def waiting_reason(self) -> Optional[str]:
        """Why no call goes to this host yet; ``None`` when it is ready."""
        if self.ready():
            return None
        if self.detached:
            return f"the connection to host '{self.id}' is closed" + (f": {self.closed_by}" if self.closed_by else "")
        if self.host.view.unreadable:
            return self.host.malformed
        reasons = [f"{cartridge}: {why}" for cartridge, why in self.host.no_answers.items()]
        if not model.host_silent(self.host.view):
            reasons.append(f"host '{self.id}' was asked whether it answers, and has not answered yet")
        return "; ".join(reasons)


@dataclass
class _Opening:
    """A host's connection once it has opened: its two ends, and what the host
    announced first."""

    reader: FrameReader
    writer: FrameWriter
    manifest: bytes
    limits: Limits


@dataclass
class _Announcement:
    """What a RelayNotify says of its host."""

    #: Whether the host has looked at all at what is installed.
    discovered: bool
    installed_cartridges: List[InstalledCartridgeRecord]
    host_protocol_stats: Optional[HostProtocolStats]


# =============================================================================
# HELPER FUNCTIONS
# =============================================================================

def _installed_cartridge_record_to_wire(ic: InstalledCartridgeRecord) -> dict:
    """Serialize an ``InstalledCartridgeRecord`` to its wire dict.

    Field presence mirrors the reference ``skip_serializing_if`` rules: empty
    ``cap_groups`` / ``declared_caps`` and absent ``attachment_error`` /
    ``runtime_stats`` are omitted so the JSON is
    byte-identical to what the Rust/Go producers emit for the same record.
    """
    out: dict = {
        "registry_url": ic.registry_url,
        "id": ic.id,
        "channel": ic.channel,
        "version": ic.version,
        "sha256": ic.sha256,
    }
    if ic.cap_groups:
        out["cap_groups"] = ic.cap_groups
    if ic.attachment_error is not None:
        ae = ic.attachment_error
        out["attachment_error"] = {
            "kind": ae.kind.value if isinstance(ae.kind, Enum) else ae.kind,
            "message": ae.message,
            "detected_at_unix_seconds": ae.detected_at_unix_seconds,
        }
    if ic.runtime_stats is not None:
        rs = ic.runtime_stats
        out["runtime_stats"] = {
            "running": rs.running,
            "pid": rs.pid,
            "active_request_count": rs.active_request_count,
            "peer_request_count": rs.peer_request_count,
            "memory_footprint_mb": rs.memory_footprint_mb,
            "memory_rss_mb": rs.memory_rss_mb,
            "last_heartbeat_unix_seconds": rs.last_heartbeat_unix_seconds,
            "restart_count": rs.restart_count,
            "protocol_drops_total": rs.protocol_drops_total,
            "pools": {name: state.to_dict() for name, state in rs.pools.items()},
        }
    if ic.declared_caps:
        out["declared_caps"] = list(ic.declared_caps)
    return out


def _pool_capacities(stats: "CartridgeRuntimeStats", cartridge_id: str) -> Dict[str, int]:
    """One record's advertised pool map as the admission controller's
    EFFECTIVE capacities. A NOT-RUNNING record's ``all`` pool is clamped to
    1 — the cold-start canary: the first dispatch to a cold cartridge is a
    single body that proves the spawn before the advertised capacities apply
    (failure containment, not missing information). An EMPTY pool map on an
    operational record is a protocol error, never a free pass. (matches
    Rust pool_capacities)"""
    from capdag.bifaci.pools import POOL_ALL, advertised_capacity

    if not stats.pools:
        if stats.running:
            raise ProtocolError(
                f"cartridge '{cartridge_id}' is running but advertises no concurrency "
                "pools — the pool map is mandatory once HELLO has completed"
            )
        # A cold record before its first HELLO legitimately has no pool map
        # yet (registered-dir cartridges spawn on first dispatch). Admit
        # through the canary alone: `all` clamped to 1, so the first body
        # proves the spawn before real capacities exist.
        return {POOL_ALL: 1}
    return {
        name: advertised_capacity(stats.running, name, state)
        for name, state in stats.pools.items()
    }


def _admission_chain(
    install: AdmissionKey,
    stats: "CartridgeRuntimeStats",
    registered_cap: str,
    cartridge_id: str,
) -> List[Tuple[PoolKey, int]]:
    """The cap's pool CHAIN over one record's advertised pool map — each
    admission domain paired with its effective capacity (0 = unlimited,
    with the not-running canary clamp on ``all``). A cap the pool map does
    not cover is a protocol error, never a free pass. (matches Rust
    admission_chain)"""
    from capdag.bifaci.pools import POOL_ALL, advertised_capacity, chain_from_states

    if not stats.pools:
        if stats.running:
            raise ProtocolError(
                f"cartridge '{cartridge_id}' is running but advertises no concurrency "
                "pools — the pool map is mandatory once HELLO has completed"
            )
        # Cold record before its first HELLO: the whole dispatch is the
        # canary — one body through the clamped `all` pool, which is what
        # triggers the spawn and the real pool map.
        return [(PoolKey(install=install, pool=POOL_ALL), 1)]
    try:
        canonical = CapUrn.from_string(registered_cap).to_string()
    except Exception as exc:
        raise ProtocolError(
            f"registered cap '{registered_cap}' is not a valid cap URN: {exc}"
        ) from exc
    try:
        names = chain_from_states(stats.pools, canonical)
    except ValueError as uncovered:
        raise ProtocolError(
            f"cartridge '{cartridge_id}' advertises cap '{canonical}' with no pool "
            f"coverage — {uncovered}"
        ) from uncovered
    # The cold-start canary included — see _pool_capacities.
    return [
        (
            PoolKey(install=install, pool=name),
            advertised_capacity(stats.running, name, stats.pools[name]),
        )
        for name in names
    ]


def _read_relay_notify(frame: Frame, who: str) -> Tuple[bytes, Limits]:
    """A RelayNotify's manifest and limits, read strictly: one missing or
    malformed is this switch's protocol error, naming the master and the
    field (12.2)."""
    try:
        return frame.relay_notify_manifest(), frame.relay_notify_limits()
    except FrameProtocolError as e:
        raise ProtocolError(f"{who}: {e}") from e


def _parse_relay_notify_payload(
    manifest: bytes,
) -> _Announcement:
    """Parse what a host announces from a RelayNotify manifest JSON.

    The payload says whether the host has looked at all (``discovered``) and
    carries ``installed_cartridges``, each attached, with its ``cap_groups``, or
    not, with its ``attachment_error``. The payload may also
    carry a ``host_protocol_stats`` object (L8): the host's protocol
    observability snapshot, refreshed with each stats republish.
    """
    try:
        parsed = json.loads(manifest.decode("utf-8"))
    except json.JSONDecodeError as e:
        raise ProtocolError(f"Failed to parse manifest JSON: {e}")

    if not isinstance(parsed, dict):
        raise ProtocolError(f"manifest must be an object, got {type(parsed)}")
    if "discovered" not in parsed:
        raise ProtocolError(
            "manifest missing required discovered: a host says whether it has looked at what is installed"
        )
    discovered = parsed["discovered"]
    if not isinstance(discovered, bool):
        raise ProtocolError(f"discovered is neither true nor false: {discovered!r}")

    if "installed_cartridges" not in parsed:
        raise ProtocolError("manifest missing required installed_cartridges array")

    ic_raw = parsed["installed_cartridges"]
    if not isinstance(ic_raw, list):
        raise ProtocolError(f"installed_cartridges must be array, got {type(ic_raw)}")

    installed_cartridges: List[InstalledCartridgeRecord] = []
    for item in ic_raw:
        if not isinstance(item, dict):
            raise ProtocolError(f"installed_cartridges entry must be an object, got {type(item)}")
        # The host's decision is the whole of a record: attached, with what it
        # can do; or not attached, with why, and no cap_groups.
        if "lifecycle" in item:
            raise ProtocolError(
                f"cartridge '{item.get('id')}' carries a `lifecycle`: a host announces only what it has "
                "decided, attached or not with why"
            )
        refused = item.get("attachment_error") is not None
        if refused and "cap_groups" in item:
            raise ProtocolError(
                f"cartridge '{item.get('id')}' carries both `attachment_error` and `cap_groups`: one that is "
                "not attached has no caps to route to"
            )
        if not refused and "declared_caps" in item:
            raise ProtocolError(
                f"cartridge '{item.get('id')}' is attached and carries `declared_caps`: its caps are its `cap_groups`"
            )
        # (registry_url, channel) are both part of every
        # install's identity. Reject entries that omit either
        # — an upstream that ships an InstalledCartridgeRecord
        # without these fields is using an old schema.
        channel = item.get("channel")
        if channel not in ("release", "nightly"):
            raise ProtocolError(
                f"installed_cartridges entry missing or invalid 'channel' "
                f"(got {channel!r}); expected 'release' or 'nightly'"
            )
        if "registry_url" not in item:
            raise ProtocolError(
                "installed_cartridges entry missing required `registry_url` field. "
                "It must be present, with value null for dev installs or "
                "a URL string for registry installs."
            )
        registry_url_raw = item["registry_url"]
        if registry_url_raw is not None and not isinstance(registry_url_raw, str):
            raise ProtocolError(
                f"installed_cartridges entry `registry_url` must be null or string, "
                f"got {type(registry_url_raw)}"
            )
        cap_groups_raw = item.get("cap_groups", []) or []
        if not isinstance(cap_groups_raw, list):
            raise ProtocolError(
                f"installed_cartridges entry `cap_groups` must be array, "
                f"got {type(cap_groups_raw)}"
            )
        # Canonicalize every cap URN inside the cap_groups before
        # storing. The wire format permits authored aliases (e.g.
        # `cap:in=media:;out=media:` for the bare identity), but
        # the engine's downstream lookups are keyed on canonical
        # strings — leaving raw forms in place causes silent dispatch
        # misses where two-equal-but-differently-spelled URNs route
        # independently. Canonicalize at ingestion so the rest of
        # the engine never has to re-canonicalize.
        cap_groups_canonical: List[Any] = []
        for group in cap_groups_raw:
            if not isinstance(group, dict):
                cap_groups_canonical.append(group)
                continue
            new_group = dict(group)
            new_caps: List[Any] = []
            for cap in group.get("caps", []) or []:
                if not isinstance(cap, dict):
                    new_caps.append(cap)
                    continue
                raw_urn = cap.get("urn", "")
                if not raw_urn:
                    new_caps.append(cap)
                    continue
                try:
                    canonical = CapUrn.from_string(raw_urn).to_string()
                except Exception as e:
                    raise ProtocolError(f"advertises '{raw_urn}', which is no cap URN: {e}") from e
                new_cap = dict(cap)
                new_cap["urn"] = canonical
                new_caps.append(new_cap)
            new_group["caps"] = new_caps
            cap_groups_canonical.append(new_group)
        attachment_error = None
        if refused:
            ae_raw = item["attachment_error"]
            try:
                attachment_error = CartridgeAttachmentError(
                    kind=CartridgeAttachmentErrorKind(ae_raw["kind"]),
                    message=str(ae_raw["message"]),
                    detected_at_unix_seconds=int(ae_raw["detected_at_unix_seconds"]),
                )
            except (KeyError, TypeError, ValueError) as e:
                raise ProtocolError(f"cartridge '{item.get('id')}' has an `attachment_error` that cannot be read: {e!r}") from e

        # Optional runtime_stats.
        runtime_stats = None
        rs_raw = item.get("runtime_stats")
        if isinstance(rs_raw, dict):
            from capdag.bifaci.pools import PoolState
            pools_raw = rs_raw.get("pools")
            if not isinstance(pools_raw, dict):
                raise ProtocolError("runtime_stats.pools is required")
            runtime_stats = CartridgeRuntimeStats(
                pools={name: PoolState.from_dict(state) for name, state in pools_raw.items()},
                running=bool(rs_raw.get("running", False)),
                pid=rs_raw.get("pid"),
                active_request_count=int(rs_raw.get("active_request_count", 0)),
                peer_request_count=int(rs_raw.get("peer_request_count", 0)),
                memory_footprint_mb=int(rs_raw.get("memory_footprint_mb", 0)),
                memory_rss_mb=int(rs_raw.get("memory_rss_mb", 0)),
                last_heartbeat_unix_seconds=rs_raw.get("last_heartbeat_unix_seconds"),
                restart_count=int(rs_raw.get("restart_count", 0)),
                protocol_drops_total=rs_raw.get("protocol_drops_total"),
            )

        installed_cartridges.append(InstalledCartridgeRecord(
            registry_url=registry_url_raw,
            id=str(item.get("id", "")),
            channel=str(channel),
            version=str(item.get("version", "")),
            sha256=str(item.get("sha256", "")),
            cap_groups=cap_groups_canonical,
            attachment_error=attachment_error,
            runtime_stats=runtime_stats,
            declared_caps=[str(urn) for urn in item.get("declared_caps", [])],
        ))

    for cartridge in installed_cartridges:
        cartridge.cap_urns()  # raises on a cap that is no cap URN

    # Host-level protocol observability (L8): drops, routing-table sizes, GC
    # totals. Absent on initial capability advertisements — a per-republish
    # refresh, not a requirement — so its absence is not an error.
    host_protocol_stats: Optional[HostProtocolStats] = None
    hps_raw = parsed.get("host_protocol_stats")
    if isinstance(hps_raw, dict):
        host_protocol_stats = HostProtocolStats.from_dict(hps_raw)

    return _Announcement(discovered, installed_cartridges, host_protocol_stats)
