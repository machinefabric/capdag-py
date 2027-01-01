"""In-Process Cartridge Host — Direct dispatch to FrameHandler objects.

Sits where the cartridge host runtime sits (connected to a RelaySlave via a
local socket pair), but routes requests to in-process ``FrameHandler`` objects
instead of cartridge binaries.

Architecture::

    RelaySlave <-> InProcessCartridgeHost <-> Handler A (streaming frames)
                                         <-> Handler B (streaming frames)
                                         <-> Handler C (streaming frames)

The host does NOT accumulate data. On REQ, it spawns a handler (a thread) with
queues for frame I/O. All continuation frames (STREAM_START, CHUNK, STREAM_END,
END) are forwarded to the handler. The handler processes frames natively —
streaming or accumulating as it sees fit.

This is a faithful port of Rust ``bifaci::in_process_host``. The Python mirror
uses threads + blocking ``FrameReader``/``FrameWriter`` to match the existing
synchronous cartridge-host style, rather than tokio tasks.
"""

import json
import os
import queue
import sys
import threading
from abc import ABC, abstractmethod
from typing import Dict, List, Optional, Tuple

import cbor2

from capdag.bifaci.frame import (
    AttributionClass,
    Frame,
    FrameType,
    FlowKey,
    Limits,
    MessageId,
    SeqAssigner,
    compute_checksum,
    DEFAULT_MAX_CHUNK,
    DEFAULT_MAX_FRAME,
)
from capdag.bifaci.io import FrameReader, FrameWriter, ProtocolError, identity_nonce
from capdag.bifaci.cartridge_repo import CartridgeChannel
from capdag.bifaci.cartridge_address import CartridgeAddress, TARGET_CARTRIDGE_META, take_target_cartridge
from capdag.cap.caller import CapArgumentValue
from capdag.cap.definition import Cap
from capdag.urn.cap_urn import CapUrn, CapUrnError
from capdag.urn.media_urn import MediaUrn
from capdag.standard.caps import CAP_IDENTITY, identity_cap, identity_urn
from capdag.bifaci.cartridge_runtime import HandlerError, LabelRule, derive_response_media


# =============================================================================
# FRAME HANDLER
# =============================================================================


class FrameHandler(ABC):
    """Handler for streaming frame-based requests.

    Handlers receive input frames (STREAM_START, CHUNK, STREAM_END, END) via a
    queue and send response frames via a ResponseWriter. The host never
    accumulates — handlers decide how to process input (stream or accumulate).
    """

    @abstractmethod
    def handle_request(
        self,
        cap_urn: str,
        input_q: "queue.Queue",
        output: "ResponseWriter",
        peer: "PeerInvoker",
        network: "NetworkAccess",
    ) -> None:
        """Handle a streaming request.

        ``network`` is the host's live policy (12.2 §Policy): a handler that
        reaches the network asks it before every call.

        The REQ frame has already been consumed by the host. ``input_q`` yields:
        STREAM_START, CHUNK, STREAM_END (per argument stream), then END, then a
        sentinel ``None``. The handler MUST send a complete response: either
        response frames (STREAM_START + CHUNK(s) + STREAM_END + END) or an error
        (via ``output.emit_error()``).
        """
        ...


# =============================================================================
# RESPONSE WRITER
# =============================================================================


class ResponseWriter:
    """Wraps an output queue with automatic request_id and routing_id stamping.

    All frames sent via ResponseWriter get the correct request_id and routing_id
    for relay routing. Seq is left at 0 — the wire writer's SeqAssigner handles it.

    A response is labelled as a cartridge runtime labels it (13.2 §Response
    media labeling): by default with what the served cap's effect derives, and
    with a label the handler states only when it is inside the cap's declared
    output.
    """

    def __init__(
        self,
        request_id: MessageId,
        routing_id: Optional[MessageId],
        tx: "queue.Queue",
        max_chunk: int,
        served: CapUrn,
    ) -> None:
        self._request_id = request_id
        self._routing_id = routing_id
        self._tx = tx
        self._max_chunk = max_chunk
        #: The cap the request is served with.
        self._served = served

    def _response_label(self, label: Optional[MediaUrn]) -> str:
        """The label a response opens with: the default the served cap's
        effect derives, or `label` when the cap lets a handler state it.
        Raises ``HandlerError`` naming both labels when it may not."""
        default = derive_response_media(str(self._served))
        if label is None:
            return default
        LabelRule.for_main_output(self._served).check(default, label)
        return str(label)

    def send(self, frame: Frame) -> None:
        """Send a frame, stamping it with the request_id and routing_id."""
        frame.id = self._request_id
        frame.routing_id = self._routing_id
        frame.seq = 0  # SeqAssigner handles this
        self._tx.put(frame)

    @property
    def max_chunk(self) -> int:
        return self._max_chunk

    def emit_response(self, label: Optional[MediaUrn], data: bytes) -> None:
        """Send a complete data response: STREAM_START + CBOR-encoded CHUNK(s) +
        STREAM_END + END.

        `label` is what the handler states the data is; None sends the label
        the served cap's effect derives. A label the cap does not let the
        handler state (outside a declared cap's out=, or any label for an
        effect=none or effect=patch cap) sends ERR HANDLER_ERROR naming both
        labels, in place of the response."""
        try:
            media_urn = self._response_label(label)
        except HandlerError as refused:
            self.emit_error("HANDLER_ERROR", str(refused))
            return
        stream_id = "result"
        self.send(Frame.stream_start(MessageId(0), stream_id, media_urn, is_sequence=False))

        if not data:
            cbor_payload = cbor2.dumps(b"")
            self.send(
                Frame.chunk(
                    MessageId(0), stream_id, 0, cbor_payload, 0, compute_checksum(cbor_payload)
                )
            )
            self.send(Frame.stream_end(MessageId(0), stream_id, 1))
        else:
            chunks = [
                data[i : i + self._max_chunk]
                for i in range(0, len(data), self._max_chunk)
            ]
            for i, chunk_data in enumerate(chunks):
                cbor_payload = cbor2.dumps(chunk_data)
                self.send(
                    Frame.chunk(
                        MessageId(0),
                        stream_id,
                        0,
                        cbor_payload,
                        i,
                        compute_checksum(cbor_payload),
                    )
                )
            self.send(Frame.stream_end(MessageId(0), stream_id, len(chunks)))

        self.send(Frame.end_ok(MessageId(0), None))

    def emit_error(self, code: str, message: str) -> None:
        """Send an error response."""
        self.send(Frame.err(MessageId(0), code, AttributionClass.INTERNAL, message))


# =============================================================================
# PEER INVOCATION FOR IN-PROCESS HANDLERS
# =============================================================================


class PeerInvoker(ABC):
    """Allows in-process handlers to invoke other caps via the host."""

    @abstractmethod
    def call(self, cap_urn: str) -> "queue.Queue":
        """Invoke a cap on the host; returns a queue of response frames."""
        ...


class _PendingPeerRequest:
    def __init__(self, sender: "queue.Queue", origin_request_id: MessageId) -> None:
        self.sender = sender
        self.origin_request_id = origin_request_id


class InProcessPeerInvoker(PeerInvoker):
    """PeerInvoker implementation for in-process handlers.

    Sends REQ frames through the host's write queue (same queue used for
    handler responses). The host's main read loop routes response frames back
    to this call's receiver via the pending_requests map.
    """

    def __init__(
        self,
        write_tx: "queue.Queue",
        pending_requests: Dict[MessageId, _PendingPeerRequest],
        pending_lock: threading.Lock,
        origin_request_id: MessageId,
        max_chunk: int,
    ) -> None:
        self._write_tx = write_tx
        self._pending = pending_requests
        self._pending_lock = pending_lock
        self._origin_request_id = origin_request_id
        self._max_chunk = max_chunk

    def call(self, cap_urn: str) -> "queue.Queue":
        request_id = MessageId.new_uuid()
        receiver: "queue.Queue" = queue.Queue()

        with self._pending_lock:
            self._pending[request_id] = _PendingPeerRequest(
                receiver, self._origin_request_id
            )

        req_frame = Frame.req(request_id, cap_urn, b"", "application/cbor")
        meta = dict(req_frame.meta or {})
        meta["parent_rid"] = self._origin_request_id.to_cbor()
        req_frame.meta = meta
        self._write_tx.put(req_frame)
        return receiver


# =============================================================================
# INPUT ACCUMULATION UTILITY
# =============================================================================


INPUT_ENDED_WITHOUT_END = (
    "the request's input ended before its END: the request was cancelled or its "
    "connection closed"
)
"""Why a request's input stopped before its END: the host closed it, because
the request was cancelled or the connection ended. Its arguments are
incomplete, and answering them would answer a request that no longer exists."""


def accumulate_input(input_q: "queue.Queue") -> Tuple[List[CapArgumentValue], Optional[dict]]:
    """Accumulate all input streams from a frame queue into CapArgumentValues.

    Reads frames until END. CBOR-decodes chunk payloads to extract raw bytes.
    Returns ``(args, meta)`` where ``meta`` is the stream metadata from the
    first input stream's STREAM_START frame. Raises ValueError on CBOR decode
    failure (protocol violation), and when the input does not reach its END:
    an ERR from upstream, or the host closing the input because the request
    was cancelled or its connection ended. Incomplete input is never returned
    as if it were the request's arguments.
    """
    streams: List[Tuple[str, str, bytearray]] = []  # (stream_id, media_urn, data)
    active: Dict[str, int] = {}
    request_meta: Optional[dict] = None

    while True:
        frame = input_q.get()
        if frame is None:
            raise ValueError(INPUT_ENDED_WITHOUT_END)
        ft = frame.frame_type
        if ft == FrameType.STREAM_START:
            sid = frame.stream_id or ""
            media_urn = frame.media_urn or ""
            if request_meta is None:
                request_meta = frame.meta
            idx = len(streams)
            streams.append((sid, media_urn, bytearray()))
            active[sid] = idx
        elif ft == FrameType.CHUNK:
            sid = frame.stream_id or ""
            if sid in active:
                idx = active[sid]
                if frame.payload is not None:
                    try:
                        value = cbor2.loads(frame.payload)
                    except Exception as e:
                        raise ValueError(
                            f"chunk payload is not valid CBOR (stream={sid}, "
                            f"{len(frame.payload)} bytes): {e}"
                        )
                    if isinstance(value, bytes):
                        streams[idx][2].extend(value)
                    elif isinstance(value, str):
                        streams[idx][2].extend(value.encode("utf-8"))
                    else:
                        raise ValueError(
                            f"unexpected CBOR type in chunk payload: {type(value)}"
                        )
        elif ft == FrameType.STREAM_END:
            pass
        elif ft == FrameType.END:
            break
        elif ft == FrameType.ERR:
            raise ValueError(
                "the request failed upstream before its input was complete: "
                f"{frame.error_code()}: {frame.error_message()}"
            )
        # ignore other frame types

    args = [
        CapArgumentValue(media_urn=media_urn, value=bytes(data))
        for (_, media_urn, data) in streams
    ]
    return args, request_meta


# =============================================================================
# BUILT-IN IDENTITY HANDLER
# =============================================================================


class IdentityHandler(FrameHandler):
    """Identity handler: raw byte passthrough (no CBOR decode/encode).

    Echoes all accumulated chunk payloads back as-is. This is the protocol-level
    identity verification — it proves the transport works end-to-end.
    """

    def handle_request(self, cap_urn, input_q, output, peer, network):
        data = bytearray()
        while True:
            frame = input_q.get()
            if frame is None:
                # Input that stopped before its END belongs to a request that
                # was cancelled or whose connection closed: nothing to answer.
                return
            if frame.frame_type == FrameType.CHUNK:
                if frame.payload is not None:
                    data.extend(frame.payload)
            elif frame.frame_type == FrameType.END:
                break
            elif frame.frame_type == FrameType.ERR:
                # The request failed upstream: it is over, and has no answer.
                return
            # STREAM_START, STREAM_END — skip

        # Echo back as a single stream (raw bytes, no CBOR encode)
        stream_id = "identity"
        output.send(Frame.stream_start(MessageId(0), stream_id, "media:", is_sequence=False))
        payload = bytes(data)
        output.send(
            Frame.chunk(MessageId(0), stream_id, 0, payload, 0, compute_checksum(payload))
        )
        output.send(Frame.stream_end(MessageId(0), stream_id, 1))
        output.send(Frame.end_ok(MessageId(0), None))


# =============================================================================
# IN-PROCESS CARTRIDGE HOST
# =============================================================================


class _HandlerEntry:
    def __init__(self, name: str, caps: List[Cap], handler: FrameHandler) -> None:
        self.name = name
        self.caps = caps
        self.handler = handler


class InProcessHostIdentity:
    """Identity values an ``InProcessCartridgeHost`` advertises in its
    RelayNotify payload.

    The host has no on-disk cartridge directory, so the embedding application
    must supply the same four-tuple identity (``registry_url``, ``channel``,
    ``id``, ``version``) it would have read from a cartridge.json — plus a
    content-derived ``sha256`` so the engine treats the in-process cartridge
    indistinguishably from any other installed cartridge.
    """

    def __init__(
        self,
        registry_url: Optional[str],
        channel: CartridgeChannel,
        id: str,
        version: str,
        sha256: str,
    ) -> None:
        self.registry_url = registry_url
        self.channel = channel
        self.id = id
        self.version = version
        self.sha256 = sha256

    def address(self) -> CartridgeAddress:
        """The address the switch names this host's cartridge by."""
        return CartridgeAddress(
            registry_url=self.registry_url,
            channel=CartridgeChannel(self.channel),
            id=self.id,
            version=self.version,
            sha256=self.sha256,
        )

    @classmethod
    def for_test(cls, id: str) -> "InProcessHostIdentity":
        """Identity values for unit/integration tests. Carries a fixed-bytes
        sha256 so the engine's non-empty-hash assertion passes; channel and
        version are stable test defaults."""
        return cls(
            registry_url=None,
            channel=CartridgeChannel.RELEASE,
            id=id,
            version="0.0.0-test",
            sha256="0" * 64,
        )


def _in_process_pool_states(cap_urns: List[str], configured: Dict[str, int]):
    """The host's full pool-state map: one at-rest singleton per advertised
    cap plus the mandatory ``all`` pool. In-process handlers are
    thread-backed with no fixed concurrency ceiling, so every capacity is 0
    (unlimited) and nothing ever queues; ``configured`` carries the
    operator overlay delivered via heartbeat probes (the ENGINE's admission
    enforces it). (matches Rust pool_states_snapshot)"""
    from capdag.bifaci.pools import POOL_ALL, PoolState

    states: Dict[str, PoolState] = {}
    for cap_urn in cap_urns:
        states[cap_urn] = PoolState(configured=configured.get(cap_urn, 0))
    states[POOL_ALL] = PoolState(
        configured=configured.get(POOL_ALL, 0), caps=list(cap_urns)
    )
    return states


class InProcessCartridgeHost:
    """A cartridge host that dispatches to in-process FrameHandler objects.

    Speaks the Frame protocol to a RelaySlave, but routes requests to
    ``FrameHandler`` objects via frame queues — no accumulation at the host
    level, handlers own the streaming.
    """

    def __init__(
        self,
        identity: InProcessHostIdentity,
        handlers: List[Tuple[str, List[Cap], FrameHandler]],
    ) -> None:
        self.identity = identity
        self.handlers = [
            _HandlerEntry(name, caps, handler) for (name, caps, handler) in handlers
        ]

    def build_manifest(self) -> bytes:
        """Build the aggregate RelayNotify manifest payload.

        Assembles one installed-cartridge entry from the host's identity and
        puts every handler-contributed cap into its lone cap group. The wire
        format is symmetric with out-of-process hosts.
        """
        # Collect all handler caps; prepend the identity cap exactly once.
        identity = identity_urn()
        caps: List[Cap] = [identity_cap()]
        for entry in self.handlers:
            for cap in entry.caps:
                if not cap.urn.is_equivalent(identity):
                    caps.append(cap)
        cap_urn_list = [cap.urn.to_string() for cap in caps]

        cartridge = {
            "registry_url": self.identity.registry_url,
            "id": self.identity.id,
            "channel": self.identity.channel.value
            if hasattr(self.identity.channel, "value")
            else str(self.identity.channel),
            "version": self.identity.version,
            "sha256": self.identity.sha256,
            "cap_groups": [
                {
                    "name": self.identity.id,
                    "caps": [cap.to_dict() for cap in caps],
                    "adapter_urns": [],
                }
            ],
            "attachment_error": None,
            "runtime_stats": {
                "running": True,
                # In-process handlers are task-backed and have no fixed
                # concurrency ceiling: every pool is unlimited, at rest at
                # manifest-build time (see ``bifaci.pools``).
                "pools": {
                    name: state.to_dict()
                    for name, state in _in_process_pool_states(cap_urn_list, {}).items()
                },
                "pid": os.getpid(),
                "active_request_count": 0,
                "peer_request_count": 0,
                "memory_footprint_mb": 0,
                "memory_rss_mb": 0,
                "restart_count": 0,
            },
        }
        # Its handlers are all there is, and were given to it.
        payload = {"discovered": True, "installed_cartridges": [cartridge]}
        return json.dumps(payload).encode("utf-8")

    @staticmethod
    def registered_caps(handlers: List[_HandlerEntry]) -> Tuple[List[CapUrn], List[int]]:
        """Every handler's caps as parsed values, in handler order and then
        each handler's cap order, with the owning handler's index at the same
        position."""
        caps: List[CapUrn] = []
        owners: List[int] = []
        for idx, entry in enumerate(handlers):
            for cap in entry.caps:
                caps.append(cap.urn)
                owners.append(idx)
        return caps, owners

    @staticmethod
    def find_handler_for_cap(
        caps: List[CapUrn], owners: List[int], request: CapUrn
    ) -> Optional[Tuple[int, CapUrn]]:
        """The index of the handler that serves ``request`` and the cap it
        serves it with, or None.

        The proved selection (``CapUrn.select``): least ranking key; of equal
        keys, the first registered.
        """
        i = CapUrn.select(caps, request)
        return None if i is None else (owners[i], caps[i])

    def run(self, local_read, local_write) -> None:
        """Run the host. Returns when the local connection closes.

        ``local_read`` / ``local_write`` connect to the RelaySlave's local side.
        """
        reader = FrameReader(local_read)
        address = self.identity.address()

        # Advertised caps (canonical URNs) — the singleton pool roster — and
        # the operator ``configured`` overlay delivered via heartbeat probes
        # (see ``bifaci.pools``).
        advertised_caps: List[str] = [CAP_IDENTITY]
        for entry in self.handlers:
            for cap in entry.caps:
                cap_urn = cap.urn.to_string()
                if cap_urn not in advertised_caps:
                    advertised_caps.append(cap_urn)
        configured_overlay: Dict[str, int] = {}

        # Writer runs in a separate thread with a SeqAssigner.
        write_tx: "queue.Queue" = queue.Queue()

        def writer_loop():
            # The cartridge runtime's terminal gate: whether a frame is
            # written, and whether it ends its flow, is the proved model's
            # decision (L4). A handler still emitting after a Cancel's ERR, or
            # a Cancel arriving after the handler's END, produces
            # post-terminal frames, and those are suppressed, never written.
            from capdag.bifaci.cartridge_runtime import write_gated
            from capdag.bifaci.stats import StragglerCounters, TerminatedFlows

            writer = FrameWriter(local_write)
            seq_assigner = SeqAssigner()
            terminated = TerminatedFlows(1024)
            stragglers = StragglerCounters()
            while True:
                frame = write_tx.get()
                if frame is None:
                    break
                try:
                    write_gated(frame, writer, seq_assigner, terminated, stragglers)
                except Exception:
                    break

        writer_thread = threading.Thread(target=writer_loop, daemon=True)
        writer_thread.start()

        # Send initial RelayNotify with aggregate caps.
        manifest = self.build_manifest()
        limits = Limits(DEFAULT_MAX_FRAME, DEFAULT_MAX_CHUNK)
        write_tx.put(
            Frame.relay_notify(manifest, limits.max_frame, limits.max_chunk)
        )

        caps, owners = self.registered_caps(self.handlers)

        # request_id -> input queue for forwarding frames to handler.
        active: Dict[MessageId, "queue.Queue"] = {}
        handler_threads: Dict[MessageId, threading.Thread] = {}

        # peer_rid -> pending peer request (shared with InProcessPeerInvoker).
        pending_peer_requests: Dict[MessageId, _PendingPeerRequest] = {}
        pending_lock = threading.Lock()

        identity_handler: FrameHandler = IdentityHandler()
        max_chunk = limits.max_chunk
        # The switch's latest policy (12.2 §Policy), read live by every
        # handler; empty until the switch sends the first.
        from capdag.bifaci.cartridge_runtime import NetworkAccess
        from capdag.bifaci.policy import LivePolicy

        policy = LivePolicy()

        try:
            while True:
                frame = reader.read()
                if frame is None:
                    break

                ft = frame.frame_type

                if ft == FrameType.REQ:
                    rid = frame.id
                    xid = frame.routing_id
                    cap_urn = frame.cap
                    if cap_urn is None:
                        err = Frame.err(
                            rid, "PROTOCOL_ERROR", AttributionClass.INTERNAL, "REQ missing cap URN"
                        )
                        err.routing_id = xid
                        write_tx.put(err)
                        continue

                    try:
                        parsed_cap = CapUrn.from_string(cap_urn)
                    except CapUrnError as e:
                        err = Frame.err(
                            rid, "INVALID_REQUEST", AttributionClass.INTERNAL,
                            f"REQ cap '{cap_urn}' is no cap URN: {e}",
                        )
                        err.routing_id = xid
                        write_tx.put(err)
                        continue

                    # The switch addresses every call to a cartridge, the
                    # identity probe included; this host is one, and serves
                    # only calls addressed to it. A REQ naming none, or naming
                    # one in words that are no address, did not come from a
                    # switch.
                    refusal = None
                    try:
                        target, named = take_target_cartridge(frame)
                    except ValueError as e:
                        refusal = (
                            "PROTOCOL_VIOLATION",
                            f"request for '{cap_urn}' {e}: the switch addresses every call to its cartridge",
                        )
                    else:
                        if not named:
                            refusal = (
                                "PROTOCOL_VIOLATION",
                                f"request for '{cap_urn}' names no cartridge ('{TARGET_CARTRIDGE_META}'): "
                                "the switch addresses every call to its cartridge",
                            )
                        elif target != address:
                            refusal = (
                                "CARTRIDGE_NOT_FOUND",
                                f"Cartridge '{target}' not found on this host",
                            )
                    if refusal is not None:
                        code, message = refusal
                        attribution = (
                            AttributionClass.ENVIRONMENT
                            if code == "CARTRIDGE_NOT_FOUND"
                            else AttributionClass.INTERNAL
                        )
                        err = Frame.err(rid, code, attribution, message)
                        err.routing_id = xid
                        write_tx.put(err)
                        continue

                    # The identity cap, by equivalence.
                    is_identity = parsed_cap.is_equivalent(identity_urn())
                    # Nothing but the identity check is served before the
                    # switch's policy (12.2 §Policy): the switch sends one
                    # before anything it routes.
                    if not is_identity and policy.current() is None:
                        err = Frame.err(
                            rid, "PROTOCOL_VIOLATION", AttributionClass.INTERNAL,
                            f"request for '{cap_urn}' arrived before the switch sent its policy",
                        )
                        err.routing_id = xid
                        write_tx.put(err)
                        continue
                    if is_identity:
                        handler = identity_handler
                        served = identity_urn()
                    else:
                        found = self.find_handler_for_cap(caps, owners, parsed_cap)
                        if found is None:
                            # No registered handler for a dispatched cap is
                            # a deployment mismatch — Environment.
                            err = Frame.err(
                                rid, "NO_HANDLER", AttributionClass.ENVIRONMENT,
                                f"no handler for cap: {cap_urn}"
                            )
                            err.routing_id = xid
                            write_tx.put(err)
                            continue
                        idx, served = found
                        handler = self.handlers[idx].handler

                    input_q: "queue.Queue" = queue.Queue()
                    active[rid] = input_q

                    peer = InProcessPeerInvoker(
                        write_tx, pending_peer_requests, pending_lock, rid, max_chunk
                    )
                    output = ResponseWriter(rid, xid, write_tx, max_chunk, served)

                    def run_handler(h=handler, c=cap_urn, iq=input_q, o=output, p=peer,
                                    n=NetworkAccess(policy)):
                        h.handle_request(c, iq, o, p, n)

                    t = threading.Thread(target=run_handler, daemon=True)
                    handler_threads[rid] = t
                    t.start()

                elif ft in (
                    FrameType.STREAM_START,
                    FrameType.CHUNK,
                    FrameType.STREAM_END,
                    FrameType.LOG,
                ):
                    if frame.id in active:
                        active[frame.id].put(frame)
                        continue
                    with pending_lock:
                        pr = pending_peer_requests.get(frame.id)
                    if pr is not None:
                        pr.sender.put(frame)

                elif ft == FrameType.END:
                    if frame.id in active:
                        rid = frame.id
                        active[rid].put(frame)
                        active[rid].put(None)  # sentinel: no more input
                        del active[rid]
                        handler_threads.pop(rid, None)
                        continue
                    with pending_lock:
                        pr = pending_peer_requests.pop(frame.id, None)
                    if pr is not None:
                        pr.sender.put(frame)

                elif ft == FrameType.ERR:
                    if frame.id in active:
                        rid = frame.id
                        active[rid].put(frame)
                        active[rid].put(None)
                        del active[rid]
                        handler_threads.pop(rid, None)
                        continue
                    with pending_lock:
                        pr = pending_peer_requests.pop(frame.id, None)
                    if pr is not None:
                        pr.sender.put(frame)

                elif ft == FrameType.POLICY:
                    # The switch's policy: every handler reads it live.
                    try:
                        policy.set(frame.host_policy())
                    except ValueError as e:
                        raise ProtocolError(str(e)) from None

                elif ft == FrameType.CLOSE_STREAM:
                    # An in-process handler holds no live feed taps: a CloseStream
                    # has nothing to close and never aborts the request — it is
                    # logged and the request continues.
                    print(
                        f"[InProcessHost] CloseStream for request {frame.id} with no live feed "
                        "— nothing to close, request continues",
                        file=sys.stderr,
                    )

                elif ft == FrameType.CANCEL:
                    target_rid = frame.id
                    xid = frame.routing_id
                    # The attribution rides in meta like an ERR's; an
                    # unattributed Cancel is still a cancel.
                    reason = frame.cancel_reason()
                    assert reason is not None

                    # Terminal ERR in the cancel's own attribution, queued
                    # BEFORE the handler learns of the cancel: a handler that
                    # saw its input close first could fail and queue its own
                    # ERR ahead of this one, and the cancel's attribution
                    # would be the frame suppressed. Whatever the stopping
                    # handler emits after it — or the whole ERR, when the
                    # handler had already sent its END — is a post-terminal
                    # frame the writer suppresses (L4).
                    err = Frame.err(
                        target_rid,
                        reason.terminal_code(),
                        reason.terminal_class(),
                        reason.terminal_message(),
                    )
                    err.routing_id = xid
                    write_tx.put(err)

                    if target_rid in active:
                        # Signal handler input is done.
                        active[target_rid].put(None)
                        del active[target_rid]
                    handler_threads.pop(target_rid, None)

                    with pending_lock:
                        to_cancel = [
                            rid
                            for rid, pr in pending_peer_requests.items()
                            if pr.origin_request_id == target_rid
                        ]
                        for peer_rid in to_cancel:
                            del pending_peer_requests[peer_rid]
                            write_tx.put(Frame.cancel(peer_rid, reason))

                elif ft == FrameType.HEARTBEAT:
                    # The heartbeat is the capacity CONFIG channel (see the
                    # cartridge runtime): a probe may carry the operator's
                    # desired ``configured`` values. Validate the whole
                    # batch against the pool roster first — an unknown pool
                    # refuses it all with an ERR naming it.
                    from capdag.bifaci.pools import (
                        META_POOLS,
                        POOL_ALL,
                        decode_desired,
                        encode_pool_states,
                    )
                    desired_bytes = frame.desired_capacity_bytes()
                    if desired_bytes is not None:
                        refusal = None
                        try:
                            desired = decode_desired(desired_bytes)
                        except ValueError as decode_err:
                            refusal = str(decode_err)
                            desired = {}
                        if refusal is None:
                            for name in desired:
                                if name != POOL_ALL and name not in advertised_caps:
                                    refusal = f"unknown pool '{name}'"
                                    break
                        if refusal is not None:
                            err = Frame.err(
                                frame.id,
                                "UNKNOWN_POOL",
                                AttributionClass.INTERNAL,
                                f"desired capacities refused: {refusal}",
                            )
                            write_tx.put(err)
                            continue
                        configured_overlay.update(desired)
                    response = Frame.heartbeat(frame.id)
                    response.meta = {
                        META_POOLS: encode_pool_states(
                            _in_process_pool_states(advertised_caps, configured_overlay)
                        )
                    }
                    write_tx.put(response)

                # else: RelayNotify, RelayState, etc. — not expected from relay side
        finally:
            # Drop all active channels to signal handlers to exit.
            for q in active.values():
                q.put(None)
            active.clear()
            # Stop writer thread.
            write_tx.put(None)
            writer_thread.join(timeout=2)
