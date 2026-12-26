"""Cartridge Runtime - Unified I/O handling for cartridge binaries

The CartridgeRuntime provides a unified interface for cartridge binaries to handle
cap invocations. Cartridges register handlers for caps they provide, and the
runtime handles all I/O mechanics:

- **Automatic mode detection**: CLI mode vs Cartridge CBOR mode
- CBOR frame encoding/decoding (Cartridge mode)
- CLI argument parsing from cap definitions (CLI mode)
- Handler routing by cap URN
- Real-time streaming response support
- HELLO handshake for limit negotiation
- **Multiplexed concurrent request handling**

# Invocation Modes

- **No CLI arguments**: Cartridge CBOR mode - HELLO handshake, REQ/RES frames via stdin/stdout
- **Any CLI arguments**: CLI mode - parse args based on cap definitions

# Example

```python
from capdag import CartridgeRuntime, CapManifest

def main():
    manifest = build_manifest()  # Your manifest with caps
    runtime = CartridgeRuntime.with_manifest(manifest)

    def my_handler(request, emitter, peer):
        emitter.emit_status("processing", "Starting work...")
        # Do work, emit chunks in real-time
        emitter.emit_bytes(b"partial result")
        # Return final result
        return b"final result"

    runtime.register_raw("cap:in=*;my-op;out=*", my_handler)

    # runtime.run() automatically detects CLI vs Cartridge CBOR mode
    runtime.run()
```
"""

import math
import sys
import os
import json
import io
import logging
import asyncio
import threading
import time
import queue
import glob
from enum import Enum
from pathlib import Path
from typing import Callable, Protocol, Optional, Dict, List, Any, Tuple
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import cbor2

from ops import Op, OpMetadata, DryContext, WetContext, ExecutionFailedError

from capdag.bifaci import cartridge_log, host_watch
from capdag.bifaci.frame import (
    Frame, FrameType, Limits, MessageId, DEFAULT_MAX_FRAME, DEFAULT_MAX_CHUNK,
    DEFAULT_INITIAL_CREDIT, CreditDirection, DropReason, AttributionClass,
    compute_checksum, verify_chunk_checksum, SeqAssigner, FlowKey,
)
from capdag.bifaci.io import handshake_accept, FrameReader, FrameWriter, CborError, ProtocolError
from capdag.bifaci.policy import (
    HostPolicy, LivePolicy, NetworkPolicy, Reach, NETWORK_POLICY_CODE, NETWORK_POLICY_UNSET_CODE,
)
from capdag.bifaci.credit import CreditGate, CreditRouter, CreditClosed, CreditWindow
from capdag.bifaci.request_state import ReceivedFlow
from capdag.bifaci.stats import (
    DropCounters,
    DropSnapshot,
    StragglerCounters,
    StragglerSnapshot,
    TerminatedFlows,
)
from capdag.cap.caller import CapArgumentValue
from capdag.cap.definition import ArgSource, Cap, CapArg, CapOutput, CliFlagSource, OUTPUT_CARRIES_INPUT
from capdag.urn.cap_urn import CapEffect, CapUrn, CapUrnError as CapUrnParseError
from capdag.bifaci.manifest import CapManifest
from capdag.urn.media_urn import MediaUrn, MediaUrnError, MEDIA_FILE_PATH, MEDIA_IDENTITY, MEDIA_VOID

# The runtime's own log: a LOG frame of the request it is made for, and
# nowhere outside one (cartridge_log).
_log = logging.getLogger(__name__)

#: How long a cartridge whose host has gone (its stdin closed, or the host's
#: process ended) waits for its cancelled handlers to return before it exits
#: (docs 13.1, "When the host goes"). (matches the reference's HOST_GONE_GRACE)
HOST_GONE_GRACE = 2.0


class RuntimeError(Exception):
    """Errors that can occur in the cartridge runtime"""

    def attribution_class(self) -> AttributionClass:
        """The failure class this error DECLARES (docs/failure-taxonomy.md).
        `ClassifiedError` carries its origin's declaration; a `RemoteError`
        carries the class the PEER's frame declared; everything else is
        INTERNAL — unclassified means "ours", never a guess."""
        return AttributionClass.INTERNAL

    def failure_code(self) -> Optional[str]:
        """The machine-readable code declared at the emit source, when carried."""
        return None

    def failure_arg_urn(self) -> Optional[str]:
        """The media URN of the argument the failure is attributed to,
        declared at the emit source (docs/failure-taxonomy.md); None when
        the failure carries no attribution."""
        return None

    def failure_hint(self) -> Optional[str]:
        """What a person does next, when the emit source said — or, for a
        peer's error forwarded unchanged, when the peer's ERR said. None
        everywhere else — never a guess."""
        return None

    def failure_reason(self) -> str:
        """The LEAF human reason — the origin's own message for classified
        failures, the exception text otherwise."""
        return str(self)


class CborRuntimeError(RuntimeError):
    """CBOR error"""
    pass


class IoRuntimeError(RuntimeError):
    """I/O error"""
    pass


class NoHandlerError(RuntimeError):
    """No handler registered for cap"""
    pass


class HandlerError(RuntimeError):
    """Handler error"""
    pass


class ClassifiedError(RuntimeError):
    """A handler failure carrying its FULL identity: the machine-readable
    code the cartridge's typed error declares (`error_code()`-style), the
    failure class it declares (whose problem it is), the human message, and
    — when the failure is attributed to a specific argument — the media URN
    of that argument, declared at the emit source. Handlers raise this
    instead of folding the code into message text; the ERR frame carries the
    declared fields to the engine (docs/failure-taxonomy.md). Untyped
    failures stay `HandlerError` and classify as INTERNAL at the frame
    boundary. `hint` is what a person does next — the command that brings
    what is missing — when the emit source can say; it rides the ERR frame's
    hint. (matches Rust RuntimeError::Classified)
    """

    def __init__(self, code: str, attribution_class: AttributionClass, message: str,
                 arg_urn: Optional[str] = None, hint: Optional[str] = None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.declared_class = attribution_class
        self.message = message
        self.arg_urn = arg_urn
        self.hint = hint

    def attribution_class(self) -> AttributionClass:
        return self.declared_class

    def failure_code(self) -> Optional[str]:
        return self.code

    def failure_arg_urn(self) -> Optional[str]:
        return self.arg_urn

    def failure_hint(self) -> Optional[str]:
        return self.hint

    def failure_reason(self) -> str:
        return self.message


class CapUrnError(RuntimeError):
    """Cap URN parse error"""
    pass


class DeserializeError(RuntimeError):
    """Deserialization error"""
    pass


class SerializeError(RuntimeError):
    """Serialization error"""
    pass


class PeerRequestError(RuntimeError):
    """Peer request error"""
    pass


def wire_progress(progress: float) -> float:
    """The progress value a sender puts on a progress LOG: `progress` clamped
    to [0, 1], as a handler's own arithmetic can land a hair outside it. NaN
    is refused: it is no amount of progress, and a receiver refuses it.
    Mirrors the reference's `wire_progress`."""
    if math.isnan(progress):
        raise ValueError(
            "the handler reported a progress of NaN: progress is a number within [0, 1]"
        )
    return min(1.0, max(0.0, float(progress)))


class PeerResponseError(RuntimeError):
    """Peer response error"""
    pass


class CliError(RuntimeError):
    """CLI error"""
    pass


class MissingArgumentError(RuntimeError):
    """Missing required argument"""
    pass


class UnknownSubcommandError(RuntimeError):
    """Unknown subcommand"""
    pass


class UnknownOutputError(RuntimeError):
    """A handler asked for an output its cap does not declare: the definition
    and the handler disagree about what the cap produces."""

    def __init__(self, cap_urn: str, output: str) -> None:
        self.cap_urn = cap_urn
        self.output = output
        super().__init__(f"Cap '{cap_urn}' declares no output '{output}'")


class ManifestError(RuntimeError):
    """Manifest error"""
    pass


# =============================================================================
# WRITER-THREAD TERMINAL GATE (L4) — suppress benign post-terminal stragglers
# =============================================================================

class GatedWrite(str, Enum):
    """Outcome of pushing one frame through the terminal gate + writer.

    ``SUPPRESSED_STRAGGLER``: a flow frame arrived at the writer after its
    flow's END/ERR was written — the benign detached-sender race (a
    keepalive tick or late emitter crossing the terminal). Suppressed and
    counted as a straggler, indicated as benign: nothing went wrong.

    (matches Rust cartridge_runtime::GatedWrite — WriterDead has no Python
    counterpart: a failed write raises instead, since callers in this mirror
    already handle write failures via exceptions rather than a sentinel.)
    """
    WRITTEN = "written"
    SUPPRESSED_STRAGGLER = "suppressed_straggler"


# Scalar-stream write coalescing: cap on BYTES buffered before an emission
# forces a flush (mirrors the Rust COALESCE_MAX_BYTES).
COALESCE_MAX_BYTES = 4096

# Scalar-stream write coalescing: oldest buffered byte AGE (seconds) that
# forces a flush on the next emission (mirrors the Rust COALESCE_MAX_AGE).
COALESCE_MAX_AGE_SECONDS = 0.020


class CoalesceBuf:
    """Shared write-coalescing buffer for one SCALAR stream (mirrors the Rust
    ``CoalesceBuf``).

    Chunk boundaries on a scalar stream are non-semantic — every receiver
    decodes each CHUNK payload as one CBOR bytes value and concatenates the
    inner bytes — so folding many small emissions into one chunk is invisible
    to consumers while dividing frame count, credit traffic, and the relay's
    per-frame work by the batch factor. Sequence streams are NEVER coalesced:
    their chunk runs delimit items. Nothing is ever dropped: ``close()``
    flushes before STREAM_END, and every non-bytes emission flushes first so
    ordering within the stream is preserved.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buf = bytearray()
        self._oldest: Optional[float] = None

    def append(self, data: bytes) -> Optional[bytes]:
        """Append ``data``; returns a batch that is DUE (size or age
        threshold crossed) and must be sent now, or None while the batch is
        still accumulating."""
        with self._lock:
            if not self._buf:
                self._oldest = time.monotonic()
            self._buf.extend(data)
            aged = (
                self._oldest is not None
                and time.monotonic() - self._oldest >= COALESCE_MAX_AGE_SECONDS
            )
            if len(self._buf) >= COALESCE_MAX_BYTES or aged:
                batch = bytes(self._buf)
                self._buf = bytearray()
                self._oldest = None
                return batch
            return None

    def take(self) -> Optional[bytes]:
        """Take whatever is buffered, unconditionally. The
        flush/close/ordering-barrier primitive."""
        with self._lock:
            if not self._buf:
                return None
            batch = bytes(self._buf)
            self._buf = bytearray()
            self._oldest = None
            return batch


def write_gated(
    frame: Frame,
    writer: "FrameWriter",
    seq_assigner: SeqAssigner,
    terminated: TerminatedFlows,
    stragglers: StragglerCounters,
) -> GatedWrite:
    """Write one frame through the terminal gate (L4).

    Once a flow's END/ERR has been written, any later flow frame for the
    same FlowKey is a BENIGN post-terminal straggler: it is suppressed and
    counted as such (never a drop — nothing went wrong), never written.
    This is the single point where wire order is decided, so gating here
    deterministically closes every detached-sender race (ProgressSender,
    keepalive tickers) — mirrors Rust's `write_gated` free function exactly,
    adapted to the mirror's synchronous single-writer-lock design (there is
    no separate writer *thread* here — `SyncFrameWriter.write()` IS the
    writer-thread equivalent, called from whichever handler thread is
    emitting).

    Raises whatever `writer.write()` raises on I/O failure — the caller's
    existing exception handling covers that path.
    """
    from capdag import _formal

    # Whether the frame is written, and whether writing it ends the flow, is
    # the proved model's decision (formal/CapDAG/Bifaci/Request.lean).
    key = FlowKey.from_frame(frame)
    decision = _formal.write(terminated.contains(key), frame.frame_type.model())
    if isinstance(decision, _formal.WriteSuppress):
        # Counted, never logged: a log made here, inside a request, would be
        # a LOG frame on the flow that just ended, suppressed in turn.
        stragglers.record(frame.frame_type)
        return GatedWrite.SUPPRESSED_STRAGGLER

    if not isinstance(decision, _formal.WriteSend):
        raise RuntimeError(f"BUG: unknown answer to a write: {decision!r}")

    seq_assigner.assign(frame)
    writer.write(frame)
    if decision.ends:
        seq_assigner.remove(key)
        terminated.insert(key)
    return GatedWrite.WRITTEN


class SyncFrameWriter:
    """Thread-safe frame writer with centralized SeqAssigner and the L4
    writer-terminal gate.

    All frames pass through the SeqAssigner before writing, ensuring
    monotonically increasing seq per flow (RID + optional XID). This matches
    the Rust cartridge_runtime writer thread with SeqAssigner and Go's
    syncFrameWriter — extended for protocol v4 with the terminal gate
    (post-terminal flow frames are dropped and counted, never written) and
    counted drops on write failure (L8): a send on a dead writer is a counted
    `channel_closed` drop, never a silent loss, even for callers that ignore
    the outcome.
    """

    def __init__(
        self,
        writer: FrameWriter,
        drops: Optional[DropCounters] = None,
        stragglers: Optional[StragglerCounters] = None,
    ):
        self._writer = writer
        self._lock = threading.Lock()
        self._seq_assigner = SeqAssigner()
        self._terminated = TerminatedFlows(1024)
        self.drops = drops if drops is not None else DropCounters()
        # Benign post-terminal stragglers suppressed by the gate (L4) —
        # never drops, nothing went wrong.
        self.stragglers = stragglers if stragglers is not None else StragglerCounters()

    def write(self, frame: Frame) -> GatedWrite:
        """Write a frame with centralized seq assignment (thread-safe),
        gated against post-terminal flow frames (L4).

        A write failure (e.g. broken pipe) is a counted `channel_closed`
        drop (L8) before the exception propagates — callers that swallow the
        exception (fire-and-forget best-effort sends) still get it counted.
        Nothing here is logged: inside a request a log is a LOG frame written
        through this writer, so a failure to write a frame never makes one,
        and the lock is never asked for again by the thread that holds it.
        """
        with self._lock:
            try:
                return write_gated(frame, self._writer, self._seq_assigner, self._terminated, self.stragglers)
            except Exception:
                self.drops.record(DropReason.CHANNEL_CLOSED, frame.frame_type)
                raise

    def set_limits(self, limits: Limits) -> None:
        with self._lock:
            self._writer.set_limits(limits)


# =============================================================================
# CONCURRENCY CAPACITY — dynamic handler-slot limit
# =============================================================================

class _PoolMeta:
    """The three numbers a pool carries on the wire, and its members."""

    def __init__(self, declared: int, members: Optional[List[str]] = None):
        self.declared = declared
        self.configured = declared
        # Cartridge self-report; ``None`` = static (the normal case).
        # Written only through PoolHandle.set.
        self.available: Optional[int] = None
        # Member patterns (shared pools and ``all``); singletons empty.
        self.members: List[str] = members or []

    def effective(self) -> int:
        from capdag.bifaci.pools import effective_capacity
        return effective_capacity(self.configured, self.available)


class RuntimePools:
    """The runtime's materialized concurrency pools (see ``bifaci.pools``):
    one singleton pool per registered handler pattern, every declared
    shared pool from the manifest, and ``all``.

    Who is admitted, and when, is the proved model's decision
    (``formal/CapDAG/Bifaci/Pools.lean``): ``state`` is its picture of this
    cartridge — each pool's limit and how many requests hold a slot in it,
    and the line of waiters in order of arrival. A request is admitted
    through EVERY pool in its chain or it waits, never half-admitted; and
    whenever anything changes, the first waiter whose whole chain has room
    goes next. This class keeps what the model has no use for: the three
    numbers each pool carries on the wire, and the queued requests
    themselves. The owning runtime's pools lock guards it all, so admission
    is one atomic decision. (matches Rust RuntimePools)"""

    def __init__(self, handler_patterns: List[str], declarations) -> None:
        from capdag import _formal
        from capdag.bifaci.pools import CAPACITY_UNLIMITED, POOL_ALL

        patterns: List[str] = []
        for raw in handler_patterns:
            try:
                canon = CapUrn.from_string(raw).to_string()
            except Exception as exc:
                raise ValueError(
                    f"registered handler pattern '{raw}' is not a valid cap URN: {exc}"
                ) from exc
            if canon in patterns:
                raise ValueError(f"handler pattern '{canon}' is registered twice")
            patterns.append(canon)

        def resolve(declared_cap: str) -> str:
            try:
                canon = CapUrn.from_string(declared_cap).to_string()
            except Exception as exc:
                raise ValueError(
                    f"pool declaration cap '{declared_cap}' is not a valid cap URN: {exc}"
                ) from exc
            if canon not in patterns:
                raise ValueError(
                    f"pool declaration references cap '{canon}' but no handler is "
                    "registered under it — pool declarations bind to the caps the "
                    "runtime actually serves"
                )
            return canon

        # Singletons in registration order, declared pools in name order, then
        # ``all``: the order the pools are listed in everywhere after.
        order: List[str] = []
        # Each pool's wire numbers and members, by pool name.
        self.meta: Dict[str, _PoolMeta] = {}
        for pattern in patterns:
            declared = declarations.capacities.get(pattern, CAPACITY_UNLIMITED)
            self.meta[pattern] = _PoolMeta(declared)
            order.append(pattern)
        shared: List[Tuple[str, List[str]]] = []
        for name in sorted(declarations.pools):
            members = [resolve(member) for member in declarations.pools[name]]
            declared = declarations.capacities.get(name, CAPACITY_UNLIMITED)
            self.meta[name] = _PoolMeta(declared, members)
            order.append(name)
            shared.append((name, members))
        for key in declarations.capacities:
            if key == POOL_ALL or key in self.meta:
                continue
            try:
                if CapUrn.from_string(key).to_string() in patterns:
                    continue
            except Exception:
                pass
            raise ValueError(
                f"declared capacity for '{key}' names neither a registered cap, "
                f"a declared pool, nor '{POOL_ALL}'"
            )
        all_declared = declarations.capacities.get(POOL_ALL, CAPACITY_UNLIMITED)
        self.meta[POOL_ALL] = _PoolMeta(all_declared, list(patterns))
        order.append(POOL_ALL)

        self.state = _formal.empty()
        for name in order:
            self.state = _formal.set_capacity(self.state, name, self.meta[name].effective())

        # Registered handler pattern (canonical) → its pool chain in
        # admission order: singleton, declared pools containing it, ``all``.
        self.chains: Dict[str, List[str]] = {
            pattern: list(_formal.chain(pattern, shared)) for pattern in patterns
        }
        # The requests in line, by the ticket the model gave each:
        # ticket -> (pattern, queued-request payload).
        self.waiting: Dict[int, Tuple[str, Any]] = {}

    def chain(self, pattern: str) -> List[str]:
        if pattern not in self.chains:
            raise RuntimeError(f"no pool chain for registered pattern '{pattern}'")
        return self.chains[pattern]

    def arrive(self, pattern: str, request: Any) -> Optional[int]:
        """A request arrives: admitted at once through its cap's whole chain
        when every pool of it has room and nobody in line could go instead —
        ``None`` — and otherwise in line: its position (from 1) among the
        requests waiting on its own cap."""
        from capdag import _formal

        arrival = _formal.state_arrive(self.state, self.chain(pattern))
        if isinstance(arrival, _formal.PoolsArrivalAdmitted):
            self.state = arrival.state
            return None
        if isinstance(arrival, _formal.PoolsArrivalQueued):
            self.state = arrival.state
            self.waiting[arrival.ticket] = (pattern, request)
            return arrival.position
        raise RuntimeError(
            f"BUG: a registered pattern's chain names only this runtime's pools: {arrival!r}"
        )

    def release(self, pattern: str) -> None:
        """Release one dispatch of ``pattern`` across its chain."""
        from capdag import _formal

        chain = self.chain(pattern)
        active = {pool.name: pool.active for pool in self.state.pools}
        for name in chain:
            if active[name] == 0:
                raise RuntimeError(f"pool '{name}' released below zero active")
        self.state = _formal.release(self.state, chain)

    def admit_next(self) -> Optional[Tuple[str, Any]]:
        """Admit whoever is next: the request that has waited longest among
        those whose whole chain has room — in order of arrival across all
        caps, never cap-biased. Returns (pattern, request), or ``None`` when
        nobody in line can be admitted."""
        from capdag import _formal

        following = _formal.admit_next(self.state)
        if following is None:
            return None
        waiter, self.state = following
        if waiter.ticket not in self.waiting:
            raise RuntimeError(
                f"BUG: ticket {waiter.ticket} is in line but its request is not held"
            )
        return self.waiting.pop(waiter.ticket)

    def remove_queued(self, matches: Callable[[Any], bool]) -> Optional[Any]:
        """Take a request out of line — a cancel of a request whose handler
        has not started. It holds no pool slots, so nothing is released.
        ``matches`` picks it by its queued payload; returns that payload, or
        ``None`` when no request in line matches. (matches Rust
        RuntimePools::remove_queued)"""
        from capdag import _formal

        for ticket, (_, request) in self.waiting.items():
            if matches(request):
                self.state = _formal.leave(self.state, ticket)
                del self.waiting[ticket]
                return request
        return None

    def apply_desired(self, desired: Dict[str, int]) -> None:
        """Apply an operator's desired ``configured`` values (heartbeat
        probe). The whole batch is validated first — an unknown pool
        refuses it all (ValueError)."""
        for name in desired:
            if name not in self.meta:
                raise ValueError(f"unknown pool '{name}'")
        for name in sorted(desired):
            self.meta[name].configured = desired[name]
            self._limit_changed(name)

    def set_available(self, pool: str, available: int) -> None:
        """Cartridge self-report for one pool (see PoolHandle)."""
        if pool not in self.meta:
            raise ValueError(f"unknown pool '{pool}'")
        self.meta[pool].available = available
        self._limit_changed(pool)

    def _limit_changed(self, pool: str) -> None:
        """One of a pool's numbers changed: tell the model its new limit."""
        from capdag import _formal

        self.state = _formal.set_capacity(self.state, pool, self.meta[pool].effective())

    def snapshot(self) -> "Dict[str, Any]":
        """The full wire-shaped state map. ``queued`` counts each waiting
        request on its own singleton pool and on every chain pool that
        currently lacks room (its blockers) — so a shared pool's queued
        figure is the number of waiters it is actually holding back."""
        from capdag import _formal
        from capdag.bifaci.pools import PoolState

        states: Dict[str, PoolState] = {}
        for pool in self.state.pools:
            meta = self.meta[pool.name]
            states[pool.name] = PoolState(
                declared=meta.declared,
                configured=meta.configured,
                available=meta.available,
                active=pool.active,
                queued=_formal.held_back(self.state, pool.name),
                caps=list(meta.members),
            )
        return states


class PoolHandle:
    """Shared handle for a pool's cartridge SELF-REPORT (``available`` —
    see ``bifaci.pools``). Obtained from ``CartridgeRuntime.pool_handle``
    with a pool name (a registered cap URN for a single cap, a declared
    pool name, or ``all``). ``set(n)`` reports what the cartridge can serve
    right now from its OWN state (0 = unlimited); it never touches the
    operator's ``configured`` or the manifest's ``declared``. A cartridge
    that never calls it is fully static — the normal case. (matches Rust
    PoolHandle)"""

    def __init__(self, runtime: "CartridgeRuntime", name: str):
        self._runtime = runtime
        self._name = name

    def set(self, available: int) -> None:
        with self._runtime._pools_lock:
            if self._runtime._pools is None:
                raise RuntimeError(
                    f"pool handle '{self._name}' used before the runtime "
                    "materialized its pools (call run first)"
                )
            self._runtime._pools.set_available(self._name, available)
            changed = self._runtime._pools_changed
        # A limit that rises may let a request in line go: it is started
        # here, not at the host's next frame.
        if changed is not None:
            changed()


# =============================================================================
# LIVE INPUT MODEL — incremental per-item demux, never buffer-then-dispatch
# (protocol v4, L16). Replaces the old CreditWindowAccountant/buffered-
# PendingIncomingRequest regime: input streams are consumed item-by-item as
# frames arrive, exactly mirroring the Rust reference's InputStream::recv()/
# demux_multi_stream. Buffering collectors (collect_*) refuse unbounded
# streams (L16) instead of buffering without bound.
# =============================================================================

class StreamError(RuntimeError):
    """Error raised/returned by the live input-stream primitives
    (InputStream, InputPackage, PeerResponse, the demux threads). Mirrors
    the Rust reference's `StreamError` enum — the mirror uses a single
    exception type with a descriptive message rather than separate variants,
    consistent with this codebase's exception-per-concern idiom."""
    pass


#: Why frames stopped before their END (see ``StreamAbandoned``).
ABANDONED = "the frames stopped before their END: the request was cancelled or its connection closed"


class StreamAbandoned(StreamError):
    """Frames stopped before their END: a request's input, ended by the
    runtime because the request was cancelled or the connection closed, or a
    peer's response, cut short the same way. Every stream still open fails
    with it, and so does the input package — input cut short never looks like
    input that finished, so a handler cannot answer with whatever part had
    arrived. (matches Rust StreamError::Abandoned)"""

    def __init__(self) -> None:
        super().__init__(ABANDONED)


class RemoteError(StreamError):
    """The peer's ERR frame, kept STRUCTURAL: its machine-readable code, the
    failure class the peer's frame declared (docs/failure-taxonomy.md), its
    message — never folded into prose — and the media URN of the argument
    the peer's frame attributed the failure to (None when the frame carried
    no attribution), and its hint (None when it gave none). A handler that
    cannot go on without the peer's answer raises this error as it came, so
    its own ERR is the peer's. (matches Rust StreamError::RemoteError)
    """

    def __init__(self, code: str, attribution_class: AttributionClass, message: str,
                 arg_urn: Optional[str] = None, hint: Optional[str] = None):
        super().__init__(f"Remote error [{code}]: {message}")
        self.code = code
        self.declared_class = attribution_class
        self.message = message
        self.arg_urn = arg_urn
        self.hint = hint

    def attribution_class(self) -> AttributionClass:
        return self.declared_class

    def failure_code(self) -> Optional[str]:
        return self.code

    def failure_arg_urn(self) -> Optional[str]:
        return self.arg_urn

    def failure_hint(self) -> Optional[str]:
        return self.hint

    def failure_reason(self) -> str:
        return self.message


def derive_response_media(cap_urn: str) -> str:
    """The default label of a cap's main response STREAM_START, derived from
    the cap's declared effect over its declared main input — the label every
    engine-fed input stream carries (spec 13.2):

    - effect=declared -> the declared out=
    - effect=none     -> the declared in= (the type passes through)
    - effect=patch    -> the declared in= with the declared delta applied

    This is ``CapUrn.infer_runtime_output_media`` over the declared input —
    the SAME inference the engine's effect audit checks emissions against
    (``CapUrn.is_conformant_runtime_output``), so a response the handler does
    not label is conformant by construction. A handler narrows it only by its
    own statement, inside the declared output (``label``), and the engine
    audits what it states. (matches Rust derive_response_media)

    Raises ``HandlerError`` when the cap URN does not parse or its effect
    cannot be applied to its declared input — a broken cap declaration
    fails the request, never falls back."""
    try:
        parsed = CapUrn.from_string(cap_urn)
    except Exception as e:
        raise HandlerError(
            f"response media derivation: cap URN '{cap_urn}' does not parse: {e}"
        )
    try:
        declared_in = parsed.in_media_urn()
    except Exception as e:
        raise HandlerError(
            f"response media derivation: cap '{cap_urn}' declared input is not a valid media URN: {e}"
        )
    try:
        return parsed.infer_runtime_output_media(declared_in).to_string()
    except Exception as e:
        raise HandlerError(
            f"response media derivation: cap '{cap_urn}' effect could not be applied to its declared input: {e}"
        )


class LabelRule:
    """What a handler may state of what an output stream gave (13.2 §Response
    media labeling): the rule a stream's ``label`` holds a stated label to.
    The runtime opens every response stream with a default label; a handler
    may narrow it, inside what the output declares, before the stream starts.
    (matches Rust LabelRule)

    - ``FIXED``: the stream's type is fixed by its input — the main output of
      an effect=none or effect=patch cap, an output that carries the input,
      and a stream that is no response (a peer call's argument). It takes no
      stated label.
    - ``DECLARED``: the main output of a declared cap. A stated label is inside
      the declared out= read complete, as the proved model's audit decides
      (``CapUrn.declared_output_holds``).
    - ``WITHIN``: an output other than the main one. A stated label, read
      complete, is inside its media URN read complete
      (``MediaUrn.within_complete``): an output does not give what it does not
      mention.
    """

    FIXED = "fixed"
    DECLARED = "declared"
    WITHIN = "within"

    def __init__(self, kind: str, cap: Optional[CapUrn] = None, output: Optional[MediaUrn] = None) -> None:
        self.kind = kind
        self.cap = cap
        self.output = output

    @classmethod
    def fixed(cls) -> "LabelRule":
        return cls(cls.FIXED)

    @classmethod
    def within(cls, output: MediaUrn) -> "LabelRule":
        return cls(cls.WITHIN, output=output)

    @classmethod
    def for_main_output(cls, cap: CapUrn) -> "LabelRule":
        """The rule for the main output of `cap`. ``?effect`` says nothing of
        what the cap gives, so no response is labelled for it at all
        (``derive_response_media`` refuses it)."""
        if cap.effect_kind() == CapEffect.DECLARED:
            return cls(cls.DECLARED, cap=cap)
        return cls.fixed()

    def check(self, default_label: str, stated: MediaUrn) -> None:
        """Raise ``HandlerError`` naming both labels unless `stated` may label
        a stream whose default label is `default_label`."""
        def refused(why: str) -> HandlerError:
            return HandlerError(
                f"the stream labelled '{default_label}' cannot be labelled '{stated}': {why}"
            )
        if self.kind == self.DECLARED:
            try:
                holds = self.cap.declared_output_holds(stated)
            except Exception as e:
                raise refused(str(e))
            if not holds:
                raise refused(f"it is not inside the declared output '{self.cap.out_spec()}'")
        elif self.kind == self.WITHIN:
            if not stated.within_complete(self.output):
                raise refused(f"it is not inside the output '{self.output}'")
        else:
            raise refused("this output's type is fixed by its input")


def _stated_label(default_label: str, media_urn: str) -> MediaUrn:
    """A label a handler states, parsed; one that is no media URN is refused
    with the stream's default label named."""
    try:
        return MediaUrn.from_string(media_urn)
    except Exception as e:
        raise HandlerError(
            f"the stream labelled '{default_label}' cannot be labelled '{media_urn}': "
            f"it is not a media URN: {e}"
        )


def _classify_handler_error(e: Exception) -> tuple:
    """Resolve the identity a failed handler's terminal ERR frame declares
    (docs/failure-taxonomy.md): the code, class, argument attribution and hint
    from the emit source when the exception is classified (a
    `ClassifiedError`, or a peer's `RemoteError` propagated as-is),
    HANDLER_ERROR/INTERNAL without attribution or hint when the handler never
    declared one. Returns (code, attribution_class, message, arg_urn, hint).
    (matches Rust RuntimeError's accessors at the frame-emit boundary)"""
    if isinstance(e, RuntimeError):
        code = e.failure_code()
        if code is not None:
            return code, e.attribution_class(), e.failure_reason(), e.failure_arg_urn(), e.failure_hint()
    return "HANDLER_ERROR", AttributionClass.INTERNAL, str(e), None, None


def _handler_err_frame(request_id, e: Exception) -> Frame:
    """The ERR frame a failed handler ends `request_id` with: its classified
    identity and its hint. (matches Rust handler_err_frame)"""
    code, attribution_class, message, arg_urn, hint = _classify_handler_error(e)
    frame = Frame.err(request_id, code, attribution_class, message, arg_urn)
    if hint is not None:
        frame.with_hint(hint)
    return frame


class InputGrantEmitter:
    """Emits CREDIT grants for one input stream as the handler consumes it
    (L10). Grants are batched: one CREDIT once half the window has been
    consumed, at least 1. When a grant is due, and for how much, is the
    proved model's decision (``credit.CreditWindow``).

    Deadlock-freedom rule (L10): a receiver MUST flush pending grants before
    blocking on an empty input — `InputStream.recv()` calls `flush()` right
    before it would otherwise block on `queue.Queue.get()`. Batching is a
    latency optimization negotiated per link; the sender's window may come
    from a DIFFERENT link's negotiation, so a sender can legally stall below
    this receiver's batch threshold. Flushing at the block point guarantees
    progress under any window/batch mismatch.
    """

    def __init__(
        self,
        writer: "SyncFrameWriter",
        rid: MessageId,
        xid: Optional[MessageId],
        stream_id: Optional[str],
        direction: CreditDirection,
        window: CreditWindow,
    ):
        self._writer = writer
        self._rid = rid
        self._xid = xid
        self._stream_id = stream_id
        self._direction = direction
        self._window = window

    def consumed(self) -> None:
        """Record one consumed chunk; emit a batched CREDIT grant when due."""
        self._send(self._window.consumed())

    def continued(self) -> None:
        """Record a chunk that only continues an item, and grant it back at
        once. Immediate granting is load-bearing: the demux only runs when
        frames arrive, so a batched (held) grant while the producer is
        stalled on exactly that credit would deadlock the stream mid-item
        (L10 has no other flush point inside the demux)."""
        self._send(self._window.continued())

    def flush(self) -> None:
        """Emit any pending (sub-batch) grant immediately."""
        self._send(self._window.flush())

    def _send(self, n: int) -> None:
        if n == 0:
            return
        frame = Frame.credit(self._rid, self._stream_id, n, self._direction)
        frame.routing_id = self._xid
        try:
            self._writer.write(frame)
        except Exception:
            # A failed grant send means the runtime is shutting down; the
            # sender-side gate will be closed by the terminal path.
            pass


@dataclass
class InputCreditContext:
    """Everything the demux needs to credit a request's input streams: grant
    plumbing for the handler side and per-stream violation windows."""
    writer: "SyncFrameWriter"
    rid: MessageId
    xid: Optional[MessageId]
    initial_credit: int


@dataclass
class SeqReassembly:
    """Reassembly state for one sequence-mode input stream (`is_sequence =
    True` on STREAM_START). Sequence producers (`emit_list_item`) CBOR-encode
    each item once and split the encoded bytes across CHUNK frames at
    max_chunk boundaries — a frame payload is a raw RFC 8742 fragment, NOT a
    self-contained CBOR value. The demux must therefore buffer fragments and
    decode at item granularity; decoding per frame fails with a truncated-CBOR
    error on any item larger than max_chunk (the bug class that broke
    cap→cap forwarding of rendered page images)."""
    buf: bytearray = field(default_factory=bytearray)
    item_meta: Optional[dict] = None
    fragment_grants: Optional[InputGrantEmitter] = None


def try_decode_sequence_item(buf: bytes):
    """Try to decode one self-delimiting CBOR item from the front of `buf`.

    Returns a 3-tuple ``(status, value_or_error, consumed)``:
    - ``("ok", value, consumed)`` — one complete item; `consumed` bytes used.
    - ``("prefix", None, None)`` — `buf` holds only a prefix of an item; wait
      for more frames. (CBOR definite-length encoding is prefix-free, so a
      truncated item can never mis-decode as a complete one.)
    - ``("error", exception, None)`` — the bytes are not valid CBOR at all.
    """
    stream = io.BytesIO(buf)
    try:
        value = cbor2.load(stream)
        return ("ok", value, stream.tell())
    except cbor2.CBORDecodeEOF:
        return ("prefix", None, None)
    except Exception as e:
        return ("error", e, None)


class StreamEmitter(Protocol):
    """A streaming emitter that writes chunks immediately to the output.
    Thread-safe for use in concurrent handlers.
    Handlers emit CBOR values via emit_cbor() or logs via emit_log().
    The value is CBOR-encoded once and sent as raw CBOR bytes in CHUNK frames.
    No double-encoding: one CBOR layer from handler to consumer.
    """

    def start(self, is_sequence: bool = False, meta: Optional[dict] = None) -> None:
        """Send STREAM_START with the given mode, carrying whole-stream
        metadata (provenance, titles, …). Must be called (if at all) before
        the first emission — mirrors the reference's
        ``OutputStream::start(is_sequence, meta)``."""
        ...

    def emit_cbor(self, value: Any) -> None:
        """Emit a CBOR value as output, each CHUNK one CBOR value: bytes
        coalesce with earlier byte emissions, text is split at max_chunk on
        character boundaries, an array goes as one chunk per element, a map
        as one [key, value] chunk per entry, and anything else as one chunk.
        Raises: RuntimeError on write failure."""
        ...

    def write(self, data: bytes) -> None:
        """Write raw bytes as output, split into max_chunk-sized CHUNK frames.
        Unlike emit_cbor which CBOR-encodes the value, this sends raw bytes directly."""
        ...

    def emit_list_item(self, value: Any) -> None:
        """Emit a single CBOR value as one item in an RFC 8742 CBOR sequence.
        For list outputs: CBOR-encodes the value, then splits across chunk frames.
        The receiver concatenates raw payloads to reconstruct the CBOR sequence."""
        ...

    def emit_log(
        self, level: str, attribution_class: AttributionClass, message: str,
        arg_urn: Optional[str] = None,
    ) -> None:
        """Emit a log message at the given level.
        Sends a LOG frame (side-channel, does not affect response stream)."""
        ...

    def progress(self, progress: float, message: str) -> None:
        """Emit a progress update with a human-readable status message, which
        may be empty. The value is clamped to [0, 1]; NaN is refused with a
        ValueError naming it, and nothing is sent."""
        ...


class PeerInvoker(Protocol):
    """Allows handlers to invoke caps on the peer (host).

    Sends REQ + streaming argument frames to the host. The main reader loop
    (running in a separate thread) receives response frames and forwards them
    to a queue. Returns a queue that yields bare CBOR Frame objects (STREAM_START,
    CHUNK, STREAM_END, END, ERR) as they arrive from the host. The consumer
    processes frames directly - no decoding, no wrapper types.
    """

    def invoke(self, cap_urn: str, arguments: List[CapArgumentValue]) -> queue.Queue:
        """Invoke a cap on the host with arguments.

        Returns a queue that receives bare Frame objects.
        """
        ...


class NoPeerInvoker:
    """A no-op PeerInvoker that always returns an error.
    Used when peer invocation is not supported (CLI mode only).
    """

    def invoke(self, cap_urn: str, arguments: List[CapArgumentValue]) -> queue.Queue:
        raise PeerRequestError("Peer invocation not supported in this context")


class PeerResponseItem:
    """A single item from a peer response — decoded data of the peer's MAIN
    output, decoded data of another output its cap declares, or a LOG frame.

    PeerResponse.recv() yields these interleaved in arrival order. Handlers
    match on each variant to decide how to react (e.g., forward progress, accumulate data).
    """

    def __init__(self, *, data=None, log=None, output: Optional[str] = None):
        if data is not None and log is not None:
            raise ValueError("PeerResponseItem must be either Data or Log, not both")
        if data is None and log is None:
            raise ValueError("PeerResponseItem must be either Data or Log")
        if output is not None and data is None:
            raise ValueError("only a data item belongs to an output")
        self._data = data
        self._log = log
        self._output = output

    @staticmethod
    def data_ok(value, meta: Optional[dict] = None) -> "PeerResponseItem":
        """Create a Data item with a decoded CBOR value and optional per-item metadata."""
        return PeerResponseItem(data=("ok", value, meta))

    @staticmethod
    def data_err(error: Exception, meta: Optional[dict] = None) -> "PeerResponseItem":
        """Create a Data item with an error."""
        return PeerResponseItem(data=("err", error, meta))

    @staticmethod
    def output_ok(output: str, value, meta: Optional[dict] = None) -> "PeerResponseItem":
        """Create an item of an output other than the peer's main one."""
        return PeerResponseItem(data=("ok", value, meta), output=output)

    @staticmethod
    def output_err(output: str, error: Exception, meta: Optional[dict] = None) -> "PeerResponseItem":
        """Create an error item of an output other than the peer's main one."""
        return PeerResponseItem(data=("err", error, meta), output=output)

    @staticmethod
    def log_frame(frame: Frame) -> "PeerResponseItem":
        """Create a Log item with a LOG frame."""
        return PeerResponseItem(log=frame)

    @property
    def is_data(self) -> bool:
        """Whether this is an item of the peer's MAIN output: the cap's answer."""
        return self._data is not None and self._output is None

    @property
    def is_output(self) -> bool:
        """Whether this is an item of an output OTHER than the peer's main one.
        A caller that wants only the cap's answer ignores these; the
        collectors do."""
        return self._output is not None

    @property
    def output(self) -> Optional[str]:
        """The media URN of the output this item belongs to, as its stream
        named it. None for an item of the main output and for a LOG item."""
        return self._output

    @property
    def is_log(self) -> bool:
        return self._log is not None

    @property
    def data_value(self):
        """Get the decoded value of a data item, of whichever output. Raises
        if this is an error or LOG item."""
        if self._data is None:
            raise ValueError("Not a Data item")
        kind, val, _meta = self._data
        if kind == "err":
            raise val
        return val

    @property
    def data_error(self) -> Optional[Exception]:
        """Get the error if this is an error item (of whichever output), None otherwise."""
        if self._data is None:
            return None
        kind, val, _meta = self._data
        return val if kind == "err" else None

    @property
    def data_meta(self) -> Optional[dict]:
        """Get the per-item metadata of a data item, None if absent or not a data item."""
        if self._data is None:
            return None
        _kind, _val, meta = self._data
        return meta

    @property
    def log(self) -> Optional[Frame]:
        """Get the LOG frame if this is a Log item, None otherwise."""
        return self._log


class PeerResponse:
    """Response from a peer call — yields both data items and LOG frames from a single queue.

    The handler drains this with recv() and reacts to each PeerResponseItem as it arrives.
    LOG frames are delivered in real-time as they arrive (not buffered until data starts).
    Collection helpers reject LOG frames so source diagnostics cannot be
    silently discarded. Callers that accept diagnostics must drain recv().

    The queue carries each item with the grants of the stream it came on
    (``(item, grants)``; grants None for a LOG item and in an uncredited
    context), and ``None`` at the end.
    """

    def __init__(self, q: queue.Queue):
        self._queue = q
        # Consumption grants for the responding peer's output windows
        # (L10/L14), one per response stream seen so far.
        self._grants: List[InputGrantEmitter] = []

    def recv(self) -> Optional[PeerResponseItem]:
        """Receive the next item (data or LOG) from the peer response.
        Returns None when the stream ends.

        Data consumption replenishes the responding peer's output window —
        a slow consumer naturally throttles the producer (L10). About to
        block: flushes any pending grant first (L10 deadlock-freedom rule) —
        the responding peer may be stalled on exactly this credit, on any of
        its streams.
        """
        try:
            entry = self._queue.get_nowait()
        except queue.Empty:
            for grants in self._grants:
                grants.flush()
            entry = self._queue.get()
        if entry is None:
            return None
        item, grants = entry
        if grants is not None:
            if not any(known is grants for known in self._grants):
                self._grants.append(grants)
            # An item of any output was consumed from its stream: that
            # stream's window is what is replenished.
            if not item.is_log and item.data_error is None:
                grants.consumed()
        return item

    def collect_bytes_forwarding(
        self, output, progress_base: float, progress_weight: float
    ) -> bytes:
        """Collect finite peer data while PRESERVING every peer side-channel frame.

        Progress is mapped into the caller's declared range: a peer reporting
        0..1 becomes progress_base..progress_base+progress_weight in this
        cartridge's own output, so a caller that delegates part of its work
        reports one continuous progression rather than restarting at zero.
        Non-progress LOG frames keep the SOURCE's level, attribution class and
        optional argument attribution — a diagnostic is never re-attributed to
        the forwarder.

        Use this whenever the peer may emit progress or diagnostics;
        `collect_bytes` REJECTS LOG frames rather than discarding them, because
        silently dropping a callee's diagnostics loses the only record of what
        it said.

        Mirrors the reference's `PeerResponse::collect_bytes_forwarding`.
        """
        result = bytearray()
        while True:
            item = self.recv()
            if item is None:
                break
            if item.is_log:
                try:
                    record = item.log.log_record()
                except ValueError as error:
                    raise PeerResponseError(f"the peer sent {error}") from error
                if record.is_progress:
                    # log_record holds the value within [0, 1].
                    output.progress(
                        progress_base + record.progress * progress_weight, record.message
                    )
                else:
                    output.emit_log(
                        record.level,
                        record.attribution_class,
                        record.message,
                        record.arg_urn,
                    )
                continue
            err = item.data_error
            if err is not None:
                raise err
            if item.is_output:
                continue  # another output of the peer's cap: not what is collected
            value = item.data_value
            if isinstance(value, bytes):
                result.extend(value)
            elif isinstance(value, str):
                result.extend(value.encode("utf-8"))
            else:
                result.extend(cbor2.dumps(value))
        return bytes(result)

    def collect_bytes(self) -> bytes:
        """Collect all data chunks into a single byte vector.

        Rejects unhandled LOG frames. Only call this for a finite stream.
        """
        result = bytearray()
        while True:
            item = self.recv()
            if item is None:
                break
            if item.is_log:
                raise PeerResponseError(
                    "peer response emitted a LOG frame; collect with explicit diagnostic forwarding"
                )
            err = item.data_error
            if err is not None:
                raise err
            if item.is_output:
                continue  # another output of the peer's cap: not what is collected
            value = item.data_value
            if isinstance(value, bytes):
                result.extend(value)
            elif isinstance(value, str):
                result.extend(value.encode("utf-8"))
            else:
                # CBOR-encode non-bytes/str values
                result.extend(cbor2.dumps(value))
        return bytes(result)

    def collect_value(self):
        """Require exactly one data value and no LOG frames in the response."""
        value = None
        has_value = False
        while True:
            item = self.recv()
            if item is None:
                if not has_value:
                    raise PeerResponseError("Peer response ended without data")
                return value
            if item.is_log:
                raise PeerResponseError(
                    "peer response emitted a LOG frame; collect with explicit diagnostic forwarding"
                )
            err = item.data_error
            if err is not None:
                raise err
            if item.is_output:
                continue  # another output of the peer's cap: not the cap's answer
            if has_value:
                raise PeerResponseError("Peer response contained more than one value")
            value = item.data_value
            has_value = True


class PendingPeerRequest:
    """Internal struct to track pending peer requests (cartridge invoking host caps).
    The reader loop forwards response frames to the queue."""
    def __init__(self, rid: Optional["MessageId"] = None, origin: Optional[str] = None):
        # Bounded queue for response frames (buffer up to 64 frames)
        self.queue: queue.Queue = queue.Queue(maxsize=64)
        self.ended: bool = False  # True after END frame (close channel)
        # This call's own request id.
        self.rid = rid
        # The request whose handler made this call (its id's string); a
        # cancel of that request cancels the call. None outside a request.
        self.origin = origin


class TerminalClaim:
    """Who ends a request: its handler or a cancel — exactly one of them.

    A request has one terminal frame. Its handler's completion sends END (or
    its ERR); a cancel's ERR is sent once the handler has exited. Without a
    decision both were sent: a handler that finished just as a cancel arrived
    had its END followed by the cancel's ERR, and a handler that noticed the
    cancel and failed had its own ERR followed by the cancel's. Whichever
    claims first ends the request; the other sends nothing. (matches Rust
    TerminalClaim)"""

    _OPEN, _BY_HANDLER, _BY_CANCEL = range(3)

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state = TerminalClaim._OPEN

    def _claim(self, by: int) -> bool:
        with self._lock:
            if self._state != TerminalClaim._OPEN:
                return False
            self._state = by
            return True

    def for_handler(self) -> bool:
        """The handler finished: may it send its terminal?"""
        return self._claim(TerminalClaim._BY_HANDLER)

    def for_cancel(self) -> bool:
        """A cancel arrived: will its ERR be the terminal?"""
        return self._claim(TerminalClaim._BY_CANCEL)


@dataclass
class RunningRequest:
    """A request whose handler has started and not yet returned: what a
    cancel acts on. When the cancel wins the terminal, ``cancelled`` holds its
    reason and its ERR is sent once the handler returns."""
    terminal: TerminalClaim
    routing_id: Optional["MessageId"]
    cancelled: Optional[Any] = None


@dataclass
class ActiveRequest:
    """Tracks one in-flight incoming request for LIVE frame routing (protocol
    v4, L16). Unlike the old buffer-then-dispatch regime (PendingIncomingRequest),
    this holds no accumulated stream state — every STREAM_START/CHUNK/
    STREAM_END/END frame for this request is routed onto `raw_queue` the
    instant it arrives, and the handler thread's `demux_multi_stream` drains
    it live. Registered the instant REQ is seen (mirrors the Rust reference's
    `active_requests` map — frames route here even before the handler thread
    is actually spawned, e.g. while capacity-queued).
    """
    cap_urn: str
    routing_id: Optional["MessageId"]
    raw_queue: queue.Queue = field(default_factory=queue.Queue)


class PeerInvokerImpl:
    """Implementation of PeerInvoker that sends REQ frames to the host.

    Enables bidirectional communication where a cartridge handler can invoke caps
    on the host while processing a request.
    """

    def __init__(
        self,
        writer: SyncFrameWriter,
        pending_requests: Dict[str, PendingPeerRequest],
        max_chunk: Optional[int] = None,
        credit_router: Optional[CreditRouter] = None,
        initial_credit: int = DEFAULT_INITIAL_CREDIT,
        origin: Optional[str] = None,
    ):
        self.writer = writer
        self.pending_requests = pending_requests
        self.pending_lock = threading.Lock()
        # The request whose handler holds this invoker (its id's string),
        # recorded on every call it makes.
        self.origin = origin
        self.max_chunk = max_chunk if max_chunk is not None else DEFAULT_MAX_CHUNK
        # Router that delivers inbound CREDIT grants to this cartridge's
        # outgoing peer-argument streams (L14 — peer args are credited too).
        # None = uncredited context (in-process host, tests).
        self.credit_router = credit_router
        self.initial_credit = initial_credit

    def invoke(self, cap_urn: str, arguments: List[CapArgumentValue]) -> queue.Queue:
        """Invoke a cap on the host with arguments.

        Protocol v2: Sends REQ(empty) + STREAM_START + CHUNK(s) + STREAM_END + END
        for each argument as an independent stream.
        Returns a queue that receives bare Frame objects from the host.
        Seq is assigned centrally by SyncFrameWriter's SeqAssigner.

        Each argument stream acquires one credit per CHUNK before sending it
        when a credit_router was supplied (L9/L14) — a slow peer naturally
        throttles this cartridge's arg emission. Blocking acquisition:
        `invoke()` already runs on a plain thread by design.
        """
        import uuid as _uuid

        request_id = MessageId.new_uuid()
        request_id_str = request_id.to_string()

        pending_req = PendingPeerRequest(rid=request_id, origin=self.origin)

        with self.pending_lock:
            self.pending_requests[request_id_str] = pending_req

        max_chunk = self.max_chunk

        try:
            # 1. REQ with empty payload
            self.writer.write(Frame.req(request_id, cap_urn, b"", "application/cbor"))

            # 2. Each argument as an independent stream
            for arg in arguments:
                stream_id = str(_uuid.uuid4())

                # Credit gate for this arg stream — registers with the shared
                # router so inbound CREDIT frames from the host replenish it.
                gate = None
                if self.credit_router is not None:
                    gate = CreditGate(self.initial_credit)
                    self.credit_router.register(request_id, stream_id, gate)

                # STREAM_START (seq assigned by SyncFrameWriter)
                self.writer.write(Frame.stream_start(request_id, stream_id, arg.media_urn))

                # CHUNK(s): Send argument data as CBOR-encoded chunks
                # Each CHUNK payload MUST be independently decodable CBOR
                # Seq is assigned by SyncFrameWriter — pass 0 as placeholder
                offset = 0
                chunk_index = 0
                while offset < len(arg.value):
                    chunk_size = min(len(arg.value) - offset, max_chunk)
                    chunk_bytes = arg.value[offset:offset + chunk_size]

                    # CBOR-encode chunk as bytes - independently decodable
                    cbor_payload = cbor2.dumps(chunk_bytes)

                    if gate is not None:
                        try:
                            gate.acquire(1)
                        except CreditClosed as e:
                            raise PeerRequestError(str(e))
                    self.writer.write(Frame.chunk(request_id, stream_id, 0, cbor_payload, chunk_index, compute_checksum(cbor_payload)))
                    offset += chunk_size
                    chunk_index += 1

                # STREAM_END (seq assigned by SyncFrameWriter)
                self.writer.write(Frame.stream_end(request_id, stream_id, chunk_index))

            # 3. END (seq assigned by SyncFrameWriter)
            self.writer.write(Frame.end(request_id, None))

        except Exception as e:
            with self.pending_lock:
                del self.pending_requests[request_id_str]
            raise PeerRequestError(f"Failed to send peer request frames: {e}")

        # Return the queue directly - caller will receive bare Frame objects
        return pending_req.queue


class CliStreamEmitter:
    """CLI-mode emitter that writes directly to stdout.
    Used when the cartridge is invoked via CLI (with arguments).
    """

    def __init__(self, ndjson: bool = True, default_label: str = MEDIA_IDENTITY):
        """Create a new CLI emitter

        Args:
            ndjson: Whether to add newlines after each emit (NDJSON style)
            default_label: the label the stream's output has unless its
                handler states one (the output's own, for an output of a
                declared cap; nothing is known of a stream made bare)
        """
        self.ndjson = ndjson
        #: The stream's default label, and the rule a label its handler
        #: states is held to — the same as on the wire, though a command line
        #: has no STREAM_START to carry it.
        self._default_label = default_label
        self._label_rule = LabelRule.fixed()
        #: Whether `start` has been called. Nothing is transmitted for it in
        #: CLI mode, and it is tracked so the ordering contract can be enforced
        #: rather than silently ignored on this side.
        self._started = False
        #: Whether anything has gone to stdout yet. A `start` after the first
        #: emission is a defect in the handler, and frame mode would refuse it.
        self._emitted = False
        #: The output this stream is, when it is not the cap's main one. A
        #: command line has one standard output, and it carries the main
        #: output: what a handler writes to another output is accepted and
        #: not printed.
        self.output: Optional[str] = None

    def naming_output(self, output: str) -> "CliStreamEmitter":
        """Make this the stream of an output other than the cap's main one.
        Its data is not printed."""
        self.output = output
        return self

    def with_label_rule(self, rule: LabelRule) -> "CliStreamEmitter":
        """Hold what the handler states of this stream to `rule`."""
        self._label_rule = rule
        return self

    def label(self, media: MediaUrn) -> None:
        """Hold what the handler states to its output's rule, as the wire
        path does; with no stream framing there is nothing to carry it on. A
        label stated after the stream started is refused the same way."""
        if self._started or self._emitted:
            raise HandlerError(
                f"the stream labelled '{self._default_label}' cannot be labelled '{media}': "
                "the label is stated before the stream starts"
            )
        self._label_rule.check(self._default_label, media)

    def output_urn(self) -> Optional[str]:
        """The output this stream names: None for the main output's stream."""
        return self.output

    def is_started(self) -> bool:
        """A command line has no stream framing: there is nothing to open for
        an output nobody wrote to. Every stream is as started as it will ever
        be."""
        return True

    def close(self) -> None:
        """A command line has no stream framing: nothing ends a stream but the
        process."""

    @classmethod
    def without_ndjson(cls):
        """Create a CLI emitter without NDJSON formatting"""
        return cls(ndjson=False)

    def start(self, is_sequence: bool = False, meta: Optional[dict] = None) -> None:
        """Begin the stream. In CLI mode there is nothing on the wire to begin.

        Part of the emitter contract — `OutputStream.start` sends STREAM_START
        carrying whole-stream metadata, and handlers call it to propagate their
        input's provenance across a hop. CLI mode has no frames: output goes
        straight to stdout as bytes, and there is no envelope for meta to
        travel in.

        It was simply ABSENT here, which is not the same as having nothing to
        do. Any handler that called it — every handler that propagates stream
        meta, which is the documented thing to do — died in CLI mode with
        `'CliStreamEmitter' object has no attribute 'start'`, reported as a
        HandlerError as though the handler were at fault. The reference has one
        `OutputStream` used by both modes, so it could not have this bug; the
        Python mirror split the two and gave the method to one of them.

        The ordering contract is kept even though nothing is transmitted: a
        start after the first emission is a defect in the handler, and one that
        went unremarked in CLI mode would be found only in frame mode, on
        another day, by somebody else.
        """
        if self._emitted:
            raise RuntimeError(
                "start() was called after output had already been emitted; "
                "a stream's start must precede its first emission"
            )
        self._started = True

    def start_unbounded(self, is_sequence: bool = False, meta: Optional[dict] = None) -> None:
        """Begin a stream that makes no length promise.

        The distinction is a frame-mode one: `close()` sends STREAM_END with
        no chunk_count. CLI mode promises no length either way — stdout ends
        when the process does — so this is `start` with the same contract.
        """
        self.start(is_sequence=is_sequence, meta=meta)

    def emit_cbor(self, value: Any) -> None:
        """Emit a CBOR value to stdout.
        In CLI mode: extract raw bytes/text from CBOR and emit to stdout.
        Supported types: bytes, str, list of bytes/str.
        NO FALLBACK - fail hard if unsupported type.
        """
        self._emitted = True
        if self.output is not None:
            return
        stdout = sys.stdout.buffer

        if isinstance(value, bytes):
            stdout.write(value)
        elif isinstance(value, str):
            stdout.write(value.encode('utf-8'))
        elif isinstance(value, list):
            # Array - emit each element's raw content
            for item in value:
                if isinstance(item, bytes):
                    stdout.write(item)
                elif isinstance(item, str):
                    stdout.write(item.encode('utf-8'))
                else:
                    raise RuntimeError(f"Handler emitted unsupported list element type: {type(item)}")
        else:
            raise RuntimeError(f"Handler emitted unsupported CBOR type: {type(value)}")

        if self.ndjson:
            stdout.write(b'\n')
        stdout.flush()

    def write(self, data: bytes) -> None:
        """In CLI mode, write raw bytes to stdout"""
        self._emitted = True
        if self.output is not None:
            return
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()

    def emit_list_item(self, value: Any) -> None:
        """In CLI mode, emit list items as individual output"""
        self.emit_cbor(value)

    def emit_log(
        self, level: str, attribution_class: AttributionClass, message: str,
        arg_urn: Optional[str] = None,
    ) -> None:
        """In CLI mode, logs go to stderr"""
        coordinate = f" arg={arg_urn}" if arg_urn is not None else ""
        print(f"[{level.upper()} {attribution_class.as_str()}{coordinate}] {message}", file=sys.stderr)

    def progress(self, progress: float, message: str) -> None:
        """In CLI mode, progress goes to stderr, clamped to [0, 1]; NaN is
        refused."""
        print(f"[PROGRESS {wire_progress(progress)*100:.0f}%] {message}", file=sys.stderr)


@dataclass
class FinalStatus:
    """A handler's terminal status override, carried in the END frame's
    terminal metadata (L3/L5). Declared via `ThreadSafeEmitter.finish()`.
    (matches Rust OutputStream::FinalStatus)
    """
    progress: float
    message: Optional[str] = None


class ThreadSafeEmitter:
    """Thread-safe implementation of StreamEmitter using Protocol v2 stream multiplexing.

    Automatically sends STREAM_START before the first emission, then CHUNK frames
    with stream_id. One of these is the stream of ONE output of a request: the
    runtime ends every output once the handler returns (`ResponseOutputs.finish`)
    and then the request, with the END frame `end_frame()` builds.

    Seq is assigned centrally by the SyncFrameWriter's SeqAssigner — this emitter
    does NOT track seq itself. This matches the Rust cartridge_runtime writer thread
    with SeqAssigner and Go's threadSafeEmitter with syncFrameWriter.

    Flow control (protocol v4, L9): when constructed with a `credit_router`,
    every CHUNK acquires one credit before it is sent — a slow consumer
    naturally throttles this emitter. `write`/`emit_list_item` block the
    calling thread on an exhausted window; `blocking_write`/
    `blocking_emit_list_item` are aliases (this emitter is already
    thread-based, so there is no separate async/blocking distinction to
    make — matches `capdag.bifaci.credit`'s own alias idiom). LOG/progress
    frames are never credited (L14) — they must flow even while the data
    window is exhausted.
    """

    def __init__(
        self,
        writer: SyncFrameWriter,
        request_id: MessageId,
        stream_id: str,
        media_urn: str,
        routing_id: Optional[MessageId] = None,
        max_chunk: Optional[int] = None,
        credit_router: Optional[CreditRouter] = None,
        initial_credit: int = DEFAULT_INITIAL_CREDIT,
    ):
        self.writer = writer
        self.request_id = request_id
        self.stream_id = stream_id
        self.media_urn = media_urn
        self.routing_id = routing_id  # XID from incoming REQ — set on all response frames
        self.chunk_index = 0
        self.chunk_lock = threading.Lock()
        # Write-coalescing buffer for scalar byte emissions (see CoalesceBuf).
        self._coalesce = CoalesceBuf()
        self.max_chunk = max_chunk if max_chunk is not None else DEFAULT_MAX_CHUNK
        self.stream_started = False
        self.stream_lock = threading.Lock()
        # Whether the started stream is sequence-mode (emit_list_item — CBOR
        # fragments reassembled at item granularity on the receiving end) or
        # write-mode (write/emit_cbor — each CHUNK is a self-contained CBOR
        # value). None until the stream is started. Mixing modes on one
        # stream is a protocol error — the receiver's demux decodes the two
        # shapes completely differently (scalar-per-frame vs RFC-8742
        # fragment reassembly), so declaring the wrong one on STREAM_START
        # silently corrupts every downstream cap→cap forward of a
        # multi-fragment item.
        self._is_sequence_mode: Optional[bool] = None
        # Whether this stream was started unbounded (no length promise, L16).
        self.unbounded = False
        # Per-stream flow-control window (L9). None = uncredited context
        # (CLI mode, tests, in-process host) — writes never wait.
        self._credit_gate = CreditGate(initial_credit) if credit_router is not None else None
        self._credit_router = credit_router
        # Handler-declared terminal status (progress + message), read by the
        # runtime after the handler returns to stamp the END frame (L3/L5).
        self._final_status_lock = threading.Lock()
        self._final_status: Optional[FinalStatus] = None
        # The output this stream names in its STREAM_START: the media URN of
        # an output other than the cap's main one. None on the main output's
        # stream, which names none.
        self.output: Optional[str] = None
        # Whether STREAM_END was sent.
        self.closed = False
        # What the handler may state of what this stream gave (`label`).
        self._label_rule = LabelRule.fixed()
        # The label the handler stated, which the STREAM_START carries in
        # place of `media_urn` (the default). Guarded by stream_lock.
        self._stated: Optional[str] = None

    def naming_output(self, output: str) -> "ThreadSafeEmitter":
        """Make this the stream of an output other than the cap's main one:
        the declared output `output` identifies. Its STREAM_START names it."""
        self.output = output
        return self

    def with_label_rule(self, rule: LabelRule) -> "ThreadSafeEmitter":
        """Hold what the handler states of this stream to `rule`."""
        self._label_rule = rule
        return self

    def label(self, media: MediaUrn) -> None:
        """State what this stream gives, more exactly than its default label:
        for example what detection reads back from the file a save wrote. The
        STREAM_START carries it in place of the default, and the engine
        audits it and carries it on as the value's type (13.2 §Response media
        labeling).

        Raises ``HandlerError``, naming the default label and `media`, once
        the stream has started; for an output whose type is fixed by its
        input (the main output of an effect=none or effect=patch cap, an
        output that carries the input); for the main output of a declared
        cap, unless `media` is inside the declared out= read complete; and
        for another output, unless `media` is inside its media URN. A
        sequence output carries one label for the whole stream: the least
        type holding every item (``MediaUrn.least_upper_bound``). (matches
        Rust OutputStream::label)
        """
        # Held while the label is checked and kept, so a concurrent first
        # emission either sends it or this call sees the stream started.
        with self.stream_lock:
            if self.stream_started:
                raise HandlerError(
                    f"the stream labelled '{self.media_urn}' cannot be labelled '{media}': "
                    "the label is stated before the stream starts"
                )
            self._label_rule.check(self.media_urn, media)
            self._stated = str(media)

    def output_urn(self) -> Optional[str]:
        """The output this stream names: None for the main output's stream."""
        return self.output

    def is_started(self) -> bool:
        """Whether this stream's STREAM_START was sent."""
        with self.stream_lock:
            return self.stream_started

    def _check_mode(self, is_sequence: bool) -> None:
        """Fail hard on mixing write-mode (write/emit_cbor) and sequence-mode
        (emit_list_item) emissions on the same stream — the receiver's demux
        decodes the two shapes incompatibly, so a mismatch here silently
        corrupts the stream instead of failing at the point of misuse."""
        if self._is_sequence_mode is not None and self._is_sequence_mode != is_sequence:
            raise HandlerError(
                f"stream already started in {'sequence' if self._is_sequence_mode else 'write'} "
                f"mode; cannot emit in {'sequence' if is_sequence else 'write'} mode"
            )

    def _ensure_stream_started(
        self, is_sequence: bool = False, meta: Optional[dict] = None, unbounded: bool = False,
    ) -> None:
        """Send STREAM_START if not yet sent, declaring the wire mode this
        stream actually uses (`is_sequence`) — REQUIRED for the receiver's
        demux to reassemble multi-fragment sequence items correctly (L16/
        RFC 8742). Seq and routing_id assigned here.

        Registers this stream's credit gate so inbound CREDIT frames find it.
        """
        with self.stream_lock:
            self._check_mode(is_sequence)
            if not self.stream_started:
                self.stream_started = True
                self._is_sequence_mode = is_sequence
                self.unbounded = unbounded
                if self._credit_gate is not None and self._credit_router is not None:
                    self._credit_router.register(self.request_id, self.stream_id, self._credit_gate)
                # The label the handler stated, else the default.
                media_urn = self._stated if self._stated is not None else self.media_urn
                if unbounded:
                    start_frame = Frame.stream_start_unbounded(
                        self.request_id, self.stream_id, media_urn, is_sequence,
                    )
                else:
                    start_frame = Frame.stream_start(
                        self.request_id, self.stream_id, media_urn, is_sequence,
                    )
                if meta is not None:
                    start_frame.meta = dict(meta)
                if self.output is not None:
                    start_frame.for_output(self.output)
                start_frame.routing_id = self.routing_id  # Propagate XID from incoming REQ
                self.writer.write(start_frame)

    def start(self, is_sequence: bool = False, meta: Optional[dict] = None) -> None:
        """Send STREAM_START with the given mode, carrying whole-stream
        metadata (provenance, titles, …) — mirrors the reference's
        ``OutputStream::start(is_sequence, meta)``. Handlers propagate their
        input's stream meta here so provenance survives the hop. Must be
        called (if at all) before the first emission; emissions without an
        explicit start still auto-start the stream, but with no meta."""
        self._ensure_stream_started(is_sequence=is_sequence, meta=meta, unbounded=False)

    def start_unbounded(self, is_sequence: bool = False, meta: Optional[dict] = None) -> None:
        """Send STREAM_START for an UNBOUNDED response — one that makes no
        length promise (L16). `close()` then sends STREAM_END without a
        chunk_count. Must be called (if at all) before the first emission."""
        self._ensure_stream_started(is_sequence=is_sequence, meta=meta, unbounded=True)

    def _acquire_credit(self) -> None:
        """Acquire one chunk of credit, blocking if the window is exhausted.
        Uncredited emitters return immediately. A closed gate (request
        terminated/cancelled) fails the write — the producer must stop (L13).
        """
        if self._credit_gate is not None:
            try:
                self._credit_gate.acquire(1)
            except CreditClosed as e:
                raise HandlerError(str(e))

    def finish(self, progress: float, message: str = "") -> None:
        """Declare the request's terminal status (final progress + message),
        delivered in the END frame's terminal metadata when the handler
        completes successfully (L3/L5). Optional — without a call, a
        successful END carries progress 1.0. The last call before the
        handler returns wins. Do NOT emit a trailing 100% progress LOG
        frame; the END terminal metadata IS the final progress event and
        cannot race END.
        """
        with self._final_status_lock:
            self._final_status = FinalStatus(
                progress=float(progress),
                message=message if message else None,
            )

    def take_final_status(self) -> Optional[FinalStatus]:
        """Read (and clear) the handler-declared terminal status. Called by
        the runtime after the handler returns to stamp the END frame."""
        with self._final_status_lock:
            status = self._final_status
            self._final_status = None
            return status

    def emit_cbor(self, value: Any) -> None:
        """Emit a CBOR value as output.

        CHUNK payloads = complete, independently decodable CBOR values.

        Streams might never end (logs, video, real-time data), so each CHUNK must be
        processable immediately without waiting for END frame.

        For bytes/str: split raw data, encode each chunk as complete value
        For other types: encode once (typically small)

        Each CHUNK payload can be decoded independently: cbor2.loads(chunk.payload)
        Seq is assigned by SyncFrameWriter — pass 0 as placeholder.
        Awaits (blocks) per chunk when the flow-control window is exhausted (L9).
        Raises: RuntimeError on write failure."""
        self._ensure_stream_started()

        # Split large byte/text data, encode each chunk as complete CBOR value
        if isinstance(value, bytes):
            # Byte emissions COALESCE (the per-token path): on a scalar
            # stream a CBOR-bytes chunk is pure byte-stream continuation, so
            # small rapid emissions accumulate and ship as one chunk per
            # size/age threshold; close() flushes the tail before STREAM_END.
            if not value:
                return
            batch = self._coalesce.append(value)
            if batch is not None:
                self._write_coalesced_batch(batch)

        elif isinstance(value, str):
            # ORDERING BARRIER: a non-bytes value must not overtake bytes
            # still sitting in the coalescing buffer.
            self.flush()
            # Split string BEFORE encoding, encode each chunk as str
            str_bytes = value.encode('utf-8')
            offset = 0
            while offset < len(str_bytes):
                chunk_size = min(self.max_chunk, len(str_bytes) - offset)
                # Ensure we split on UTF-8 character boundaries
                while chunk_size > 0:
                    try:
                        chunk_str = str_bytes[offset:offset + chunk_size].decode('utf-8')
                        break
                    except UnicodeDecodeError:
                        chunk_size -= 1
                if chunk_size == 0:
                    raise RuntimeError("Cannot split string on character boundary")

                # Encode as complete str - independently decodable
                cbor_payload = cbor2.dumps(chunk_str)

                with self.chunk_lock:
                    idx = self.chunk_index
                    self.chunk_index += 1

                # Seq=0 placeholder — SyncFrameWriter assigns the real seq
                frame = Frame.chunk(self.request_id, self.stream_id, 0, cbor_payload, idx, compute_checksum(cbor_payload))
                frame.routing_id = self.routing_id  # Propagate XID from incoming REQ
                self._acquire_credit()
                self.writer.write(frame)

                offset += len(chunk_str.encode('utf-8'))

        elif isinstance(value, list):
            self.flush()
            # Array: send each element as independent CBOR chunk
            for element in value:
                cbor_payload = cbor2.dumps(element)

                with self.chunk_lock:
                    idx = self.chunk_index
                    self.chunk_index += 1

                frame = Frame.chunk(self.request_id, self.stream_id, 0, cbor_payload, idx, compute_checksum(cbor_payload))
                frame.routing_id = self.routing_id  # Propagate XID from incoming REQ
                self._acquire_credit()
                self.writer.write(frame)

        elif isinstance(value, dict):
            self.flush()
            # Map: send each entry as [key, value] pair chunk
            for key, val in value.items():
                entry = [key, val]
                cbor_payload = cbor2.dumps(entry)

                with self.chunk_lock:
                    idx = self.chunk_index
                    self.chunk_index += 1

                frame = Frame.chunk(self.request_id, self.stream_id, 0, cbor_payload, idx, compute_checksum(cbor_payload))
                frame.routing_id = self.routing_id  # Propagate XID from incoming REQ
                self._acquire_credit()
                self.writer.write(frame)

        else:
            self.flush()
            # For other types (int, float, bool, None): encode as single chunk
            cbor_payload = cbor2.dumps(value)

            with self.chunk_lock:
                idx = self.chunk_index
                self.chunk_index += 1

            frame = Frame.chunk(self.request_id, self.stream_id, 0, cbor_payload, idx, compute_checksum(cbor_payload))
            frame.routing_id = self.routing_id  # Propagate XID from incoming REQ
            self._acquire_credit()
            self.writer.write(frame)

    def _write_coalesced_batch(self, batch: bytes) -> None:
        """Ship one coalesced batch: split at ``max_chunk``, each piece one
        CBOR-bytes CHUNK, one credit per chunk."""
        offset = 0
        while offset < len(batch):
            chunk_size = min(self.max_chunk, len(batch) - offset)
            chunk_bytes = batch[offset:offset + chunk_size]
            cbor_payload = cbor2.dumps(chunk_bytes)
            with self.chunk_lock:
                idx = self.chunk_index
                self.chunk_index += 1
            frame = Frame.chunk(self.request_id, self.stream_id, 0, cbor_payload, idx, compute_checksum(cbor_payload))
            frame.routing_id = self.routing_id
            self._acquire_credit()
            self.writer.write(frame)
            offset += chunk_size

    def flush(self) -> None:
        """Ship any coalesced-but-unsent bytes to the wire now. ``close()``
        calls this; handlers only need it for explicit mid-stream latency
        barriers."""
        batch = self._coalesce.take()
        if batch is not None:
            self._write_coalesced_batch(batch)

    def close(self) -> None:
        """End this stream: its coalesced tail, then its STREAM_END. A stream
        nothing was written to is opened first, in write mode. Exactly once.

        This ends ONE output. The request is ended by the runtime, with
        `end_frame()`, once every output has been.
        """
        with self.stream_lock:
            if self.closed:
                raise HandlerError(f"stream {self.stream_id} is already closed")
        self._ensure_stream_started(is_sequence=bool(self._is_sequence_mode))

        # Coalesced tail bytes ship BEFORE the STREAM_END that promises the
        # chunk count — flushing here is what makes coalescing lossless.
        self.flush()

        # STREAM_END (seq assigned by SyncFrameWriter). Unbounded streams
        # (started via start_unbounded) carry no chunk_count promise (L16).
        if self.unbounded:
            stream_end = Frame.stream_end_unbounded(self.request_id, self.stream_id)
        else:
            stream_end = Frame.stream_end(self.request_id, self.stream_id, self.chunk_index)
        stream_end.routing_id = self.routing_id  # Propagate XID from incoming REQ
        self.writer.write(stream_end)
        with self.stream_lock:
            self.closed = True

    def end_frame(self) -> Frame:
        """The END that closes the whole request. It carries the terminal
        metadata (L3/L5): the handler's declared final status (via
        `finish()`), or the 1.0 default. Final progress rides IN the terminal
        frame — it cannot race it."""
        declared = self.take_final_status()
        progress = declared.progress if declared is not None else 1.0
        message = declared.message if declared is not None else None
        end_frame = Frame.end_ok_with(self.request_id, None, progress, message)
        end_frame.routing_id = self.routing_id  # Propagate XID from incoming REQ
        return end_frame

    def write(self, data: bytes) -> None:
        """Write raw bytes as output, split into max_chunk-sized CHUNK frames.

        Unlike emit_cbor which CBOR-encodes the value, this sends raw bytes
        directly as frame payloads. Each chunk is independently processable.

        Awaits (blocks) per chunk when the flow-control window is exhausted
        (L9); the receiver's consumption replenishes it. `blocking_write` is
        an alias — see class docstring.
        """
        self._ensure_stream_started()
        # Raw-payload writes never coalesce; barrier-flush so they cannot
        # overtake buffered CBOR-bytes emissions on the same stream.
        self.flush()
        offset = 0
        while offset < len(data):
            chunk_size = min(self.max_chunk, len(data) - offset)
            chunk_payload = data[offset:offset + chunk_size]

            with self.chunk_lock:
                idx = self.chunk_index
                self.chunk_index += 1

            frame = Frame.chunk(self.request_id, self.stream_id, 0, chunk_payload, idx, compute_checksum(chunk_payload))
            frame.routing_id = self.routing_id
            self._acquire_credit()
            self.writer.write(frame)

            offset += chunk_size

    def blocking_write(self, data: bytes) -> None:
        """Alias for `write` — see class docstring on the blocking/async split."""
        self.write(data)

    def emit_list_item(self, value: Any) -> None:
        """Emit a single CBOR value as one item in an RFC 8742 CBOR sequence.

        For list outputs: the receiver concatenates raw frame payloads and stores
        the result as a CBOR sequence. This method CBOR-encodes the value, then
        splits the encoded bytes across chunk frames at max_chunk boundaries.
        The receiver's concatenation reconstructs the original CBOR encoding,
        producing exactly one self-delimiting CBOR value in the sequence per call.

        Unlike emit_cbor (which re-wraps each piece as a separate CBOR value),
        this sends raw CBOR bytes as frame payloads directly.

        Awaits (blocks) per chunk when the flow-control window is exhausted
        (L9). `blocking_emit_list_item` is an alias — see class docstring.

        Declares the stream sequence-mode on STREAM_START (`is_sequence=True`)
        — REQUIRED so the receiver's demux reassembles multi-fragment items
        at item granularity (RFC 8742) instead of trying to decode each raw
        fragment as an independent CBOR value.
        """
        self._ensure_stream_started(is_sequence=True)
        cbor_bytes = cbor2.dumps(value)

        offset = 0
        while offset < len(cbor_bytes):
            chunk_size = min(self.max_chunk, len(cbor_bytes) - offset)
            chunk_payload = cbor_bytes[offset:offset + chunk_size]

            with self.chunk_lock:
                idx = self.chunk_index
                self.chunk_index += 1

            frame = Frame.chunk(self.request_id, self.stream_id, 0, chunk_payload, idx, compute_checksum(chunk_payload))
            frame.routing_id = self.routing_id
            self._acquire_credit()
            self.writer.write(frame)

            offset += chunk_size

    def blocking_emit_list_item(self, value: Any) -> None:
        """Alias for `emit_list_item` — see class docstring on the blocking/async split."""
        self.emit_list_item(value)

    def emit_log(
        self, level: str, attribution_class: AttributionClass, message: str,
        arg_urn: Optional[str] = None,
    ) -> None:
        """Emit a log message at the given level.
        Sends a LOG frame (side-channel, does not affect response stream).
        Seq assigned by SyncFrameWriter. Never credited (L14) — control
        frames must flow even while the data window is exhausted."""
        frame = Frame.log(self.request_id, level, attribution_class, message, arg_urn)
        frame.routing_id = self.routing_id  # Propagate XID from incoming REQ
        self.writer.write(frame)

    def progress(self, progress: float, message: str) -> None:
        """Emit a progress update with a human-readable status message, which
        may be empty. The value is clamped to [0, 1]; NaN is refused with a
        ValueError naming it, and nothing is sent. Never credited (L14) —
        control frames must flow even while the data window is exhausted."""
        frame = Frame.progress(self.request_id, wire_progress(progress), message)
        frame.routing_id = self.routing_id
        self.writer.write(frame)

    def progress_sender(self) -> "ProgressSender":
        """Create a detached progress sender that can be moved into background threads.

        The returned ProgressSender is thread-safe and can emit progress and log
        frames from any thread without holding a reference to this ThreadSafeEmitter.
        Use this when blocking work (FFI model loads, inference) needs to emit
        per-token or keepalive progress from a dedicated thread.
        """
        return ProgressSender(
            writer=self.writer,
            request_id=self.request_id,
            routing_id=self.routing_id,
        )


class ProgressSender:
    """Detached progress/log emitter that can be moved into background threads.

    Holds a SyncFrameWriter and the request routing info needed to
    construct LOG frames. Thread-safe by construction (delegates to SyncFrameWriter).
    """

    def __init__(self, writer: SyncFrameWriter, request_id: MessageId, routing_id: Optional[MessageId]):
        self._writer = writer
        self._request_id = request_id
        self._routing_id = routing_id

    def progress(self, progress: float, message: str) -> None:
        """Emit a progress update with a human-readable status message, which
        may be empty. The value is clamped to [0, 1]; NaN is refused with a
        ValueError naming it, and nothing is sent."""
        frame = Frame.progress(self._request_id, wire_progress(progress), message)
        frame.routing_id = self._routing_id
        self._writer.write(frame)

    def log(
        self, level: str, attribution_class: AttributionClass, message: str,
        arg_urn: Optional[str] = None,
    ) -> None:
        """Emit a log message."""
        frame = Frame.log(self._request_id, level, attribution_class, message, arg_urn)
        frame.routing_id = self._routing_id
        self._writer.write(frame)


# =============================================================================
# OP-BASED HANDLER SYSTEM — handlers implement ops.Op[None]
# =============================================================================

@dataclass
class _ResponseOutput:
    """One output a request answers on (13.2 §Outputs), and its stream."""
    #: The output's media URN: its identity, and — for an output other than
    #: the main one — what its STREAM_START names.
    urn: MediaUrn
    #: What a failure names the output by: its declared name, or its media URN
    #: for the void `out=` of a cap that declares no output.
    name: str
    #: Whether the cap requires this output. When the handler returns without
    #: writing to it, a required sequence is sent empty (a sequence of no
    #: items); a required single value fails the request, since an empty value
    #: is not known to be of the output's type; an optional output is not sent
    #: — it did not fire.
    required: bool
    #: The declared cardinality: whether a required output never written is an
    #: empty sequence or a missing value.
    is_sequence: bool
    stream: Any


class ResponseOutputs:
    """The outputs of the cap a request is for: its main output and every
    other output its definition declares, each with a stream of its own.

    A cap answers with one stream per output it declares. The stream of its
    main output names none — it is the cap's answer; the stream of another
    output names the output it is (STREAM_START key 21).
    """

    def __init__(self, cap_urn: str, implementation: str, main: _ResponseOutput,
                 others: List[_ResponseOutput]) -> None:
        self.cap_urn = cap_urn
        #: What a failure names the cartridge serving the cap by: its
        #: manifest's name.
        self.implementation = implementation
        self._main = main
        self._others = others

    @classmethod
    def for_cap(
        cls,
        cap_urn: str,
        definition: Cap,
        implementation: str,
        open: Callable[[str], Any],
    ) -> "ResponseOutputs":
        """The outputs of `cap_urn` as `definition` declares them: the
        definition the runtime serves the request's cap with
        (`_definition_for`), the runtime's own for its built-in caps and the
        manifest's for every other. `implementation` is what a failure names
        the cartridge by.

        `open` builds one stream from the default label its STREAM_START
        carries. The main output's default is the label the cap URN's effect
        derives (`derive_response_media`) and it names no output; another
        output's is its own media URN, or the cap's declared input when it
        carries the input, and it names itself. Each stream holds what its
        handler states of it to its `LabelRule`. A cap whose `out=` is void
        has no output: its main stream exists for progress and logs, and is
        never opened on the handler's behalf.
        """
        try:
            cap = CapUrn.from_string(cap_urn)
        except Exception as e:
            raise CapUrnError(f"'{cap_urn}': {e}")

        def parse(urn: str) -> MediaUrn:
            try:
                return MediaUrn.from_string(urn)
            except Exception as e:
                raise HandlerError(
                    f"cap '{cap_urn}' declares an output that is not a media URN ('{urn}'): {e}"
                )

        declared_main = definition.main_output()
        out_spec = str(cap.out_spec())
        out_is_void = parse(out_spec).is_equivalent(parse(MEDIA_VOID))
        stream = open(derive_response_media(cap_urn)).with_label_rule(LabelRule.for_main_output(cap))

        if declared_main is not None:
            main = _ResponseOutput(
                urn=parse(declared_main.media_urn),
                name=declared_main.name,
                required=not declared_main.optional,
                is_sequence=declared_main.is_sequence,
                stream=stream,
            )
        elif out_is_void:
            main = _ResponseOutput(
                urn=parse(out_spec), name=out_spec, required=False, is_sequence=False, stream=stream,
            )
        else:
            raise HandlerError(
                f"the definition of cap '{definition.urn_string()}' declares no output for its out= '{out_spec}'"
            )

        others: List[_ResponseOutput] = []
        for output in definition.get_outputs():
            if output is declared_main:
                continue
            urn = parse(output.media_urn)
            if output.carries == OUTPUT_CARRIES_INPUT:
                label, rule = str(cap.in_spec()), LabelRule.fixed()
            else:
                label, rule = output.media_urn, LabelRule.within(urn)
            others.append(_ResponseOutput(
                urn=urn,
                name=output.name,
                required=not output.optional,
                is_sequence=output.is_sequence,
                stream=open(label).naming_output(output.media_urn).with_label_rule(rule),
            ))
        return cls(cap_urn, implementation, main, others)

    @classmethod
    def undeclared(cls, stream: Any) -> "ResponseOutputs":
        """One undeclared output on a stream built elsewhere: what a request
        has when it is made from a bare stream (`Request(...)`). Nothing is
        known of the output, so nothing is sent for it unless the handler
        writes."""
        return cls(
            "",
            "",
            _ResponseOutput(
                urn=MediaUrn.from_string(MEDIA_IDENTITY),
                name=MEDIA_IDENTITY,
                required=False,
                is_sequence=False,
                stream=stream,
            ),
            [],
        )

    def main(self) -> Any:
        """The main output's stream."""
        return self._main.stream

    def _all(self) -> List[_ResponseOutput]:
        return [self._main] + self._others

    def stream_for(self, media_urn: str) -> Any:
        """The stream of the output `media_urn` identifies, by tagged-URN
        equivalence — the way an input stream is found. Raises
        UnknownOutputError for a URN the cap does not declare."""
        try:
            wanted = MediaUrn.from_string(media_urn)
        except Exception:
            raise UnknownOutputError(self.cap_urn, media_urn)
        for output in self._all():
            if output.urn.is_equivalent(wanted):
                return output.stream
        raise UnknownOutputError(self.cap_urn, media_urn)

    def finish(self) -> None:
        """End every output once the handler has returned successfully: a
        stream the handler wrote to is closed; a required sequence it never
        wrote to is opened and closed empty; an optional output it never wrote
        to sends nothing. A required single value it never wrote to fails the
        request (``HandlerError``), before any output is closed: an empty value
        is not known to be of the output's type."""
        for output in self._all():
            if output.required and not output.is_sequence and not output.stream.is_started():
                raise HandlerError(
                    f"{self.implementation} did not give its output '{output.name}', "
                    f"which {self.cap_urn} requires as one value"
                )
        for output in self._all():
            if not output.stream.is_started():
                if not output.required:
                    continue
                output.stream.start(True, None)
            output.stream.close()


class Request:
    """Bundles capdag I/O for WetContext. Op handlers extract this from WetContext
    to access streaming input, the output streams, and peer invocation.
    """

    def __init__(self, input_package: "InputPackage", emitter: "StreamEmitter", peer: "PeerInvoker",
                 network: "NetworkAccess"):
        """A request that has the one output `emitter` is."""
        self._input = input_package
        self._outputs = ResponseOutputs.undeclared(emitter)
        self._peer = peer
        self._network = network
        self._consumed = False
        self._lock = threading.Lock()

    @classmethod
    def with_outputs(
        cls, input_package: "InputPackage", outputs: ResponseOutputs, peer: "PeerInvoker",
        network: "NetworkAccess",
    ) -> "Request":
        """A request that answers on the declared outputs of its cap."""
        request = cls(input_package, outputs.main(), peer, network)
        request._outputs = outputs
        return request

    def take_input(self) -> "InputPackage":
        """Take the input package. Can only be called once — second call raises error."""
        with self._lock:
            if self._consumed:
                raise HandlerError("Input already consumed")
            self._consumed = True
            return self._input

    def emitter(self) -> "StreamEmitter":
        """The main output's stream: the output whose media URN is the cap
        URN's `out=`."""
        return self._outputs.main()

    def output_for(self, media_urn: str) -> "StreamEmitter":
        """The stream of the declared output `media_urn` identifies
        (tagged-URN equivalence). The main output's URN gives the same stream
        as `emitter()`. A URN the cap does not declare is an
        UnknownOutputError."""
        return self._outputs.stream_for(media_urn)

    def peer(self) -> "PeerInvoker":
        """Access the peer invoker."""
        return self._peer

    def network(self) -> "NetworkAccess":
        """The host's live network policy (12.2 §Policy). Code that reaches
        the network asks it before every call; it reads the runtime's current
        policy, never one taken when this request was dispatched."""
        return self._network


class NetworkRefused(ClassifiedError):
    """A call that was not made. The operator's own setting refusing the
    work is ``user`` — never retried, never tolerated (17.2); a call refused
    because no policy was ever given is a defect, ``internal``.
    (matches Rust bifaci::policy::NetworkRefused)"""

    def __init__(self, policy: Optional[NetworkPolicy], reach: Reach):
        self.policy = policy
        self.reach = reach
        if policy is None:
            super().__init__(
                NETWORK_POLICY_UNSET_CODE, AttributionClass.INTERNAL,
                f"no network policy has been given to this cartridge, so nothing may reach {reach.describe()}",
            )
        else:
            super().__init__(
                NETWORK_POLICY_CODE, AttributionClass.USER,
                f"the network policy is '{policy.as_str()}', which does not allow reaching {reach.describe()}",
            )


class NetworkAccess:
    """A handler's view of the live network policy: cheap to pass to the
    code that opens connections, which asks it before every call.
    (matches Rust bifaci::policy::NetworkAccess)"""

    def __init__(self, live: LivePolicy):
        self._live = live

    def allow(self, reach: Reach) -> None:
        """Raise NetworkRefused unless a call of this reach may be made now,
        under the policy in force at this moment."""
        current = self._live.current()
        if current is None:
            raise NetworkRefused(None, reach)
        if not current.network.allows(reach):
            raise NetworkRefused(current.network, reach)

    def policy(self) -> Optional[NetworkPolicy]:
        """The policy in force now, None before the first one was given."""
        current = self._live.current()
        return None if current is None else current.network


class InputStream:
    """A single input stream — yields decoded CBOR values with optional
    per-item metadata from CHUNK frames, delivered INCREMENTALLY as they
    arrive off the wire (protocol v4, L16) — never buffered to completion.
    Handler never sees Frame, STREAM_START, STREAM_END, checksum, seq, or index.

    Metadata semantics depend on mode:
    - Non-sequence: `stream_meta()` returns the STREAM_START metadata (whole-stream).
    - Sequence: `recv()` delivers per-item metadata from CHUNK frames.

    `recv()` returns one of: ``None`` (stream ended), an ``Exception``
    instance (a decode/protocol error — inspect or raise it), or a
    ``(value, meta)`` tuple. This mirrors the Rust reference's
    ``Option<Result<(Value, Option<StreamMeta>), StreamError>>`` without a
    dedicated Result wrapper type — callers that don't care about the error
    path can just check `isinstance(item, Exception)`.
    """

    def __init__(
        self,
        media_urn: str,
        stream_meta: Optional[dict],
        q: queue.Queue,
        unbounded: bool = False,
        grants: Optional[InputGrantEmitter] = None,
    ):
        self._media_urn = media_urn
        self._stream_meta = stream_meta
        self._queue = q
        self._unbounded = unbounded
        self._grants = grants

    def media_urn(self) -> str:
        return self._media_urn

    def stream_meta(self) -> Optional[dict]:
        """Stream-level metadata from STREAM_START (non-sequence mode)."""
        return self._stream_meta

    def is_unbounded(self) -> bool:
        """Whether the sender declared this stream unbounded — no length
        promise; consume incrementally with `recv()`, never with the
        `collect_*` buffering helpers (L16)."""
        return self._unbounded

    def recv(self):
        """Receive the next (value, meta) item, an Exception on a stream
        error, or None when the stream ends.

        Consumption replenishes the sender's flow-control window (L10) — a
        slow handler naturally throttles the producer. About to block:
        flushes any pending batched grant first (L10 deadlock-freedom rule)
        — the producer may be stalled waiting for exactly this credit.
        """
        try:
            item = self._queue.get_nowait()
        except queue.Empty:
            if self._grants is not None:
                self._grants.flush()
            item = self._queue.get()
        if item is not None and not isinstance(item, Exception) and self._grants is not None:
            self._grants.consumed()
        return item

    def recv_data(self):
        """Like `recv()` but discards per-item metadata: value, Exception, or None."""
        item = self.recv()
        if item is None or isinstance(item, Exception):
            return item
        value, _meta = item
        return value

    def _check_bounded(self, method: str) -> None:
        """Refuse buffering on unbounded streams (L16) — buffering an
        unbounded stream is unbounded memory; the failure must be explicit,
        not an OOM."""
        if self._unbounded:
            raise StreamError(
                f"{method} refused: stream is unbounded (no length promise) — "
                "consume incrementally with recv() (L16)"
            )

    def collect_items(self) -> List[Tuple[bytes, Optional[dict]]]:
        """Collect each chunk as a separate item with its metadata.
        For sequence streams (is_sequence=True), each delivered value is one
        item. Returns a list of (raw_bytes, optional_per_item_meta).

        Fails hard on streams declared unbounded (L16)."""
        self._check_bounded("collect_items")
        items: List[Tuple[bytes, Optional[dict]]] = []
        while True:
            item = self.recv()
            if item is None:
                break
            if isinstance(item, Exception):
                raise item
            value, meta = item
            if isinstance(value, bytes):
                b = value
            elif isinstance(value, str):
                b = value.encode("utf-8")
            else:
                b = cbor2.dumps(value)
            items.append((b, meta))
        return items

    def collect_bytes(self) -> bytes:
        """Collect all chunks into a single byte vector. Extracts inner
        bytes from bytes/str values and concatenates; other types are
        CBOR-encoded. Per-item metadata is discarded.

        Fails hard on streams declared unbounded (L16) — there is no finite
        buffer for a stream with no length promise."""
        self._check_bounded("collect_bytes")
        result = bytearray()
        while True:
            item = self.recv()
            if item is None:
                return bytes(result)
            if isinstance(item, Exception):
                raise item
            value, _meta = item
            if isinstance(value, bytes):
                result.extend(value)
            elif isinstance(value, str):
                result.extend(value.encode("utf-8"))
            else:
                result.extend(cbor2.dumps(value))

    def collect_value(self):
        """Collect a single CBOR value (expects exactly one chunk).
        Per-item metadata is discarded.

        Fails hard on streams declared unbounded (L16)."""
        self._check_bounded("collect_value")
        item = self.recv()
        if item is None:
            raise StreamError("Stream closed")
        if isinstance(item, Exception):
            raise item
        value, _meta = item
        return value


class InputPackage:
    """The bundle of all input arg streams for one request. Yields
    InputStream objects as STREAM_START frames arrive from the wire — LIVE,
    not buffered to completion. Returns None after END (all args delivered).
    """

    def __init__(self, q: queue.Queue):
        self._queue = q

    def recv(self):
        """Get the next input stream, an Exception on a demux-level protocol
        error, or None at request end."""
        return self._queue.get()

    def collect_all_bytes(self) -> bytes:
        """Collect all streams' bytes into a single byte vector.

        WARNING: Only call this if you know all streams are finite (and
        bounded — this fails hard on any unbounded stream, L16)."""
        result = bytearray()
        while True:
            stream = self.recv()
            if stream is None:
                return bytes(result)
            if isinstance(stream, Exception):
                raise stream
            result.extend(stream.collect_bytes())

    def collect_streams(self) -> List[Tuple[str, bytes, Optional[dict]]]:
        """Collect each stream individually into a list of
        (media_urn, bytes, stream_meta) triples. Each stream's bytes are
        accumulated separately — NOT concatenated. Use `find_stream()`
        helpers to retrieve args by URN pattern matching.

        WARNING: Only call this if you know all streams are finite."""
        result: List[Tuple[str, bytes, Optional[dict]]] = []
        while True:
            stream = self.recv()
            if stream is None:
                return result
            if isinstance(stream, Exception):
                raise stream
            urn = stream.media_urn()
            meta = stream.stream_meta()
            data = stream.collect_bytes()
            result.append((urn, data, meta))


class LiveFeedContext:
    """Runtime-side context for LIVE-FEED reference resolution (13.2
    §Reference Media, live family). An incoming stream whose media URN
    carries the ``live`` marker is a reference: the demux accumulates its
    selector value, opens the feed through the cartridge's own live families
    or the built-in device dispatch, and delivers an UNBOUNDED SEQUENCE
    ``InputStream`` labeled with the arg's stdin content URN. Opened feeds
    register their handles for stop. (matches Rust LiveFeedContext)"""

    def __init__(self, cap_urn: str, manifest, families, overruns_counter, handles: list):
        # Canonical rendering so the manifest lookup compares
        # canonical-to-canonical, independent of surface spelling.
        self._cap_urn = CapUrn.from_string(cap_urn).to_string()
        self._manifest = manifest
        # The families this runtime resolves: the cartridge's own, then the
        # built-in devices.
        self._families = families
        self._overruns_counter = overruns_counter
        self._handles = handles

    def is_live_feed(self, media_urn_str: str) -> bool:
        """Whether a stream labelled ``media_urn_str`` is a live reference
        this runtime opens as a source: a live reference no registered live
        output covers. A live output's reference is its selector record,
        which the output's opener cap is given as an argument (13.2 §Live
        outputs)."""
        try:
            urn = MediaUrn.from_string(media_urn_str)
        except Exception:
            return False
        return urn.is_live_feed() and not self._families.is_output(urn)

    def _find_arg(self, incoming: MediaUrn):
        cap_def = next(
            (c for c in self._manifest.all_caps() if c.urn.to_string() == self._cap_urn),
            None,
        )
        if cap_def is None:
            return None
        for arg in cap_def.args:
            try:
                arg_urn = MediaUrn.from_string(arg.media_urn)
            except Exception:
                continue
            if arg_urn.is_equivalent(incoming):
                return arg
        return None

    def _find_main_input_arg(self):
        """The cap's MAIN INPUT arg (the stdin-sourced arg carrying ``in=``,
        via the encapsulated ``CapArg.is_main_input`` predicate) — the arg a
        transport-blind cap consumes a live feed's CONTENT through."""
        cap_def = next(
            (c for c in self._manifest.all_caps() if str(c.urn) == self._cap_urn),
            None,
        )
        if cap_def is None:
            return None
        from capdag.urn.cap_urn import CapUrn

        try:
            in_spec = CapUrn.from_string(self._cap_urn).in_media_urn()
        except Exception:
            return None
        return next((a for a in cap_def.args if a.is_main_input(in_spec)), None)

    def resolve(self, reference_urn: str, selector_bytes: bytes) -> "InputStream":
        """Resolve the live reference into an open feed and the InputStream
        delivering it, by one of two arg matches (13.2 §Reference Media):
        an EXPLICIT reference arg (urn equivalent to the reference; content
        label = its stdin urn), else the cap's MAIN INPUT — the registered
        provider's ``content_urn()`` must conform to it, and labels the
        delivered stream. Hard errors on: a device reference (the host that
        runs the plan opens every device feed, never a cartridge), no
        matching arg, no stdin source, ``is_sequence=false``, non-conforming
        family content, an unparseable selector, or an opener failure.
        (matches Rust LiveFeedContext::resolve)"""
        from capdag.bifaci.live_feed import (
            DELIVERY_QUEUE_CAP,
            LiveFeedSelector,
            content_urn_for,
            device_feed_refused,
        )

        incoming = MediaUrn.from_string(reference_urn)
        if content_urn_for(incoming) is not None:
            raise StreamError(device_feed_refused(reference_urn))
        arg = self._find_arg(incoming)
        if arg is not None:
            stdin_urn = None
            for source in arg.sources:
                stdin = getattr(source, "stdin", None)
                if stdin is not None:
                    stdin_urn = stdin
                    break
            if stdin_urn is None:
                raise StreamError(
                    f"live-feed arg '{arg.media_urn}' on cap '{self._cap_urn}' declares "
                    f"no stdin source — a live reference must resolve to piped content "
                    f"(13.2 §Reference Media)"
                )
            content_urn = stdin_urn
        else:
            arg = self._find_main_input_arg()
            if arg is None:
                raise StreamError(
                    f"cap '{self._cap_urn}' declares no arg matching live-feed "
                    f"reference '{reference_urn}' and no stdin-sourced main input "
                    f"to resolve it against"
                )
            provider_content = self._families.content_urn_for(incoming)
            if provider_content is None:
                raise StreamError(
                    f"live reference '{reference_urn}' is in no live family this "
                    f"cartridge registered (13.2 §Reference Media)"
                )
            content = MediaUrn.from_string(provider_content)
            main_urn = MediaUrn.from_string(arg.media_urn)
            # What the family delivers is a value; the arg is a declared type.
            if not content.satisfies(main_urn):
                raise StreamError(
                    f"live-feed reference '{reference_urn}' delivers "
                    f"'{provider_content}' which does not fit cap "
                    f"'{self._cap_urn}' main input '{arg.media_urn}' — this machine "
                    f"cannot consume that feed"
                )
            content_urn = provider_content
        if not arg.is_sequence:
            raise StreamError(
                f"live-feed arg '{arg.media_urn}' on cap '{self._cap_urn}' must "
                f"declare is_sequence=true — a live feed is an unbounded SEQUENCE "
                f"of items"
            )
        try:
            selector = LiveFeedSelector.parse(selector_bytes)
        except Exception as e:
            raise StreamError(str(e))
        delivery: queue.Queue = queue.Queue(maxsize=DELIVERY_QUEUE_CAP)
        try:
            opened = self._families.open(
                reference_urn, selector, delivery, self._overruns_counter
            )
        except Exception as e:
            raise StreamError(str(e))
        opened.handle.bind_source(reference_urn, opened.stream_meta)
        self._handles.append(opened.handle)
        # A sequence input that streams is fed the feed live. One that does
        # not reads the feed whole (decision 23): its items are spooled as
        # they arrive, and given as one bounded sequence once the feed ends —
        # by its stop condition, its source's end, or a close.
        if arg.streaming:
            return InputStream(
                media_urn=content_urn,
                stream_meta=opened.stream_meta,
                q=delivery,
                unbounded=True,
                grants=None,
            )
        return InputStream(
            media_urn=content_urn,
            stream_meta=opened.stream_meta,
            q=_spool_feed_whole(delivery, reference_urn),
            unbounded=False,
            grants=None,
        )


def _spool_feed_whole(feed: queue.Queue, reference_urn: str) -> queue.Queue:
    """The items of live feed ``feed``, given whole once it has ended: each
    item is written to a spool file as it arrives, never held in memory
    (L16), and when the feed ends they are delivered in order, as one bounded
    sequence, and the file removed. A feed that fails delivers its failure,
    and none of its items."""
    import tempfile
    from capdag.bifaci.live_feed import DELIVERY_QUEUE_CAP

    whole: queue.Queue = queue.Queue(maxsize=DELIVERY_QUEUE_CAP)

    def spool() -> None:
        descriptor, path = tempfile.mkstemp(prefix="capdag-live-spool-")
        try:
            count = 0
            with os.fdopen(descriptor, "wb") as spool_file:
                while True:
                    item = feed.get()
                    if item is None:
                        break
                    if isinstance(item, Exception):
                        whole.put(item)
                        whole.put(None)
                        return
                    value, meta = item
                    cbor2.dump([value, meta], spool_file)
                    count += 1
            with open(path, "rb") as spool_file:
                for _ in range(count):
                    value, meta = cbor2.load(spool_file)
                    whole.put((value, meta))
            whole.put(None)
        except OSError as e:
            whole.put(StreamError(
                f"the live feed '{reference_urn}', read whole, could not be spooled to '{path}': {e}"
            ))
            whole.put(None)
        finally:
            os.remove(path)

    threading.Thread(target=spool, daemon=True, name="live-feed-spool").start()
    return whole


def demux_multi_stream(
    raw_rx: queue.Queue,
    credit: Optional[InputCreditContext] = None,
    live_feed_ctx: Optional[LiveFeedContext] = None,
) -> InputPackage:
    """Demux for multi-stream mode (handler input). Spawns a background
    thread that reads the raw per-request Frame queue and splits it into
    per-stream InputStream channels, delivered LIVE as frames arrive — never
    buffered to completion (protocol v4, L16).

    `raw_rx` is fed by the main loop's live per-request routing: frames for
    this request are `put()` onto it as they arrive off the wire, even while
    this thread is still draining earlier ones. The loop below blocks on
    `raw_rx.get()` exactly like the Rust reference's `for frame in raw_rx`
    over a crossbeam receiver — it terminates on an explicit END/ERR frame,
    matching the wire protocol. A ``None`` is the runtime ending the frames
    before their END (the request was cancelled): every open stream, and the
    package, fail with ``StreamAbandoned``.

    Mirrors the Rust reference's `demux_multi_stream` (this mirror has no
    FilePathContext-driven CBOR-mode file materialization, so that branch of
    the reference is not ported — CLI-mode file-path resolution is handled
    entirely before frames reach this demux, see `build_payload_from_cli`).
    """
    streams_queue: queue.Queue = queue.Queue()

    def _worker() -> None:
        # stream_id -> per-stream item queue delivered to the handler.
        stream_channels: Dict[str, queue.Queue] = {}
        # Live-feed reference accumulators: stream_id -> (reference_urn,
        # accumulated selector-value payloads). Resolved on STREAM_END —
        # the value is a small reference, never the data (13.2).
        lf_accumulators: Dict[str, Tuple[str, list]] = {}
        # stream_id -> remaining credit window (L10/L12). Starts at the
        # negotiated initial_credit; handler consumption (grants) extends
        # it; a chunk arriving with the window at zero is a CREDIT_VIOLATION
        # that breaks that stream, and the request goes on. The demux itself
        # never blocks on this — it only accounts, so control frames keep
        # flowing regardless of data pressure.
        stream_windows: Dict[str, CreditWindow] = {}
        # stream_id -> item reassembly state for sequence-mode streams (see
        # `SeqReassembly` — frame payloads are RFC 8742 fragments, decoded
        # at item granularity).
        seq_reassembly: Dict[str, SeqReassembly] = {}

        def _close_all_open_streams() -> None:
            for tx in stream_channels.values():
                tx.put(None)
            stream_channels.clear()

        # The call's frames are checked in order with the proved model (12.4).
        flow = ReceivedFlow()

        while True:
            frame: Optional[Frame] = raw_rx.get()

            if frame is None:
                for tx in stream_channels.values():
                    tx.put(StreamAbandoned())
                _close_all_open_streams()
                streams_queue.put(StreamAbandoned())
                break

            violation = flow.receive(frame)
            if violation is not None:
                for tx in stream_channels.values():
                    tx.put(StreamError(violation))
                _close_all_open_streams()
                streams_queue.put(StreamError(violation))
                break

            if frame.frame_type == FrameType.STREAM_START:
                stream_id = frame.stream_id
                if stream_id is None:
                    streams_queue.put(StreamError("STREAM_START missing stream_id"))
                    break
                media_urn = frame.media_urn or ""
                # A request stream is an argument. Only a response stream says
                # which output it is: one that does so here was routed or
                # built wrong, and is not read as an argument.
                named = frame.output_urn()
                if named is not None:
                    _close_all_open_streams()
                    streams_queue.put(StreamError(
                        f"request stream '{stream_id}' names an output ('{named}'): "
                        "a request stream is an argument"
                    ))
                    break

                if live_feed_ctx is not None and live_feed_ctx.is_live_feed(media_urn):
                    lf_accumulators[stream_id] = (media_urn, [])
                    continue

                chunk_q: queue.Queue = queue.Queue()
                stream_channels[stream_id] = chunk_q
                grants: Optional[InputGrantEmitter] = None
                if credit is not None:
                    window = CreditWindow(credit.initial_credit)
                    stream_windows[stream_id] = window
                    grants = InputGrantEmitter(
                        writer=credit.writer,
                        rid=credit.rid,
                        xid=credit.xid,
                        stream_id=stream_id,
                        direction=CreditDirection.REQUEST,
                        window=window,
                    )
                if frame.is_sequence:
                    seq_reassembly[stream_id] = SeqReassembly(fragment_grants=grants)
                input_stream = InputStream(
                    media_urn=media_urn,
                    stream_meta=frame.meta,
                    q=chunk_q,
                    unbounded=frame.is_unbounded(),
                    grants=grants,
                )
                streams_queue.put(input_stream)

            elif frame.frame_type == FrameType.CHUNK:
                stream_id = frame.stream_id or ""

                # Live-feed reference accumulation — the demux consumes the
                # small selector value; it never reaches the handler.
                if stream_id in lf_accumulators:
                    if frame.payload:
                        lf_accumulators[stream_id][1].append(frame.payload)
                    continue

                # Credit-violation check (L12): a chunk arriving with nothing
                # left of its window is a CREDIT_VIOLATION: that stream is
                # broken and delivers the error to whoever reads it; the
                # request goes on.
                window = stream_windows.get(stream_id)
                if window is not None:
                    if not window.arrive():
                        tx = stream_channels.get(stream_id)
                        if tx is not None:
                            tx.put(StreamError(
                                f"CREDIT_VIOLATION: chunk received beyond the granted window "
                                f"on stream {stream_id} (L12)"
                            ))
                        continue

                tx = stream_channels.get(stream_id)
                if tx is not None and frame.payload:
                    payload = frame.payload
                    expected_checksum = frame.checksum
                    if expected_checksum is None:
                        tx.put(StreamError("CHUNK frame missing required checksum field"))
                        continue
                    actual = compute_checksum(payload)
                    if actual != expected_checksum:
                        tx.put(StreamError(
                            f"Checksum mismatch: expected={expected_checksum}, actual={actual}"
                        ))
                        continue
                    chunk_meta = frame.meta
                    seq = seq_reassembly.get(stream_id)
                    if seq is not None:
                        # Sequence stream: the payload is a raw RFC 8742
                        # fragment. Buffer it and deliver at ITEM granularity.
                        if len(seq.buf) == 0:
                            # First fragment of a new item carries the
                            # per-item metadata (emit_list_item contract).
                            seq.item_meta = chunk_meta
                        elif seq.fragment_grants is not None:
                            # Continuation fragment: credit it back
                            # immediately — the handler grants one frame per
                            # consumed ITEM, so without this an item
                            # spanning more frames than the credit window
                            # could never finish arriving.
                            seq.fragment_grants.continued()
                        seq.buf.extend(payload)
                        while True:
                            status, a, b = try_decode_sequence_item(bytes(seq.buf))
                            if status == "ok":
                                value, consumed = a, b
                                del seq.buf[:consumed]
                                meta = seq.item_meta
                                seq.item_meta = None
                                tx.put((value, meta))
                                if len(seq.buf) == 0:
                                    break
                            elif status == "prefix":
                                break  # need more frames
                            else:
                                tx.put(StreamError(f"CBOR decode error: {a}"))
                                seq.buf.clear()
                                break
                    else:
                        # Scalar stream: every frame payload is a
                        # self-contained CBOR value (`write` wraps each
                        # piece as its own Value).
                        try:
                            value = cbor2.loads(payload)
                            tx.put((value, chunk_meta))
                        except Exception as e:
                            tx.put(StreamError(f"CBOR decode error: {e}"))

            elif frame.frame_type == FrameType.STREAM_END:
                stream_id = frame.stream_id or ""
                # Live-feed reference ended — resolve: open the device
                # through the registered provider and deliver the unbounded
                # sequence stream (13.2 §Reference Media).
                if stream_id in lf_accumulators:
                    reference_urn, chunks = lf_accumulators.pop(stream_id)
                    selector_bytes = b""
                    for chunk_payload in chunks:
                        try:
                            value = cbor2.loads(chunk_payload)
                        except Exception:
                            selector_bytes += bytes(chunk_payload)
                            continue
                        if isinstance(value, bytes):
                            selector_bytes += value
                        elif isinstance(value, str):
                            selector_bytes += value.encode("utf-8")
                        else:
                            selector_bytes += cbor2.dumps(value)
                    try:
                        input_stream = live_feed_ctx.resolve(reference_urn, selector_bytes)
                    except Exception as e:
                        streams_queue.put(e if isinstance(e, StreamError) else StreamError(str(e)))
                        break
                    streams_queue.put(input_stream)
                    continue

                # Sequence stream ending mid-item is a truncation — surface
                # it, never silently drop the partial item.
                seq = seq_reassembly.pop(stream_id, None)
                tx = stream_channels.get(stream_id)
                if seq is not None and len(seq.buf) > 0 and tx is not None:
                    tx.put(StreamError(
                        f"sequence stream ended mid-item: {len(seq.buf)} trailing bytes "
                        "do not form a complete CBOR item"
                    ))
                tx = stream_channels.pop(stream_id, None)
                if tx is not None:
                    tx.put(None)
                stream_windows.pop(stream_id, None)

            elif frame.frame_type == FrameType.END:
                break

            elif frame.frame_type == FrameType.ERR:
                # Keep the peer's declared code/class/message structural —
                # never folded into prose (docs/failure-taxonomy.md).
                code = frame.error_code()
                attribution_class = frame.attribution_class()
                message = frame.error_message()
                if code is None or message is None:
                    err = ProtocolError("ERR frame missing required text code or message")
                    for tx in stream_channels.values():
                        tx.put(err)
                    _close_all_open_streams()
                    streams_queue.put(err)
                    break
                arg_urn = frame.attribution_arg_urn()
                hint = frame.error_hint()
                err = RemoteError(code, attribution_class, message, arg_urn, hint)
                for tx in stream_channels.values():
                    tx.put(err)
                _close_all_open_streams()
                streams_queue.put(RemoteError(code, attribution_class, message, arg_urn, hint))
                break

            else:
                pass  # Ignore LOG, HEARTBEAT, CREDIT, etc. — not demux concerns.

        _close_all_open_streams()
        streams_queue.put(None)

    threading.Thread(target=_worker, daemon=True).start()
    return InputPackage(streams_queue)


class OutputStream:
    """Synchronous output stream that emits STREAM_START/CHUNK/STREAM_END frames.

    Flow control (protocol v4, L9): when constructed with a `credit_router`,
    every CHUNK acquires one credit before it is sent — the receiver's
    consumption replenishes it. `write`/`emit_list_item` block the calling
    thread on an exhausted window; `blocking_write`/`blocking_emit_list_item`
    are aliases (this class is already thread-based/blocking throughout —
    matches `capdag.bifaci.credit`'s own alias idiom).
    """

    def __init__(
        self,
        writer: SyncFrameWriter,
        request_id: MessageId,
        stream_id: str,
        media_urn: str,
        routing_id: Optional[MessageId] = None,
        max_chunk: Optional[int] = None,
        credit_router: Optional[CreditRouter] = None,
        initial_credit: int = DEFAULT_INITIAL_CREDIT,
    ):
        self.writer = writer
        self.request_id = request_id
        self.stream_id = stream_id
        self.media_urn = media_urn
        self.routing_id = routing_id
        self.max_chunk = max_chunk if max_chunk is not None else DEFAULT_MAX_CHUNK
        self.chunk_index = 0
        # Write-coalescing buffer for scalar byte emissions (see CoalesceBuf).
        self._coalesce = CoalesceBuf()
        self.started = False
        self.closed = False
        # Whether this stream was started unbounded (no length promise, L16).
        self.unbounded = False
        self._lock = threading.Lock()
        # Per-stream flow-control window (L9). None = uncredited context —
        # writes never wait.
        self._credit_gate = CreditGate(initial_credit) if credit_router is not None else None
        self._credit_router = credit_router

    def label(self, media: MediaUrn) -> None:
        """A stream of a peer call's argument is no response: it is labelled
        with the URN its argument is delivered under, and takes no stated
        label (``LabelRule.FIXED``). (matches Rust OutputStream::label on an
        argument stream)"""
        with self._lock:
            if self.started:
                raise HandlerError(
                    f"the stream labelled '{self.media_urn}' cannot be labelled '{media}': "
                    "the label is stated before the stream starts"
                )
            LabelRule.fixed().check(self.media_urn, media)

    def _start_unlocked(
        self, is_sequence: bool = False, meta: Optional[dict] = None, unbounded: bool = False,
    ) -> None:
        if self.started:
            return
        # Register this stream's credit gate so inbound CREDIT frames find it.
        if self._credit_gate is not None and self._credit_router is not None:
            self._credit_router.register(self.request_id, self.stream_id, self._credit_gate)
        if unbounded:
            frame = Frame.stream_start_unbounded(
                self.request_id,
                self.stream_id,
                self.media_urn,
                is_sequence if is_sequence else None,
            )
        else:
            frame = Frame.stream_start(
                self.request_id,
                self.stream_id,
                self.media_urn,
                is_sequence if is_sequence else None,
            )
        if meta is not None:
            frame.meta = dict(meta)
        frame.routing_id = self.routing_id
        self.writer.write(frame)
        self.started = True
        self.unbounded = unbounded

    def start(self, is_sequence: bool = False, meta: Optional[dict] = None) -> None:
        """Emit STREAM_START exactly once."""
        with self._lock:
            self._start_unlocked(is_sequence=is_sequence, meta=meta)

    def start_unbounded(self, is_sequence: bool = False, meta: Optional[dict] = None) -> None:
        """Send STREAM_START for an UNBOUNDED stream — one that makes no
        length promise (L16). The receiver must consume it incrementally;
        buffering collectors refuse it. `close()` on an unbounded stream
        sends STREAM_END without a chunk_count. Otherwise identical to
        `start()`."""
        with self._lock:
            self._start_unlocked(is_sequence=is_sequence, meta=meta, unbounded=True)

    def _acquire_credit(self) -> None:
        """Acquire one chunk of credit, blocking if the window is exhausted.
        Uncredited streams return immediately. A closed gate (request
        terminated/cancelled) fails the write — the producer must stop (L13).
        """
        if self._credit_gate is not None:
            try:
                self._credit_gate.acquire(1)
            except CreditClosed as e:
                raise RuntimeError(str(e))

    def _write_chunk_payload(self, payload: bytes) -> None:
        self._acquire_credit()
        frame = Frame.chunk(
            self.request_id,
            self.stream_id,
            0,
            payload,
            self.chunk_index,
            compute_checksum(payload),
        )
        frame.routing_id = self.routing_id
        self.writer.write(frame)
        self.chunk_index += 1

    def write(self, data: bytes) -> None:
        """Write raw bytes. Splits into max_chunk pieces, each wrapped as
        CBOR bytes. Requires `start(False)` (write mode) to have been called
        first. Awaits (blocks) per chunk when the flow-control window is
        exhausted (L9)."""
        with self._lock:
            if self.closed:
                raise RuntimeError("OutputStream already closed")
            if not self.started:
                self._start_unlocked()
            # Coalesce: small writes accumulate and ship as one CHUNK once
            # the size or age threshold is crossed (see CoalesceBuf);
            # close() flushes the tail. Chunk boundaries on a scalar stream
            # are non-semantic, so this is invisible to every consumer.
            if not data:
                return
            batch = self._coalesce.append(data)
            if batch is not None:
                self._write_coalesced_batch(batch)

    def _write_coalesced_batch(self, batch: bytes) -> None:
        """Ship one coalesced batch: split at ``max_chunk``, each piece one
        CBOR-bytes CHUNK, one credit per chunk (inside
        ``_write_chunk_payload``). Caller holds ``self._lock``."""
        offset = 0
        while offset < len(batch):
            chunk_size = min(self.max_chunk, len(batch) - offset)
            self._write_chunk_payload(cbor2.dumps(batch[offset:offset + chunk_size]))
            offset += chunk_size

    def _flush_locked(self) -> None:
        batch = self._coalesce.take()
        if batch is not None:
            self._write_coalesced_batch(batch)

    def flush(self) -> None:
        """Ship any coalesced-but-unsent bytes to the wire now. ``close()``
        calls this; handlers only need it for explicit mid-stream latency
        barriers."""
        with self._lock:
            self._flush_locked()

    def blocking_write(self, data: bytes) -> None:
        """Alias for `write` — see class docstring on the blocking/async split."""
        self.write(data)

    def emit_cbor(self, value: Any) -> None:
        """Emit a CBOR value split into max_chunk-sized CHUNK payloads.
        Awaits (blocks) per chunk when the flow-control window is exhausted (L9)."""
        with self._lock:
            if self.closed:
                raise RuntimeError("OutputStream already closed")
            if not self.started:
                self._start_unlocked()

            if isinstance(value, bytes):
                # Byte emissions coalesce exactly like `write` — on a scalar
                # stream a CBOR-bytes chunk is pure byte-stream continuation.
                if not value:
                    return
                batch = self._coalesce.append(value)
                if batch is not None:
                    self._write_coalesced_batch(batch)
                return

            # ORDERING BARRIER: a non-bytes value must not overtake bytes
            # still sitting in the coalescing buffer.
            self._flush_locked()

            if isinstance(value, str):
                encoded = value.encode("utf-8")
                offset = 0
                while offset < len(encoded):
                    chunk_size = min(self.max_chunk, len(encoded) - offset)
                    while chunk_size > 0:
                        try:
                            chunk_str = encoded[offset:offset + chunk_size].decode("utf-8")
                            break
                        except UnicodeDecodeError:
                            chunk_size -= 1
                    if chunk_size == 0:
                        raise RuntimeError("Cannot split string on character boundary")
                    self._write_chunk_payload(cbor2.dumps(chunk_str))
                    offset += len(chunk_str.encode("utf-8"))
                return

            # An array goes as one chunk per element, and a map as one
            # [key, value] chunk per entry, so a receiver reads each as it
            # arrives (the Rust reference's `cbor_chunk_values`).
            if isinstance(value, list):
                for element in value:
                    self._write_chunk_payload(cbor2.dumps(element))
                return
            if isinstance(value, dict):
                for key, entry in value.items():
                    self._write_chunk_payload(cbor2.dumps([key, entry]))
                return

            self._write_chunk_payload(cbor2.dumps(value))

    def close(self) -> None:
        """Emit STREAM_END exactly once. Unbounded streams (started via
        `start_unbounded`) send STREAM_END with no chunk_count promise (L16)."""
        with self._lock:
            if self.closed:
                raise RuntimeError("OutputStream already closed")
            if not self.started:
                self._start_unlocked()
            # Coalesced tail bytes ship BEFORE the STREAM_END that promises
            # the chunk count — flushing here is what makes coalescing
            # lossless.
            self._flush_locked()
            if self.unbounded:
                frame = Frame.stream_end_unbounded(self.request_id, self.stream_id)
            else:
                frame = Frame.stream_end(self.request_id, self.stream_id, self.chunk_index)
            frame.routing_id = self.routing_id
            self.writer.write(frame)
            self.closed = True


class PeerCall:
    """Peer-call helper that owns request-level output streams and final END."""

    def __init__(
        self,
        writer: SyncFrameWriter,
        request_id: MessageId,
        response: Optional[PeerResponse] = None,
        routing_id: Optional[MessageId] = None,
        max_chunk: Optional[int] = None,
        credit_router: Optional[CreditRouter] = None,
        initial_credit: int = DEFAULT_INITIAL_CREDIT,
    ):
        self.writer = writer
        self.request_id = request_id
        self.response = response
        self.routing_id = routing_id
        self.max_chunk = max_chunk if max_chunk is not None else DEFAULT_MAX_CHUNK
        self.credit_router = credit_router
        self.initial_credit = initial_credit

    def arg(self, media_urn: str) -> OutputStream:
        """Create a new arg OutputStream for this peer call. Each arg is an
        independent stream (own stream_id, no routing_id), flow-controlled
        by the callee's consumption (L14)."""
        import uuid as _uuid

        return OutputStream(
            writer=self.writer,
            request_id=self.request_id,
            stream_id=str(_uuid.uuid4()),
            media_urn=media_urn,
            routing_id=self.routing_id,
            max_chunk=self.max_chunk,
            credit_router=self.credit_router,
            initial_credit=self.initial_credit,
        )

    def finish(self) -> Optional[PeerResponse]:
        frame = Frame.end(self.request_id, None)
        frame.routing_id = self.routing_id
        self.writer.write(frame)
        return self.response


# WetContext key for the Request object.
WET_KEY_REQUEST: str = "request"

# Factory function that creates a fresh Op[None] instance per invocation.
OpFactory = Callable[[], Op]


class IdentityOp(Op):
    """Standard identity handler — pure passthrough. Forwards all input to output, live."""

    async def perform(self, dry: DryContext, wet: WetContext) -> None:
        req: Request = wet.get_required(WET_KEY_REQUEST)
        input_pkg = req.take_input()
        started = False
        while True:
            stream = input_pkg.recv()
            if stream is None:
                break
            if isinstance(stream, Exception):
                raise HandlerError(f"Identity input error: {stream}")
            if not started:
                # Propagate the first input stream's meta (provenance context).
                req.emitter().start(False, stream.stream_meta())
                started = True
            while True:
                item = stream.recv()
                if item is None:
                    break
                if isinstance(item, Exception):
                    raise HandlerError(f"Identity chunk error: {item}")
                value, _meta = item
                req.emitter().emit_cbor(value)
        if not started:
            # No input streams arrived — still start and close the output.
            req.emitter().start(False, None)

    def metadata(self) -> OpMetadata:
        return OpMetadata.builder("IdentityOp") \
            .description("Pure passthrough — forwards all input to output") \
            .build()


class LiveOutputOp(Op):
    """The handler of a live output's ``opened_by`` cap (13.2 §Live outputs):
    its call is given the output's selector record under the output's
    reference and the content to write on its main input. The output is
    opened with the selector, given each item of the main input as it comes,
    and the call gives nothing (``media:void``); an output that fails fails
    the call, naming it. (matches Rust LiveOutputOp)"""

    def __init__(self, reference: str, opener) -> None:
        self._reference = reference
        self._opener = opener

    def _failed(self, what: str) -> HandlerError:
        return HandlerError(f"live output '{self._reference}': {what}")

    async def perform(self, dry: DryContext, wet: WetContext) -> None:
        from capdag.bifaci.live_feed import LiveFeedSelector

        req: Request = wet.get_required(WET_KEY_REQUEST)
        input_pkg = req.take_input()
        # The selector and the content come as two streams, in either order;
        # the content is held, unread, until the selector has come. The
        # selector is the stream labelled with a live reference: what a live
        # output takes is never one.
        content = None
        selector = None
        while content is None or selector is None:
            stream = input_pkg.recv()
            if stream is None:
                raise self._failed("its call ended before both its selector and its content came")
            if isinstance(stream, Exception):
                raise self._failed(str(stream))
            urn = MediaUrn.from_string(stream.media_urn())
            if urn.is_live_feed():
                if selector is not None:
                    raise self._failed(f"its call gives a second selector, under '{urn}'")
                record = stream.collect_value()
                if isinstance(record, str):
                    record = record.encode("utf-8")
                if not isinstance(record, bytes):
                    raise self._failed(f"its selector is {record!r}, not a selector record")
                try:
                    selector = LiveFeedSelector.parse(record)
                except Exception as e:
                    raise self._failed(str(e))
            elif content is not None:
                raise self._failed(f"its call gives a second content stream, '{urn}'")
            else:
                content = stream

        def items():
            while True:
                value = content.recv_data()
                if value is None:
                    return
                if isinstance(value, Exception):
                    raise self._failed(str(value))
                if isinstance(value, bytes):
                    yield value
                elif isinstance(value, str):
                    yield value.encode("utf-8")
                else:
                    yield cbor2.dumps(value)

        try:
            self._opener(selector, items())
        except HandlerError:
            raise
        except Exception as e:
            raise self._failed(str(e))

    def metadata(self) -> OpMetadata:
        return OpMetadata.builder("LiveOutputOp") \
            .description("Writes the items a run gives to a live output the cartridge opens") \
            .build()


class DiscardOp(Op):
    """Standard discard handler — terminal morphism. Drains all input, produces nothing."""

    async def perform(self, dry: DryContext, wet: WetContext) -> None:
        req: Request = wet.get_required(WET_KEY_REQUEST)
        input_pkg = req.take_input()
        while True:
            stream = input_pkg.recv()
            if stream is None:
                break
            if isinstance(stream, Exception):
                raise HandlerError(f"Discard input error: {stream}")
            while True:
                item = stream.recv()
                if item is None:
                    break
                if isinstance(item, Exception):
                    raise HandlerError(f"Discard chunk error: {item}")

    def metadata(self) -> OpMetadata:
        return OpMetadata.builder("DiscardOp") \
            .description("Terminal morphism — drains all input, produces nothing") \
            .build()


class AdapterSelectionOp(Op):
    """Default adapter-selection handler — drains input and claims nothing,
    ending with an empty END.

    The cap's output is optional, and an empty END (the output not fired) is
    the one way to say "no claim". Cartridges that inspect file content
    override this with a handler that answers {"media_urns": [...]}, naming at
    least one claim; a stream with no body or an empty media_urns is an error
    to the host.
    """

    async def perform(self, dry: DryContext, wet: WetContext) -> None:
        req: Request = wet.get_required(WET_KEY_REQUEST)
        input_pkg = req.take_input()
        while True:
            stream = input_pkg.recv()
            if stream is None:
                break
            if isinstance(stream, Exception):
                raise HandlerError(f"AdapterSelection input error: {stream}")
            while True:
                item = stream.recv()
                if item is None:
                    break
                if isinstance(item, Exception):
                    raise HandlerError(f"AdapterSelection chunk error: {item}")

    def metadata(self) -> OpMetadata:
        return OpMetadata.builder("AdapterSelectionOp") \
            .description("Default adapter selection — claims nothing, ending with an empty END") \
            .build()


def _is_identity_request(cap_urn: str) -> bool:
    """Whether a request is the host's identity check (CAP_IDENTITY), the
    one request a cartridge serves before it has a policy (12.3)."""
    from capdag.standard.caps import CAP_IDENTITY

    try:
        requested = CapUrn.from_string(cap_urn)
    except Exception:
        return False
    return CapUrn.from_string(CAP_IDENTITY).is_equivalent(requested)


def dispatch_op(
    op: Op,
    input_package: "InputPackage",
    outputs: ResponseOutputs,
    peer: "PeerInvoker",
    network: "NetworkAccess",
) -> None:
    """Dispatch an Op with a Request via WetContext. Bridges sync handler threads to async Op.perform.
    Ends every output on success (see `ResponseOutputs.finish`).

    `input_package` is the live, incrementally-delivered stream bundle
    produced by `demux_multi_stream()` — NOT a pre-buffered frame queue
    (protocol v4, L16).

    A failure the Op raised as a cartridge runtime error — a classified one,
    or a peer's ``RemoteError`` raised as it came — crosses unchanged, so its
    code, class, argument attribution and hint reach the ERR frame; any
    other failure is the handler's own, a ``HandlerError``. (matches Rust
    dispatch_op)
    """
    req = Request.with_outputs(input_package, outputs, peer, network)
    dry = DryContext()
    wet = WetContext()
    wet.insert_ref(WET_KEY_REQUEST, req)
    try:
        # What the handler logs, and the tasks it starts, is this request's
        # LOG frames (cartridge_log): asyncio.run's task carries the context.
        with cartridge_log.in_request(req.emitter()):
            asyncio.run(op.perform(dry, wet))
    except RuntimeError:
        raise
    except Exception as e:
        raise HandlerError(str(e))
    outputs.finish()


@dataclass
class _PeerStream:
    """One stream of a peer response."""
    #: The output the stream named. None: the main output's stream.
    output: Optional[str]
    #: Sequence reassembly, for a stream started with is_sequence=True.
    #: Sequence frame payloads are RFC 8742 fragments — decoded at item
    #: granularity.
    seq: Optional[SeqReassembly]
    #: The grants that credit this stream, by name. None in an uncredited
    #: context.
    grants: Optional[InputGrantEmitter]

    def ok(self, value, meta: Optional[dict]) -> Tuple[PeerResponseItem, Optional[InputGrantEmitter]]:
        if self.output is None:
            return (PeerResponseItem.data_ok(value, meta), self.grants)
        return (PeerResponseItem.output_ok(self.output, value, meta), self.grants)

    def err(self, error: Exception) -> Tuple[PeerResponseItem, Optional[InputGrantEmitter]]:
        if self.output is None:
            return (PeerResponseItem.data_err(error), self.grants)
        return (PeerResponseItem.output_err(self.output, error), self.grants)

    def ended_mid_item(self) -> Optional[Tuple[PeerResponseItem, Optional[InputGrantEmitter]]]:
        """The error a sequence stream that stopped inside an item ends with."""
        seq, self.seq = self.seq, None
        if seq is None or len(seq.buf) == 0:
            return None
        return self.err(PeerResponseError(
            f"sequence stream ended mid-item: {len(seq.buf)} trailing bytes "
            "do not form a complete CBOR item"
        ))


def demux_peer_response(
    raw_frames: queue.Queue,
    writer: Optional[SyncFrameWriter] = None,
    request_id: Optional[MessageId] = None,
    initial_credit: int = DEFAULT_INITIAL_CREDIT,
) -> PeerResponse:
    """Demux a raw frame queue into a PeerResponse that yields PeerResponseItems,
    LIVE — items are delivered as frames arrive, never buffered to completion
    (protocol v4, L16). Spawns a background thread that reads frames from the
    raw queue and converts them into PeerResponseItems. Returns immediately so
    LOG frames can be consumed before data arrives (critical for keeping the
    engine's activity timer alive during long peer calls).

    A response has one stream per output the callee's cap answers on. The
    stream that names no output is its MAIN output: its items are the
    response's data. A stream that names an output yields items tagged with
    it, so a caller that never heard of the callee's other outputs still reads
    the cap's answer and nothing else. The response ends at the request's END
    or ERR — not at a stream's end, which only ends that stream.

    Sequence reassembly is item-granular (SeqReassembly): a sequence-mode
    stream (`is_sequence=True` on STREAM_START) CBOR-encodes each item once
    and splits it across CHUNK frames as raw RFC 8742 fragments — decoding
    each frame independently corrupts any item bigger than one chunk. A
    sequence that ends mid-item is a hard decode error, never a silently
    dropped partial item.

    When `writer` and `request_id` are both supplied, data consumption emits
    batched RESPONSE-direction CREDIT grants (L10/L14), each NAMING THE STREAM
    it credits: a callee answers on one stream per output, and a grant that
    names none reaches a callee with several only by guessing. Continuation
    fragments of a sequence item are credited back immediately on arrival.
    Consumption is granted, but (unlike the handler-input demux) the response
    side is not window-checked for violations: the callee's send window was
    negotiated on ITS link, which this side cannot see.
    """
    item_queue: queue.Queue = queue.Queue(maxsize=256)
    credited = writer is not None and request_id is not None

    def _grants_for(stream_id: str) -> Optional[InputGrantEmitter]:
        if not credited:
            return None
        return InputGrantEmitter(
            writer=writer,
            rid=request_id,
            xid=None,
            stream_id=stream_id,
            direction=CreditDirection.RESPONSE,
            window=CreditWindow(initial_credit),
        )

    def _protocol(message: str) -> Tuple[PeerResponseItem, None]:
        return (PeerResponseItem.data_err(ProtocolError(message)), None)

    def _demux_worker():
        streams: Dict[str, _PeerStream] = {}
        # Whether the response reached its end: its END, its ERR, or a frame
        # that broke the protocol. A queue that ends without one was cut
        # short.
        ended = False
        # The response's frames are checked in order with the proved model
        # (12.4); a violation is the response's protocol error.
        flow = ReceivedFlow()
        for frame in iter(raw_frames.get, None):
            violation = flow.receive(frame)
            if violation is not None:
                item_queue.put(_protocol(violation))
                ended = True
                break
            if frame.frame_type == FrameType.STREAM_START:
                stream_id = frame.stream_id
                if stream_id is None:
                    item_queue.put(_protocol("STREAM_START missing stream_id"))
                    ended = True
                    break
                if stream_id in streams:
                    item_queue.put(_protocol(f"a second STREAM_START for stream '{stream_id}'"))
                    ended = True
                    break
                grants = _grants_for(stream_id)
                # Fragment crediting for sequence-mode streams (same scheme as
                # `demux_multi_stream`): the caller grants one frame per
                # consumed ITEM, so continuation fragments are credited back
                # on arrival here.
                seq = SeqReassembly(fragment_grants=grants) if frame.is_sequence else None
                streams[stream_id] = _PeerStream(output=frame.output_urn(), seq=seq, grants=grants)
            elif frame.frame_type == FrameType.CHUNK:
                # A chunk belongs to the stream that was started under its
                # id; one for a stream that never started is not data of any
                # output.
                stream = streams.get(frame.stream_id) if frame.stream_id is not None else None
                if stream is None:
                    item_queue.put(_protocol(
                        f"CHUNK for a stream that was not started ('{frame.stream_id or ''}')"
                    ))
                    ended = True
                    break
                if not frame.payload:
                    continue
                payload = frame.payload
                # Verify checksum
                expected_checksum = frame.checksum
                if expected_checksum is None:
                    item_queue.put(stream.err(
                        PeerResponseError("CHUNK frame missing required checksum field")
                    ))
                    continue
                actual = compute_checksum(payload)
                if actual != expected_checksum:
                    item_queue.put(stream.err(
                        PeerResponseError(f"Checksum mismatch: expected={expected_checksum}, actual={actual}")
                    ))
                    continue
                chunk_meta = frame.meta
                seq = stream.seq
                if seq is not None:
                    if len(seq.buf) == 0:
                        seq.item_meta = chunk_meta
                    elif seq.fragment_grants is not None:
                        seq.fragment_grants.continued()
                    seq.buf.extend(payload)
                    while True:
                        status, a, b = try_decode_sequence_item(bytes(seq.buf))
                        if status == "ok":
                            value, consumed = a, b
                            del seq.buf[:consumed]
                            meta = seq.item_meta
                            seq.item_meta = None
                            item_queue.put(stream.ok(value, meta))
                            if len(seq.buf) == 0:
                                break
                        elif status == "prefix":
                            break
                        else:
                            item_queue.put(stream.err(PeerResponseError(f"CBOR decode error: {a}")))
                            seq.buf.clear()
                            break
                else:
                    try:
                        value = cbor2.loads(payload)
                    except Exception as e:
                        item_queue.put(stream.err(PeerResponseError(f"CBOR decode error: {e}")))
                    else:
                        item_queue.put(stream.ok(value, chunk_meta))
            elif frame.frame_type == FrameType.LOG:
                item_queue.put((PeerResponseItem.log_frame(frame), None))
            elif frame.frame_type == FrameType.STREAM_END:
                # The end of one stream. The response goes on until END.
                stream = streams.get(frame.stream_id) if frame.stream_id is not None else None
                if stream is not None:
                    unfinished = stream.ended_mid_item()
                    if unfinished is not None:
                        item_queue.put(unfinished)
            elif frame.frame_type == FrameType.END:
                # Every stream has ended by now: END with one open is refused
                # by the order check above.
                ended = True
                break
            elif frame.frame_type == FrameType.ERR:
                ended = True
                # Keep the peer's declared code/class/message structural —
                # never folded into prose (docs/failure-taxonomy.md).
                code = frame.error_code()
                attribution_class = frame.attribution_class()
                message = frame.error_message()
                if code is None or message is None:
                    item_queue.put(_protocol("ERR frame missing required text code or message"))
                    break
                item_queue.put((
                    PeerResponseItem.data_err(
                        RemoteError(
                            code, attribution_class, message,
                            frame.attribution_arg_urn(), frame.error_hint(),
                        )
                    ),
                    None,
                ))
                break
        if not ended:
            # The response's frames stopped before its END: the peer call was
            # cancelled, or the connection ended. A cut-short response never
            # reads as complete.
            item_queue.put((PeerResponseItem.data_err(StreamAbandoned()), None))
        # Signal end of stream
        item_queue.put(None)

    thread = threading.Thread(target=_demux_worker, daemon=True)
    thread.start()

    return PeerResponse(item_queue)


def find_stream(
    streams: List[Tuple[str, bytes, Optional[dict]]], media_urn: str
) -> Optional[bytes]:
    """Find a stream's bytes by exact URN equivalence.

    Uses MediaUrn.is_equivalent() — matches only if both URNs have the
    exact same tag set (order-independent). Both the caller and the cartridge
    know the arg media URNs from the cap definition, so this is always an
    exact match — never a subsumption/pattern match.

    Args:
        streams: List of (media_urn, bytes, stream_meta) triples from
            `InputPackage.collect_streams()` / `collect_streams()`
        media_urn: Full media URN from cap arg definition (e.g., "media:enc=utf8;model-spec")

    Returns:
        Stream bytes if found, None otherwise
    """
    try:
        target = MediaUrn.from_string(media_urn)
    except Exception:
        return None

    for urn_str, data, _meta in streams:
        try:
            urn = MediaUrn.from_string(urn_str)
            if target.is_equivalent(urn):
                return data
        except Exception:
            continue

    return None


def find_stream_meta(
    streams: List[Tuple[str, bytes, Optional[dict]]], media_urn: str
) -> Optional[dict]:
    """Find the stream-level metadata (from STREAM_START) for a stream by media URN."""
    try:
        target = MediaUrn.from_string(media_urn)
    except Exception:
        return None

    for urn_str, _data, meta in streams:
        try:
            urn = MediaUrn.from_string(urn_str)
            if target.is_equivalent(urn):
                return meta
        except Exception:
            continue

    return None


def find_stream_str(
    streams: List[Tuple[str, bytes, Optional[dict]]], media_urn: str
) -> Optional[str]:
    """Like find_stream but returns a UTF-8 string."""
    data = find_stream(streams, media_urn)
    if data is None:
        return None
    try:
        return data.decode('utf-8')
    except UnicodeDecodeError:
        return None


def require_stream(
    streams: List[Tuple[str, bytes, Optional[dict]]], media_urn: str
) -> bytes:
    """Like find_stream but fails hard if not found.

    Raises:
        RuntimeError: If stream not found
    """
    data = find_stream(streams, media_urn)
    if data is None:
        raise RuntimeError(f"Missing required arg: {media_urn}")
    return data


def require_stream_str(
    streams: List[Tuple[str, bytes, Optional[dict]]], media_urn: str
) -> str:
    """Like require_stream but returns a UTF-8 string.

    Raises:
        RuntimeError: If stream not found or not valid UTF-8
    """
    data = require_stream(streams, media_urn)
    try:
        return data.decode('utf-8')
    except UnicodeDecodeError as e:
        raise RuntimeError(f"Arg '{media_urn}' is not valid UTF-8: {e}")


def extract_effective_payload(
    payload: bytes,
    content_type: Optional[str],
    cap: Cap,
    is_cli_mode: bool,
) -> bytes:
    """Extract the effective payload from a REQ frame.

    Mirrors capdag/src/bifaci/cartridge_runtime.rs::extract_effective_payload.

    When `content_type` is "application/cbor", decode the CBOR arguments,
    perform file-path auto-conversion (reading file bytes and relabeling
    the arg's media_urn to the stdin source's target URN), validate that
    at least one argument matches the cap's declared in= spec (unless the
    cap takes media:void), and return the re-serialized CBOR array.
    """
    # Not CBOR arguments - return raw payload
    if content_type != "application/cbor":
        return payload

    # Parse cap URN to get expected input media URN
    try:
        cap_urn = CapUrn.from_string(cap.urn_string())
    except Exception as e:
        raise CapUrnError(f"Invalid cap URN: {e}")
    expected_input = cap_urn.in_spec()
    try:
        expected_media_urn = MediaUrn.from_string(expected_input)
    except Exception:
        expected_media_urn = None

    # Build arg-definition lookup: parsed MediaUrn -> (stdin_target, is_sequence).
    arg_defs: List[Tuple[MediaUrn, Optional[str], bool]] = []
    for a in cap.get_args():
        try:
            parsed = MediaUrn.from_string(a.media_urn)
        except Exception:
            continue
        stdin_target = None
        from capdag.cap.definition import StdinSource as _StdinSource
        for s in a.sources:
            if isinstance(s, _StdinSource):
                stdin_target = s.stdin
                break
        arg_defs.append((parsed, stdin_target, a.is_sequence))

    # Parse the CBOR payload as an array of argument maps
    try:
        arguments = cbor2.loads(payload)
    except Exception as e:
        raise DeserializeError(f"Failed to parse CBOR arguments: {e}")
    if not isinstance(arguments, list):
        raise DeserializeError("CBOR arguments must be an array")

    # File-path auto-conversion.
    file_path_base = MediaUrn.from_string("media:file-path")

    for arg in arguments:
        if not isinstance(arg, dict):
            continue
        urn_str = arg.get("media_urn")
        value = arg.get("value")
        if not isinstance(urn_str, str) or value is None:
            continue
        try:
            arg_urn = MediaUrn.from_string(urn_str)
        except Exception as e:
            raise RuntimeError(f"Invalid argument media URN '{urn_str}': {e}")

        if not arg_urn.satisfies(file_path_base):
            continue

        # Look up the cap's arg definition by URN equivalence (NOT string compare).
        matched = None
        for parsed, stdin_target, is_seq in arg_defs:
            if parsed.is_equivalent(arg_urn):
                matched = (stdin_target, is_seq)
                break
        if matched is None:
            continue
        stdin_target, is_sequence = matched
        if stdin_target is None:
            continue

        paths = expand_file_path_value(value, urn_str, is_cli_mode)

        if not is_sequence:
            if len(paths) != 1:
                raise RuntimeError(
                    f"File-path arg '{urn_str}' declared is_sequence=False resolved to "
                    f"{len(paths)} files; expected exactly 1. CLI-mode dispatch should "
                    f"have iterated the handler across the expanded files before "
                    f"calling the runtime."
                )
            try:
                file_bytes = paths[0].read_bytes()
            except IOError as e:
                raise RuntimeError(f"Failed to read file '{paths[0]}': {e}")
            replace_arg_value(arg, file_bytes, stdin_target)
        else:
            items: List[bytes] = []
            for p in paths:
                try:
                    items.append(p.read_bytes())
                except IOError as e:
                    raise RuntimeError(f"Failed to read file '{p}': {e}")
            replace_arg_value(arg, items, stdin_target)

    # Validate: at least ONE argument must match the cap's declared in=spec,
    # unless the cap takes no input (in=media:void).
    void_urn = MediaUrn.from_string("media:void")
    is_void_input = (
        expected_media_urn is not None and expected_media_urn.is_equivalent(void_urn)
    )

    if not is_void_input:
        valid_targets: List[MediaUrn] = []
        if expected_media_urn is not None:
            valid_targets.append(expected_media_urn)
        for _parsed, stdin_target, _is_seq in arg_defs:
            if stdin_target is not None:
                try:
                    valid_targets.append(MediaUrn.from_string(stdin_target))
                except Exception:
                    continue

        found_matching_arg = False
        for arg in arguments:
            if not isinstance(arg, dict):
                continue
            urn_str = arg.get("media_urn")
            if not isinstance(urn_str, str):
                continue
            try:
                arg_urn = MediaUrn.from_string(urn_str)
            except Exception:
                continue
            for target in valid_targets:
                # Use is_comparable for discovery: are they on the same chain?
                if arg_urn.is_comparable(target):
                    found_matching_arg = True
                    break
            if found_matching_arg:
                break

        if not found_matching_arg:
            raise DeserializeError(
                f"No argument found matching expected input media type "
                f"'{expected_input}' in CBOR arguments"
            )

    # After file-path conversion and validation, return the full CBOR array.
    try:
        return cbor2.dumps(arguments)
    except Exception as e:
        raise SerializeError(f"Failed to serialize modified CBOR: {e}")


def replace_arg_value(arg_map: dict, new_value, new_urn: str) -> None:
    """Replace an argument map's "value" and "media_urn" entries in place.

    Mirrors capdag/src/bifaci/cartridge_runtime.rs::replace_arg_value.
    """
    arg_map["value"] = new_value
    arg_map["media_urn"] = new_urn


def expand_file_path_value(value, urn_str: str, is_cli_mode: bool) -> List["Path"]:
    """Expand a file-path arg value into a concrete list of filesystem paths.

    Mirrors capdag/src/bifaci/cartridge_runtime.rs::expand_file_path_value.

    The incoming value may be:
      - bytes/str containing a single path or a single glob pattern
      - list of bytes/str items, each a path or a glob (CBOR mode only)

    Globs (detected via `*`, `?`, or `[`) are expanded and the results filtered
    to regular files. Literal paths must exist and point at a regular file.
    Returns at least one path on success; empty matches fail hard so the caller
    never has to guard against a silently-empty list.
    """
    raw_paths: List[str] = []
    if isinstance(value, bytes):
        raw_paths = [value.decode('utf-8', errors='replace')]
    elif isinstance(value, str):
        raw_paths = [value]
    elif isinstance(value, list):
        if is_cli_mode:
            raise RuntimeError(
                f"File-path arg '{urn_str}' received a CBOR Array value in CLI mode; "
                f"CLI dispatch must expand globs before calling into the runtime"
            )
        for item in value:
            if isinstance(item, str):
                raw_paths.append(item)
            elif isinstance(item, bytes):
                raw_paths.append(item.decode('utf-8', errors='replace'))
            else:
                raise RuntimeError(
                    f"File-path arg '{urn_str}' array contained an unsupported "
                    f"CBOR item: {type(item).__name__}"
                )
    else:
        raise RuntimeError(
            f"File-path arg '{urn_str}' value must be Bytes, Text, or (CBOR mode) "
            f"Array — got {type(value).__name__}"
        )

    resolved: List[Path] = []
    for raw in raw_paths:
        is_glob = ('*' in raw) or ('?' in raw) or ('[' in raw)
        if is_glob:
            # Validate bracket balance; Python's glob accepts unbalanced
            # brackets silently, which we want to surface as a hard error.
            bracket_count = 0
            for char in raw:
                if char == '[':
                    bracket_count += 1
                elif char == ']':
                    bracket_count -= 1
                    if bracket_count < 0:
                        raise RuntimeError(f"Invalid glob pattern '{raw}': unmatched ']'")
            if bracket_count != 0:
                raise RuntimeError(f"Invalid glob pattern '{raw}': unclosed '['")
            try:
                matches = glob.glob(raw)
            except Exception as e:
                raise RuntimeError(f"Invalid glob pattern '{raw}': {e}")
            before = len(resolved)
            for p in matches:
                pth = Path(p)
                try:
                    if pth.is_file():
                        resolved.append(pth)
                except OSError:
                    continue
            if len(resolved) == before:
                raise RuntimeError(f"No files matched glob pattern '{raw}'")
        else:
            pth = Path(raw)
            if not pth.exists():
                raise RuntimeError(f"File not found: '{raw}'")
            if not pth.is_file():
                raise RuntimeError(f"Path is not a regular file: '{raw}'")
            resolved.append(pth)

    return resolved


def build_cli_foreach_iterations(raw_payload: bytes, cap: Cap) -> List[bytes]:
    """Compute per-iteration CBOR argument payloads for a CLI invocation.

    Mirrors capdag/src/bifaci/cartridge_runtime.rs::build_cli_foreach_iterations.

    The input is the raw payload produced by build_payload_from_cli — a CBOR
    array of {media_urn, value} maps where file-path values are still raw
    path or glob strings.

    Rules:
    - An arg whose media URN specializes `media:file-path` is iterable iff
      its arg-definition declares `is_sequence = False` AND its raw value
      expands to more than one concrete file.
    - Zero iterable args -> return the payload unchanged (single iteration).
    - One iterable arg -> return one payload per expanded file, each with
      the iterable arg's value replaced by that single path as a string
      value. extract_effective_payload then reads the single file and emits
      bytes.
    - Two or more iterable args -> hard error: the ForEach axis is ambiguous.
    """
    file_path_base = MediaUrn.from_string("media:file-path")

    try:
        arguments = cbor2.loads(raw_payload)
    except Exception as e:
        raise DeserializeError(f"Failed to parse CBOR arguments: {e}")
    if not isinstance(arguments, list):
        raise DeserializeError("CBOR arguments must be an array")

    arg_defs: List[Tuple[MediaUrn, bool]] = []
    for a in cap.get_args():
        try:
            parsed = MediaUrn.from_string(a.media_urn)
        except Exception:
            continue
        arg_defs.append((parsed, a.is_sequence))

    iterable: Optional[Tuple[int, List[Path]]] = None
    for idx, arg in enumerate(arguments):
        if not isinstance(arg, dict):
            continue
        urn_str = arg.get("media_urn")
        value = arg.get("value")
        if not isinstance(urn_str, str) or value is None:
            continue
        try:
            arg_urn = MediaUrn.from_string(urn_str)
        except Exception as e:
            raise RuntimeError(f"Invalid argument media URN '{urn_str}': {e}")
        if not arg_urn.satisfies(file_path_base):
            continue
        is_seq = False
        for parsed, seq in arg_defs:
            if parsed.is_equivalent(arg_urn):
                is_seq = seq
                break
        if is_seq:
            continue
        paths = expand_file_path_value(value, urn_str, True)
        if len(paths) <= 1:
            continue
        if iterable is not None:
            raise RuntimeError(
                "Multiple file-path arguments with is_sequence=False each "
                "resolved to more than one file; the ForEach axis is "
                "ambiguous. Declare at most one such arg as scalar, or mark "
                "additional args as is_sequence=True."
            )
        iterable = (idx, paths)

    if iterable is None:
        return [raw_payload]

    idx, paths = iterable
    out: List[bytes] = []
    for path in paths:
        # Deep-clone the arguments list and replace value at idx.
        args_for_iter = []
        for i, a in enumerate(arguments):
            if i == idx and isinstance(a, dict):
                new_map = dict(a)
                new_map["value"] = str(path)
                args_for_iter.append(new_map)
            else:
                args_for_iter.append(a)
        try:
            out.append(cbor2.dumps(args_for_iter))
        except Exception as e:
            raise SerializeError(f"Failed to re-encode iter payload: {e}")
    return out


class HeartbeatResponder:
    """What a heartbeat reply is made from. All of it is shared state behind
    locks, so a reply can be built on any thread. (matches Rust
    HeartbeatResponder)"""

    def __init__(
        self,
        pools: RuntimePools,
        pools_lock: threading.Lock,
        drop_counters: DropCounters,
        straggler_counters: StragglerCounters,
        overruns_total: Callable[[], int],
    ):
        self._pools = pools
        self._pools_lock = pools_lock
        self._drop_counters = drop_counters
        self._straggler_counters = straggler_counters
        self._overruns_total = overruns_total

    def answer(self, frame: Frame) -> Frame:
        """The reply to one heartbeat probe — or the ERR that refuses it."""
        from capdag.bifaci.pools import META_POOLS, decode_desired, encode_pool_states

        # The heartbeat is the capacity CONFIG channel: a probe may carry the
        # operator's desired ``configured`` values. The whole batch is
        # validated first — an unknown pool refuses it all with an ERR naming
        # it, and the probe gets that ERR instead of a reply, so the host's
        # awaited apply fails precisely rather than silently.
        desired_bytes = frame.desired_capacity_bytes()
        if desired_bytes is not None:
            try:
                desired = decode_desired(desired_bytes)
                with self._pools_lock:
                    self._pools.apply_desired(desired)
            except ValueError as apply_err:
                return Frame.err(
                    frame.id,
                    "UNKNOWN_POOL",
                    AttributionClass.INTERNAL,
                    f"desired capacities refused: {apply_err}",
                )
        with self._pools_lock:
            snapshot = self._pools.snapshot()
        response = Frame.heartbeat(frame.id)
        # Protocol observability (L8): the dropped-frame total rides every
        # heartbeat so the host can surface it without a stats round-trip.
        # The benign straggler total rides alongside, under its own name —
        # stragglers are not drops. The pool map is MANDATORY: the host
        # hard-errors on a reply without it.
        response.meta = {
            "drops_total": self._drop_counters.total(),
            "stragglers_total": self._straggler_counters.total(),
            "overruns_total": self._overruns_total(),
            META_POOLS: encode_pool_states(snapshot),
        }
        return response


class FrameReaderFailure(Exception):
    """The input ended other than at its end: a read failed, or the writer a
    heartbeat reply went to was gone."""


class FrameFeed:
    """What the frame reader hands the main loop: every frame the host sent,
    in order, then ``None`` at the end of input — or the exception that ended
    it."""

    def __init__(self, thread: threading.Thread, items: "queue.Queue[Any]", stopped: threading.Event):
        self.thread = thread
        self._items = items
        self._stopped = stopped

    def next(self) -> Optional[Frame]:
        """The next frame; None at the end of input. Raises
        ``FrameReaderFailure`` when the input ended any other way."""
        item = self._items.get()
        if isinstance(item, FrameReaderFailure):
            raise item
        return item

    def stop(self) -> None:
        """The main loop is gone: the reader stops at its next frame,
        answering nothing more."""
        self._stopped.set()

    def host_gone(self) -> None:
        """The host's process has ended: the main loop takes it as the end
        of input, as it takes stdin's."""
        self._items.put(None)


def spawn_frame_reader(
    reader: FrameReader,
    responder: HeartbeatResponder,
    writer: SyncFrameWriter,
) -> FrameFeed:
    """Read the host's frames on a thread of their own, and answer its
    heartbeats from there.

    A HEARTBEAT ASKS WHETHER THE CARTRIDGE IS THERE, and the host gives it
    ten seconds to say so. The main loop read the frames and answered the
    probes itself, so the answer waited on everything the loop did before it
    — including handing a peer call's answer to a handler through a bounded
    queue, which waits whenever that handler is busy elsewhere. A cartridge
    whose handler kept it waiting was declared dead in the middle of work it
    was doing correctly.

    The reader answers a heartbeat itself, straight to the writer, and passes
    every frame — heartbeats included — to the main loop in the order it
    arrived, through a queue that never makes the reader wait. Nothing between
    the probe arriving and the reply leaving waits on the main loop or on a
    handler.

    What this does NOT claim: that the handlers are making progress. That is
    what a request's own activity and stall tracking say. A heartbeat says the
    process is alive and reading its input. (matches Rust spawn_frame_reader)
    """
    items: "queue.Queue[Any]" = queue.Queue()
    stopped = threading.Event()

    def _read() -> None:
        while True:
            try:
                frame = reader.read()
            except Exception as e:
                items.put(FrameReaderFailure(f"Read error: {e}"))
                return
            if frame is None:
                items.put(None)  # EOF — stdin closed
                return
            if stopped.is_set():
                return  # The main loop is gone — shutting down
            if frame.frame_type == FrameType.HEARTBEAT:
                try:
                    writer.write(responder.answer(frame))
                except Exception as e:
                    # The writer is gone — shutting down
                    items.put(FrameReaderFailure(f"Failed to write heartbeat response: {e}"))
                    return
            items.put(frame)

    thread = threading.Thread(target=_read, name="capdag-frame-reader", daemon=True)
    thread.start()
    return FrameFeed(thread, items, stopped)


_RUNTIME_DEFINITIONS: Optional[List[Cap]] = None


def _runtime_definitions() -> List[Cap]:
    """The definitions of the caps the runtime serves itself — identity,
    discard and adapter selection — which it holds whether or not a manifest
    declares them."""
    global _RUNTIME_DEFINITIONS
    if _RUNTIME_DEFINITIONS is None:
        from capdag.standard.caps import identity_cap, discard_cap, adapter_selection_cap
        _RUNTIME_DEFINITIONS = [identity_cap(), discard_cap(), adapter_selection_cap()]
    return _RUNTIME_DEFINITIONS


def _definition_for(manifest: CapManifest, cap: CapUrn) -> Optional[Cap]:
    """The definition `cap` is served with: the runtime's own for one of its
    built-in caps, else the manifest's. None for a cap with neither, which no
    handler serves."""
    for definition in _runtime_definitions():
        if definition.urn.is_equivalent(cap):
            return definition
    for definition in manifest.all_caps():
        if definition.urn.is_equivalent(cap):
            return definition
    return None


def _implementation_name(manifest: CapManifest) -> str:
    """What a failure names the cartridge by: its manifest's name."""
    return manifest.name


def _invalid_manifest(reason) -> ValueError:
    """The refusal of a manifest a runtime cannot be built with, naming the
    fault (matches Rust's refuse_invalid_manifest)."""
    return ValueError(f"the cartridge's manifest is invalid: {reason}")


def _parsed_manifest(manifest_data: bytes) -> CapManifest:
    """Parse a cartridge's manifest, refusing one that does not parse or lacks
    a required field, naming the fault."""
    try:
        return CapManifest.from_dict(json.loads(manifest_data))
    except KeyError as error:
        raise _invalid_manifest(f"missing field {error}") from error
    except (ValueError, TypeError, AttributeError) as error:
        raise _invalid_manifest(error) from error


def _checked_manifest(manifest: CapManifest) -> Tuple[bytes, CapManifest]:
    """Validate a parsed manifest and serialize it for HELLO, refusing one
    that is invalid (CAP_IDENTITY missing among them) or cannot be
    serialized."""
    try:
        manifest.validate()
    except ValueError as error:
        raise _invalid_manifest(error) from error
    _refuse_another_built_in_contract(manifest)
    try:
        data = json.dumps(manifest.to_dict()).encode('utf-8')
    except (TypeError, ValueError) as error:
        raise _invalid_manifest(f"it cannot be serialized: {error}") from error
    return data, manifest


def _output_contract(output: CapOutput) -> str:
    """An output's contract, as a person reads it."""
    return "'{}' ({}), {} {}{}".format(
        output.name,
        output.media_urn,
        "optional" if output.optional else "required",
        "as a sequence" if output.is_sequence else "as one value",
        ", carrying the input" if output.carries == OUTPUT_CARRIES_INPUT else "",
    )


def _another_output_contract(own: Cap, declared: Cap) -> Optional[str]:
    """Why `declared`, a manifest's definition of one of the runtime's
    built-in caps, does not have the output contract of `own`, the
    runtime's: None when it does."""
    def same_urn(a: str, b: str) -> bool:
        try:
            return MediaUrn.from_string(a).is_equivalent(MediaUrn.from_string(b))
        except Exception:
            return False

    for output in own.get_outputs():
        found = next((d for d in declared.get_outputs() if same_urn(d.media_urn, output.media_urn)), None)
        if found is None:
            return f"without the output {_output_contract(output)}"
        if (found.optional != output.optional or found.is_sequence != output.is_sequence
                or found.carries != output.carries):
            return (f"with the output {_output_contract(found)}, "
                    f"where the runtime serves it as {_output_contract(output)}")
    for extra in declared.get_outputs():
        if not any(same_urn(o.media_urn, extra.media_urn) for o in own.get_outputs()):
            return f"with the output {_output_contract(extra)}, which the runtime's definition does not have"
    return None


def _refuse_another_built_in_contract(manifest: CapManifest) -> None:
    """Refuse a manifest that declares one of the runtime's built-in caps with
    another output contract than the runtime serves it with, naming the cap
    and the output."""
    for own in _runtime_definitions():
        for declared in manifest.all_caps():
            if not declared.urn.is_equivalent(own.urn):
                continue
            why = _another_output_contract(own, declared)
            if why is not None:
                raise ValueError(
                    f"the manifest of '{manifest.name}' declares the runtime's cap '{own.urn_string()}' "
                    f"{why}; the runtime serves it with its own definition"
                )


class CartridgeRuntime:
    """The cartridge runtime that handles all I/O for cartridge binaries.

    Cartridges create a runtime with their manifest, register handlers for their caps,
    then call `run()` to process requests.

    The manifest is REQUIRED - cartridges MUST provide their manifest which is sent
    in the HELLO response during handshake. This is the ONLY way for cartridges to
    communicate their capabilities to the host.

    **Invocation Modes**:
    - No CLI args: Cartridge CBOR mode (stdin/stdout binary frames)
    - Any CLI args: CLI mode (parse args from cap definitions)

    **Multiplexed execution** (CBOR mode): Multiple requests can be processed concurrently.
    Each request handler runs in its own thread, allowing the runtime to:
    - Respond to heartbeats while handlers are running
    - Accept new requests while previous ones are still processing
    - Handle multiple concurrent cap invocations
    """

    def __init__(self, manifest_data: bytes):
        """Create a new cartridge runtime with the required manifest.

        The manifest is JSON-encoded cartridge metadata including:
        - name: Cartridge name
        - version: Cartridge version
        - caps: Array of capability definitions with args and sources

        This manifest is sent in the HELLO response to the host (CBOR mode)
        and used for CLI argument parsing (CLI mode).
        **Cartridges MUST provide a manifest - there is no fallback.**

        Raises ValueError("the cartridge's manifest is invalid: <reason>"),
        before anything is sent, when the manifest does not parse, lacks a
        required field, or is invalid (CAP_IDENTITY missing among them).
        """
        self.manifest_data, self.manifest = _checked_manifest(_parsed_manifest(manifest_data))
        # In registration order: of handlers that rank alike for a request,
        # the first registered serves.
        self.handlers: List[Tuple[CapUrn, OpFactory]] = []
        self.limits = Limits.default()

        # Concurrency pools (see ``bifaci.pools``): materialized at
        # run_cbor_mode from the registered handlers + the manifest's
        # declarations. One lock guards admission atomically.
        self._pools_lock = threading.Lock()
        self._pools: Optional[RuntimePools] = None
        # Starts whoever in line can now go. Set by the running runtime; None
        # before run. Called WITHOUT the pools lock held.
        self._pools_changed: Optional[Callable[[], None]] = None

        # Process-wide dropped-frame accounting (L8). Shared with the writer's
        # terminal gate, every write-failure drop, and the stats surface.
        self._drop_counters = DropCounters()
        # Benign post-terminal stragglers suppressed by the writer's
        # terminal gate (L4) — never drops, nothing went wrong.
        self._straggler_counters = StragglerCounters()
        # Runtime-wide live-feed overrun aggregate (12.5 §Overrun); rides
        # heartbeat meta as ``overruns_total``.
        from capdag.bifaci.live_feed import LiveFamilies, _Counter
        self._live_feed_overruns = _Counter()
        # The live families this cartridge resolves itself
        # (register_live_family). A device reference is never one: the host
        # opens it.
        self._live_families = LiveFamilies()
        # The host's latest policy (12.2 §Policy): empty until the first
        # POLICY frame, replaced by every later one, read live by every
        # handler through Request.network().
        self._policy = LivePolicy()
        # Open live-feed handles by request id, so a STOP (non-force CANCEL
        # on a feed-bearing request) can close the taps and let the run
        # drain (15.2 §Runs Stop). Guarded by _lf_handles_lock.
        self._live_feed_handles_by_rid = {}
        self._lf_handles_lock = threading.Lock()

        # Auto-register standard handlers
        self._register_standard_caps()

    @classmethod
    def with_manifest(cls, manifest: CapManifest):
        """Create a new cartridge runtime with a pre-built CapManifest.

        Raises ValueError("the cartridge's manifest is invalid: <reason>")
        when the manifest is invalid (CAP_IDENTITY missing among them) or
        cannot be serialized.
        """
        manifest_data, manifest = _checked_manifest(manifest)
        instance = cls(manifest_data)
        instance.manifest = manifest
        return instance

    @classmethod
    def with_manifest_json(cls, manifest_json: str):
        """Create a new cartridge runtime with manifest JSON string, refused
        as the constructor refuses an invalid manifest."""
        return cls(manifest_json.encode('utf-8'))

    def _register_standard_caps(self) -> None:
        """Register the runtime's handlers for its built-in caps: identity,
        discard and adapter selection, each served with the library's own
        definition (``_runtime_definitions``) whether or not the manifest
        declares it.

        Cartridge authors can override any by calling register_op() after construction.
        """
        from capdag.standard.caps import CAP_IDENTITY, CAP_DISCARD, CAP_ADAPTER_SELECTION

        # Auto-register if not already present (mirrors Rust: find_handler check)
        if self.find_handler(CAP_IDENTITY) is None:
            self.register_op_type(CAP_IDENTITY, IdentityOp)

        if self.find_handler(CAP_DISCARD) is None:
            self.register_op_type(CAP_DISCARD, DiscardOp)

        if self.find_handler(CAP_ADAPTER_SELECTION) is None:
            self.register_op_type(CAP_ADAPTER_SELECTION, AdapterSelectionOp)

    def pool_handle(self, pool: str) -> PoolHandle:
        """A self-report handle for one pool (a registered cap URN, a
        declared pool name, or ``all`` — see ``bifaci.pools``). ``set(n)``
        on it writes the pool's ``available`` only — for example, dropping
        a "gpu" pool to 1 during a model load, then clearing it (0) once
        resources allow. (matches Rust CartridgeRuntime::pool_handle)"""
        return PoolHandle(self, pool)

    def protocol_stragglers(self) -> "StragglerSnapshot":
        """Benign post-terminal straggler snapshot (L4): late frames the
        writer's terminal gate suppressed, per frame type. Separate from
        drops — nothing went wrong."""
        return self._straggler_counters.snapshot()

    def protocol_overruns_total(self) -> int:
        """Runtime-wide live-feed overrun total (12.5 §Overrun) — its own
        category, never counted as drops. Rides heartbeat meta."""
        return self._live_feed_overruns.get()

    def protocol_drops(self) -> DropSnapshot:
        """Protocol observability snapshot (L8): this runtime's dropped-frame
        counters (post-terminal gate, write failures)."""
        return self._drop_counters.snapshot()

    def register_op(self, cap_urn: str, factory: OpFactory) -> None:
        """Register an Op factory for a cap URN.
        The factory creates a fresh Op[None] instance per invocation.

        Raises CapUrnError if ``cap_urn`` does not parse. Registering a cap
        equivalent to one already registered replaces its handler.
        """
        self._register_factory(cap_urn, factory)

    def _register_factory(self, cap_urn: str, factory: OpFactory) -> None:
        """Add ``factory`` under ``cap_urn``, or replace the factory of a
        registered cap equivalent to it, keeping that cap's place in
        registration order."""
        try:
            cap = CapUrn.from_string(cap_urn)
        except CapUrnParseError as e:
            raise CapUrnError(f"cannot register a handler for '{cap_urn}': {e}") from e
        for i, (registered, _) in enumerate(self.handlers):
            if registered.is_equivalent(cap):
                self.handlers[i] = (registered, factory)
                return
        self.handlers.append((cap, factory))

    def register_live_family(self, pattern: str, content_urn: str, opener) -> None:
        """Register a live family this cartridge resolves itself (13.2
        §Reference Media): a reference ``pattern`` accepts — a live
        reference, carrying the ``live`` marker — is opened by ``opener``,
        and its feed delivers ``content_urn``. The feed is bridged exactly as
        a host bridges a device's: the selector's ring, overrun policy and stop conditions
        apply, its handle is registered under the request, and a stop to that
        request closes it. ``opener(selector, sink)`` produces into the sink
        until a push returns False (the feed was closed or a stop condition
        fired), or ends the feed with ``sink.finish()``.

        Refused, naming it, when ``pattern`` is not a live reference, when
        ``content_urn`` is one, or when ``pattern`` covers a reference a
        built-in device family or an already registered family covers.
        (matches Rust CartridgeRuntime::register_live_family)"""
        self._live_families.register(pattern, content_urn, opener)

    def register_live_output(
        self, pattern: str, content_urn: str, opener_cap_urn: str, opener
    ) -> None:
        """Register a live output this cartridge opens (13.2 §Live outputs):
        every reference ``pattern`` accepts is a feed that takes
        ``content_urn``, written by ``opener``, and ``opener_cap_urn`` — the
        output's ``opened_by`` cap — is served by handing the opener the
        selector record its call is given as its reference argument and the
        items of its main input as they come. ``opener(selector, items)``
        writes each item and returns when they end; what it raises fails the
        call, naming the output.

        Refused, naming why, for every reason a live family is
        (``register_live_family``), and when a live family or another output
        covers a reference the pattern covers.
        (matches Rust CartridgeRuntime::register_live_output)"""
        self._live_families.register_output(pattern, content_urn, opener)
        self.register_op(opener_cap_urn, lambda: LiveOutputOp(pattern, opener))

    def register_op_type(self, cap_urn: str, op_class: type) -> None:
        """Register an Op class for a cap URN. Instance created via op_class() per invocation.

        Raises CapUrnError if ``cap_urn`` does not parse. Registering a cap
        equivalent to one already registered replaces its handler.
        """
        self._register_factory(cap_urn, op_class)

    def find_handler(self, cap_urn: str) -> Optional[OpFactory]:
        """Find an Op factory for a cap URN: None when no registered cap
        serves it. Raises CapUrnParseError when ``cap_urn`` does not parse.
        See ``find_handler_with_pattern``. (matches Rust find_handler)
        """
        found = self.find_handler_with_pattern(cap_urn)
        return found[0] if found is not None else None

    def find_handler_with_pattern(self, cap_urn: str) -> Optional[Tuple[OpFactory, str]]:
        """Find the best handler for a cap URN and return it together with
        the CANONICAL registered pattern that won — the request's singleton
        pool and pool-chain key.

        The proved ranking chooses (``CapUrn.select``) among the registered
        caps that serve the request; of handlers that rank alike, the first
        registered serves. Only a cap with a definition is served — the
        runtime's own for its built-in caps, the manifest's for every other
        (``_definition_for``): a handler registered for a cap with neither is
        never chosen, and a request only it would serve has no handler.
        Raises CapUrnParseError when ``cap_urn`` does not parse. (matches Rust
        find_handler_with_pattern)"""
        request = CapUrn.from_string(cap_urn)
        served = [(cap, factory) for cap, factory in self.handlers
                  if _definition_for(self.manifest, cap) is not None]
        i = CapUrn.select([cap for cap, _ in served], request)
        if i is None:
            return None
        cap, factory = served[i]
        return factory, cap.to_string()

    def run(self) -> None:
        """Run the cartridge runtime.

        **Mode Detection**:
        - No CLI arguments: Cartridge CBOR mode (stdin/stdout binary frames)
        - Any CLI arguments: CLI mode (parse args from cap definitions)

        **CLI Mode**:
        - `manifest` subcommand: output manifest JSON
        - `<op>` subcommand: find cap by op tag, parse args, invoke handler
        - `--help`: show available subcommands

        **Cartridge CBOR Mode** (no CLI args):
        1. Receive HELLO from host
        2. Send HELLO back with manifest (handshake)
        3. A reader thread reads frames (``spawn_frame_reader``): it answers
           a HEARTBEAT itself and passes every frame to the main loop in order
        4. Main loop takes the frames:
           - REQ frames: spawn handler thread, continue reading
           - HEARTBEAT frames: already answered; admit whoever can now go
           - RES/CHUNK/END frames: route to pending peer requests
           - Other frames: ignore
        5. When stdin closes, or the host's process ends: discard every live
           feed, cancel every running handler, wait at most
           :data:`HOST_GONE_GRACE` for them, and exit the process with
           status 0

        **Multiplexing** (CBOR mode): Handlers run in separate threads,
        allowing concurrent processing of multiple requests. Heartbeats are
        answered by the reader, so nothing the main loop waits on delays them.

        **Bidirectional communication** (CBOR mode): Handlers can invoke caps on the host
        using the `PeerInvoker` parameter. Response frames from the host are
        routed to the appropriate pending request by MessageId.
        """
        args = sys.argv
        # What the cartridge and every library it uses log while it handles
        # a request becomes that request's LOG frames, at the level the host
        # named (cartridge_log). A level that names nothing, or a handler the
        # cartridge put on the root logger itself, stops it here, before its
        # handshake.
        cartridge_log.install_cartridge_logging(cartridge_log.level_from_env())

        # No CLI arguments at all → Cartridge CBOR mode
        if len(args) == 1:
            return self.run_cbor_mode()

        # Any CLI arguments → CLI mode
        return self.run_cli_mode(args)

    def run_cli_mode(self, args: List[str]) -> None:
        """Run in CLI mode - parse arguments and invoke handler."""
        # Handle --help at top level
        if len(args) == 2 and args[1] in ['--help', '-h']:
            self.print_help(self.manifest)
            return

        subcommand = args[1]

        # Handle manifest subcommand (always provided by runtime)
        if subcommand == 'manifest':
            print(json.dumps(self.manifest.to_dict(), indent=2))
            return

        # Handle subcommand --help
        if len(args) == 3 and args[2] in ['--help', '-h']:
            cap = self.find_cap_by_alias(self.manifest, subcommand)
            if cap:
                self.print_cap_help(cap)
                return

        # Find cap by command name
        cap = self.find_cap_by_alias(self.manifest, subcommand)
        if cap is None:
            raise UnknownSubcommandError(
                f"Unknown subcommand '{subcommand}'. Run with --help to see available commands."
            )

        # Find handler factory
        try:
            factory = self.find_handler(cap.urn_string())
        except CapUrnParseError as e:
            raise CapUrnError(f"'{cap.urn_string()}': {e}") from e
        if factory is None:
            raise NoHandlerError(f"No handler registered for cap '{cap.urn_string()}'")

        # Build raw CBOR arguments payload (file-path values still raw strings).
        cli_args = args[2:]
        raw_payload = self.build_payload_from_cli(cap, cli_args)

        # CLI-mode foreach iteration. If any file-path arg with is_sequence=False
        # resolved to multiple files, this returns one per-iteration payload per
        # resolved file. Otherwise it returns the single original payload.
        iterations = build_cli_foreach_iterations(raw_payload, cap)
        for per_iter in iterations:
            payload = extract_effective_payload(per_iter, "application/cbor", cap, True)
            self._dispatch_cli_payload(cap, factory, payload)

    def _dispatch_cli_payload(self, cap: Cap, factory: 'OpFactory', payload: bytes) -> None:
        """Dispatch one CLI-mode invocation: take the (already file-path-resolved)
        CBOR arguments payload, build input frames, and run the handler.

        Mirrors capdag/src/bifaci/cartridge_runtime.rs::dispatch_cli_payload.
        """
        request_id = MessageId.new_uuid()
        frames: queue.Queue = queue.Queue()

        try:
            arguments = cbor2.loads(payload) if payload else []
        except Exception as e:
            _log.error(f"Failed to decode CBOR arguments: {e}")
            return

        for i, arg in enumerate(arguments):
            if not isinstance(arg, dict):
                continue
            media_urn = arg.get("media_urn")
            value = arg.get("value")
            if not isinstance(media_urn, str) or value is None:
                continue
            stream_id = f"arg-{i}"
            frames.put(Frame.stream_start(request_id, stream_id, media_urn))
            cbor_encoded = cbor2.dumps(value)
            frames.put(Frame.chunk(request_id, stream_id, 0, cbor_encoded, 0, compute_checksum(cbor_encoded)))
            frames.put(Frame.stream_end(request_id, stream_id, 1))

        frames.put(Frame.end(request_id, None))

        peer = NoPeerInvoker()

        try:
            # The same outputs as the wire path: the command line is a
            # debugging surface for the same contract. It has one standard
            # output, and that carries the cap's main output; another output
            # is a stream the handler may write to, and its data is not
            # printed.
            outputs = ResponseOutputs.for_cap(
                cap.urn_string(), cap, _implementation_name(self.manifest),
                lambda label: CliStreamEmitter(default_label=label),
            )
            input_package = demux_multi_stream(frames)  # Uncredited: CLI mode has no wire peer.
            # No host: the person running the command decides for themselves
            # (12.2 §Policy), so a cartridge run from a command line is under `full`.
            self._policy.set(HostPolicy(NetworkPolicy.FULL))
            dispatch_op(factory(), input_package, outputs, peer, NetworkAccess(self._policy))
        except Exception as e:
            # CLI mode still owes the caller the real failure identity
            # (docs/failure-taxonomy.md).
            code, attribution_class, message, arg_urn, hint = _classify_handler_error(e)
            error_json = {
                "error": message,
                "code": code,
                "attribution_class": attribution_class.as_str(),
            }
            if arg_urn is not None:
                error_json["arg_urn"] = arg_urn
            if hint is not None:
                error_json["hint"] = hint
            print(json.dumps(error_json), file=sys.stderr)
            raise

    def run_cbor_mode(self) -> None:
        """Run in Cartridge CBOR mode - binary frame protocol via stdin/stdout."""
        # The host this cartridge was started by, when one says so: its end
        # is this cartridge's end, as its closing stdin is (docs 13.1). Until
        # the main loop serves (during the handshake) no handler runs, and
        # the process exits at once.
        serving: List[Optional[FrameFeed]] = [None]
        host_pid = host_watch.host_pid_from_env()
        if host_pid is not None:
            def _host_ended() -> None:
                feed_now = serving[0]
                if feed_now is None:
                    os._exit(0)
                feed_now.host_gone()

            host_watch.watch(host_pid, _host_ended)

        # Lock stdin for reading (single reader)
        reader = FrameReader(sys.stdin.buffer)
        # SyncFrameWriter: thread-safe writer with centralized SeqAssigner.
        # All frames written through this get monotonically increasing seq per flow.
        # Matches Rust cartridge_runtime writer thread + SeqAssigner.
        raw_writer = FrameWriter(sys.stdout.buffer)
        # Shared, process-wide drop accounting (L8): the writer's terminal
        # gate and every write-failure share this runtime's counters.
        sync_writer = SyncFrameWriter(
            raw_writer,
            drops=self._drop_counters,
            stragglers=self._straggler_counters,
        )

        # Materialize the concurrency pools BEFORE the handshake — the
        # HELLO carries the full pool-state map (see ``bifaci.pools``), and
        # a declaration that does not resolve against the registered
        # handlers is a cartridge-author bug surfaced right here, at
        # startup.
        declarations = self.manifest.pool_declarations
        materialized = RuntimePools([cap.to_string() for cap, _ in self.handlers], declarations)
        with self._pools_lock:
            self._pools = materialized
            pool_snapshot = materialized.snapshot()

        # Perform handshake - send our manifest in the HELLO response
        # Handshake uses raw_writer directly (HELLO is non-flow, seq doesn't matter)
        try:
            limits = handshake_accept(
                reader, raw_writer, self.manifest_data, pool_snapshot
            )
            reader.set_limits(limits)
            sync_writer.set_limits(limits)
            self.limits = limits
        except Exception as e:
            _log.error(f"Handshake failed: {e}")
            raise

        # Track pending peer requests (cartridge invoking host caps)
        pending_peer_requests: Dict[str, PendingPeerRequest] = {}
        pending_lock = threading.Lock()

        # Track active incoming requests for LIVE frame routing (protocol v4,
        # L16): registered the instant REQ is seen, so subsequent
        # STREAM_START/CHUNK/STREAM_END/END frames route onto the request's
        # raw_queue as they arrive — even before the handler thread is
        # actually spawned (e.g. while capacity-queued). The handler thread's
        # `demux_multi_stream` drains this queue live; there is no
        # buffer-then-dispatch step. Mirrors the Rust reference's
        # `active_requests` map.
        active_requests: Dict[str, ActiveRequest] = {}
        active_requests_lock = threading.Lock()

        # Track active handler threads for cleanup
        active_handlers: List[threading.Thread] = []

        # Every request whose handler has started and not yet returned, by
        # request id: what a cancel acts on. Registered before the handler's
        # thread starts, so a cancel never finds a started request missing;
        # removed when the handler returns.
        running: Dict[str, RunningRequest] = {}
        running_lock = threading.Lock()

        # Routes inbound CREDIT frames to the gates of streams local senders
        # are writing (protocol v4 flow control, both directions). Gates
        # register when an emitter/OutputStream starts a credited stream;
        # close_request releases waiters on handler completion.
        credit_router = CreditRouter()

        # Pool-chain admission (see ``bifaci.pools``): when every pool in a
        # request's chain has room, its handler thread spawns immediately;
        # otherwise it queues on its cap's singleton queue with a "queued"
        # LOG frame telling the pipeline to pause its activity timeout for
        # that body. A chain frees the instant a handler finishes (not on
        # the next stdin frame) — the finishing handler itself drains the
        # oldest admissible queued request (global arrival order).
        def _spawn_thread(request_id: MessageId, routing_id: Optional[MessageId], target_fn: Callable[[], None]) -> None:
            with running_lock:
                running[request_id.to_string()] = RunningRequest(
                    terminal=TerminalClaim(), routing_id=routing_id,
                )
            thread = threading.Thread(target=target_fn, daemon=True)
            thread.start()
            active_handlers.append(thread)

        def _admit_waiting() -> None:
            """Start everyone in line who can now go, in the model's order:
            the request that has waited longest among those whose whole chain
            has room, then the next, until nobody in line can be admitted.
            Called whenever anything changed — a handler finished, the
            operator changed a limit, the cartridge reported what it can
            serve. One release can free a slot for more than one waiter (two
            caps that shared nothing but the pools the finished request
            held), so it admits until none is left, never just one."""
            while True:
                with self._pools_lock:
                    admitted = self._pools.admit_next()
                if admitted is None:
                    return
                _, (qrid, qxid, qfn) = admitted
                dequeued_log = Frame.log(
                    qrid,
                    "dequeued",
                    AttributionClass.INTERNAL,
                    "Request dequeued, handler starting",
                )
                dequeued_log.routing_id = qxid
                try:
                    sync_writer.write(dequeued_log)
                except Exception:
                    pass
                _spawn_thread(qrid, qxid, qfn)

        with self._pools_lock:
            self._pools_changed = _admit_waiting

        def _terminal(request_id: MessageId) -> TerminalClaim:
            with running_lock:
                return running[request_id.to_string()].terminal

        def _on_handler_done(request_id: MessageId, pattern: str) -> None:
            """Called by a handler thread right after it finishes (success or
            error) — sends the cancel's ERR when a cancel ended the request,
            releases its whole pool chain, releases its credit waiters (L13),
            and starts everyone in line who can now go."""
            with running_lock:
                done = running.pop(request_id.to_string())
            if done.cancelled is not None:
                reason = done.cancelled
                err_frame = Frame.err(
                    request_id, reason.terminal_code(), reason.terminal_class(), reason.terminal_message(),
                )
                err_frame.routing_id = done.routing_id
                try:
                    sync_writer.write(err_frame)
                except Exception as write_err:
                    _log.error(f"Failed to write cancel ERR: {write_err}")
            credit_router.close_request(request_id, "END")
            with self._pools_lock:
                self._pools.release(pattern)
            _admit_waiting()

        def _spawn_or_queue(request_id: MessageId, routing_id: Optional[MessageId], pattern: str, target_fn: Callable[[], None]) -> None:
            """Dispatch a live-routed request: spawn its handler immediately
            when its whole pool chain has room and nobody in line could go
            instead, else put it in line with a "queued" LOG frame. Input
            frames route onto the request's raw_queue as they arrive
            regardless (protocol v4, L16) — nothing is buffered to completion
            before dispatch."""
            with self._pools_lock:
                queue_pos = self._pools.arrive(
                    pattern, (request_id, routing_id, target_fn)
                )
            if queue_pos is not None:
                log_frame = Frame.log(
                    request_id,
                    "queued",
                    AttributionClass.INTERNAL,
                    f"Request queued (position {queue_pos} on pool '{pattern}')",
                )
                log_frame.routing_id = routing_id
                try:
                    sync_writer.write(log_frame)
                except Exception:
                    pass
                # It waits behind whoever could already go: start them.
                _admit_waiting()
            else:
                _spawn_thread(request_id, routing_id, target_fn)

        # The host's frames are read on a thread of their own, which also
        # answers heartbeats: see ``spawn_frame_reader`` for why neither may
        # wait on this loop.
        feed = spawn_frame_reader(
            reader,
            HeartbeatResponder(
                self._pools,
                self._pools_lock,
                self._drop_counters,
                self._straggler_counters,
                self.protocol_overruns_total,
            ),
            sync_writer,
        )

        serving[0] = feed

        # Process requests - main loop stays responsive
        input_ended = False
        try:
            while True:
                # Clean up finished handlers periodically
                active_handlers = [h for h in active_handlers if h.is_alive()]

                try:
                    frame = feed.next()
                except FrameReaderFailure as e:
                    _log.error(f"{e}")
                    break

                if frame is None:
                    # EOF - stdin closed, or the host's process ended
                    input_ended = True
                    break

                if frame.frame_type == FrameType.REQ:
                    # Extract routing_id (XID) FIRST — all error paths must include it
                    routing_id_for_errors = frame.routing_id

                    cap_urn = frame.cap
                    if cap_urn is None:
                        err_frame = Frame.err(
                            frame.id,
                            "INVALID_REQUEST",
                            AttributionClass.INTERNAL,
                            "Request missing cap URN"
                        )
                        err_frame.routing_id = routing_id_for_errors
                        try:
                            sync_writer.write(err_frame)
                        except Exception:
                            pass
                        continue

                    # No routed request before the host's first policy: a
                    # cartridge never serves work without knowing what it may do.
                    # The host's identity check belongs to the handshake and comes
                    # before any policy (12.3).
                    if self._policy.current() is None and not _is_identity_request(cap_urn):
                        err_frame = Frame.err(
                            frame.id,
                            "PROTOCOL_VIOLATION",
                            AttributionClass.INTERNAL,
                            f"request for '{cap_urn}' arrived before the host sent its policy; "
                            "a host sends Policy before it routes anything to a cartridge",
                        )
                        err_frame.routing_id = routing_id_for_errors
                        try:
                            sync_writer.write(err_frame)
                        except Exception:
                            pass
                        continue

                    raw_payload = frame.payload if frame.payload is not None else b""

                    # Protocol v2: REQ must have empty payload — arguments come as streams
                    if len(raw_payload) > 0:
                        err_frame = Frame.err(
                            frame.id,
                            "PROTOCOL_ERROR",
                            AttributionClass.INTERNAL,
                            "REQ frame must have empty payload — use STREAM_START for arguments"
                        )
                        err_frame.routing_id = routing_id_for_errors
                        try:
                            sync_writer.write(err_frame)
                        except Exception:
                            pass
                        continue

                    try:
                        found = self.find_handler_with_pattern(cap_urn)
                    except CapUrnParseError as e:
                        err_frame = Frame.err(
                            frame.id,
                            "INVALID_REQUEST",
                            AttributionClass.INTERNAL,
                            f"Request cap URN '{cap_urn}' does not parse: {e}",
                        )
                        err_frame.routing_id = routing_id_for_errors
                        try:
                            sync_writer.write(err_frame)
                        except Exception:
                            pass
                        continue
                    factory, pattern = found if found is not None else (None, None)
                    if factory is None:
                        # A dispatched cap this binary doesn't handle is a
                        # deployment/manifest mismatch — Environment.
                        err_frame = Frame.err(
                            frame.id,
                            "NO_HANDLER",
                            AttributionClass.ENVIRONMENT,
                            f"No handler registered for cap: {cap_urn}",
                        )
                        err_frame.routing_id = routing_id_for_errors
                        try:
                            sync_writer.write(err_frame)
                        except Exception:
                            pass
                        continue

                    # Register the LIVE per-request frame queue NOW — before the
                    # handler thread is spawned — so subsequent STREAM_START/
                    # CHUNK/STREAM_END/END frames route onto it immediately
                    # (even while capacity-queued). The handler's
                    # `demux_multi_stream` drains this queue incrementally as
                    # frames arrive (protocol v4, L16) — never buffered to
                    # completion first.
                    request_id = frame.id
                    routing_id = frame.routing_id
                    with active_requests_lock:
                        active_requests[request_id.to_string()] = ActiveRequest(
                            cap_urn=cap_urn, routing_id=routing_id,
                        )
                    raw_queue = active_requests[request_id.to_string()].raw_queue

                    _max_chunk = self.limits.max_chunk
                    _initial_credit = self.limits.initial_credit

                    def handle_request(
                        request_id=request_id,
                        raw_queue=raw_queue,
                        factory=factory,
                        pattern=pattern,
                        max_chunk=_max_chunk,
                        routing_id=routing_id,
                        initial_credit=_initial_credit,
                        cap_urn=cap_urn,
                    ):
                        import uuid as _uuid
                        response_stream_prefix = f"resp-{_uuid.uuid4().hex[:8]}"
                        opened: List[ThreadSafeEmitter] = []

                        def open_stream(label: str) -> ThreadSafeEmitter:
                            # SyncFrameWriter assigns seq centrally for all frames.
                            # routing_id (XID) is propagated from incoming REQ to
                            # all response frames. Output is credited (L9): the
                            # receiver's consumption grants each stream's window.
                            stream = ThreadSafeEmitter(
                                sync_writer, request_id, f"{response_stream_prefix}-{len(opened)}",
                                label, routing_id, max_chunk,
                                credit_router=credit_router, initial_credit=initial_credit,
                            )
                            opened.append(stream)
                            return stream

                        # One stream per output the cap declares, each naming its
                        # output. The main output's label is DERIVED from the
                        # cap's declared effect — not chosen by the op — so an
                        # honest lib-runtime cartridge satisfies the engine's
                        # effect audit by construction. An underivable label is a
                        # broken cap declaration: fail the request, never fall
                        # back.
                        try:
                            # The handler was chosen for a cap with a
                            # definition (find_handler_with_pattern): the one
                            # its outputs are made from.
                            definition = _definition_for(self.manifest, CapUrn.from_string(pattern))
                            assert definition is not None, "a handler is chosen only for a cap with a definition"
                            outputs = ResponseOutputs.for_cap(
                                cap_urn, definition, _implementation_name(self.manifest), open_stream,
                            )
                        except Exception as derive_err:
                            _log.error(
                                f"response media derivation FAILED: cap={cap_urn} error={derive_err}",
                            )
                            err_frame = _handler_err_frame(request_id, derive_err)
                            err_frame.routing_id = routing_id
                            if _terminal(request_id).for_handler():
                                try:
                                    sync_writer.write(err_frame)
                                except Exception as write_err:
                                    _log.error(
                                        f"Failed to write error response: {write_err}",
                                    )
                            # Release credit waiters and the pool chain exactly
                            # like a completed handler (L13) — a failed derivation
                            # must not leak the chain.
                            _on_handler_done(request_id, pattern)
                            return
                        emitter = outputs.main()
                        peer_invoker = PeerInvokerImpl(
                            sync_writer, pending_peer_requests, max_chunk,
                            credit_router=credit_router, initial_credit=initial_credit,
                            origin=request_id.to_string(),
                        )
                        terminal = _terminal(request_id)

                        try:
                            # Input streams are credited (L14): the handler's
                            # consumption grants the engine's sender window;
                            # over-window chunks are CREDIT_VIOLATION. Delivered
                            # LIVE as frames arrive on raw_queue — never
                            # buffered to completion first.
                            # Live-feed resolution context (13.2). The
                            # per-request handle list is registered under the
                            # rid so a STOP (non-force CANCEL) closes the taps
                            # and the run drains (15.2 §Runs Stop) — mirroring
                            # the Rust/Swift Cancel arm.
                            try:
                                lf_handles: list = []
                                with self._lf_handles_lock:
                                    self._live_feed_handles_by_rid[str(request_id)] = lf_handles
                                lf_ctx = LiveFeedContext(
                                    cap_urn,
                                    self.manifest,
                                    self._live_families,
                                    self._live_feed_overruns,
                                    lf_handles,
                                )
                            except Exception as lf_err:
                                _log.error(
                                    f"live-feed context unavailable for cap={cap_urn}: {lf_err}",
                                )
                                lf_ctx = None
                            input_package = demux_multi_stream(
                                raw_queue,
                                InputCreditContext(
                                    writer=sync_writer, rid=request_id, xid=routing_id,
                                    initial_credit=initial_credit,
                                ),
                                live_feed_ctx=lf_ctx,
                            )
                            def report_feeds() -> None:
                                # What each live feed the request opened
                                # delivered, said before the terminal, which
                                # ends what the host reads of the request: the
                                # run records it as the source the feed was
                                # (13.2 §Reference Media).
                                from capdag.bifaci.live_feed import LiveFeedTally

                                with self._lf_handles_lock:
                                    opened = list(lf_handles)
                                for handle in opened:
                                    tally = handle.tally()
                                    if tally is None:
                                        continue
                                    log = Frame.log(request_id, "info", AttributionClass.INTERNAL, tally.message())
                                    log.meta[LiveFeedTally.META_KEY] = tally.meta_value()
                                    log.routing_id = routing_id
                                    sync_writer.write(log)

                            try:
                                # Every output is ended when the op returns —
                                # a required sequence it never wrote to is sent
                                # empty, an optional output it never wrote to is
                                # not sent, and a required single value it never
                                # wrote to fails the request.
                                dispatch_op(factory(), input_package, outputs, peer_invoker, NetworkAccess(self._policy))

                                # A cancel that claimed the request first ends it
                                # with its own ERR, sent once this returns.
                                if terminal.for_handler():
                                    report_feeds()
                                    # END (seq assigned by SyncFrameWriter) carries
                                    # the handler's declared final progress (L3/L5).
                                    sync_writer.write(emitter.end_frame())

                            except Exception as e:
                                # The ERR frame carries the failure's DECLARED
                                # identity (docs/failure-taxonomy.md): the code,
                                # class, and argument attribution from the emit
                                # source when classified, HANDLER_ERROR/INTERNAL
                                # when the handler never declared one.
                                err_frame = _handler_err_frame(request_id, e)
                                err_frame.routing_id = routing_id  # Propagate XID
                                if terminal.for_handler():
                                    try:
                                        report_feeds()
                                        sync_writer.write(err_frame)
                                    except Exception as write_err:
                                        _log.error(f"Failed to write error response: {write_err}")
                        finally:
                            # The request is over: its feeds are closed (a
                            # handler that consumed them already saw their end)
                            # and the rid leaves the stop registry.
                            with self._lf_handles_lock:
                                for handle in self._live_feed_handles_by_rid.pop(str(request_id), []):
                                    handle.discard()
                            # Release this request's credit waiters (L13), the
                            # whole pool chain, and immediately admit the oldest
                            # admissible queued request.
                            _on_handler_done(request_id, pattern)

                    _spawn_or_queue(request_id, routing_id, pattern, handle_request)
                    continue  # Wait for STREAM_START/CHUNK/STREAM_END/END frames

                elif frame.frame_type == FrameType.CLOSE_STREAM:
                    # The tap-off (15.2 §Runs Stop): close the request's live feed
                    # taps — capture ends, the pipeline drains, and the run
                    # completes its outputs (a stopped recording is a valid
                    # recording). Nothing is cancelled. A CloseStream for a
                    # request that holds no open feed is a caller's mistake,
                    # logged and ignored — it never turns into an abort.
                    target_rid = frame.id
                    with self._lf_handles_lock:
                        feeds = list(self._live_feed_handles_by_rid.get(str(target_rid), []))
                    if feeds:
                        for handle in feeds:
                            handle.close()
                    else:
                        _log.debug(
                            f"CloseStream for rid={target_rid} with no open "
                            "live feed — nothing to close, request continues",
                        )

                elif frame.frame_type == FrameType.CANCEL:
                    # The attribution rides in meta like an ERR's (12.2 §Cancel);
                    # an unattributed Cancel is still a cancel. (matches the Rust
                    # runtime's Cancel arm)
                    target_rid = frame.id
                    key = target_rid.to_string()
                    reason = frame.cancel_reason()
                    assert reason is not None
                    # Close any live feeds the request holds so a capture source
                    # does not keep producing for a request that is ending.
                    with self._lf_handles_lock:
                        feeds = self._live_feed_handles_by_rid.pop(str(target_rid), [])
                    for handle in feeds:
                        handle.discard()

                    # Case 1: queued on its singleton pool — take it out of line
                    # (it holds no pool slots) and answer with the cancel's ERR.
                    with self._pools_lock:
                        queued = self._pools.remove_queued(lambda request: request[0] == target_rid)
                    if queued is not None:
                        with active_requests_lock:
                            active_requests.pop(key, None)
                        err_frame = Frame.err(
                            target_rid, reason.terminal_code(), reason.terminal_class(),
                            f"{reason.terminal_message()} (while queued)",
                        )
                        err_frame.routing_id = queued[1]
                        try:
                            sync_writer.write(err_frame)
                        except Exception as write_err:
                            _log.error(f"Failed to write cancel ERR: {write_err}")
                        continue

                    # Case 2: its handler is running — a cooperative cancel (a
                    # Python thread cannot be aborted, and need not be). The
                    # handler may already have ended the request and not yet
                    # returned: then a cancel's ERR would be a second terminal,
                    # and the cancel adds nothing. Otherwise the cancel ends it:
                    # its input stops (a reader of it gets StreamAbandoned), its
                    # credit waiters and peer calls are released, and its ERR is
                    # sent when the handler returns.
                    with running_lock:
                        target = running.get(key)
                        claimed = target is not None and target.terminal.for_cancel()
                        if claimed:
                            target.cancelled = reason
                    if target is None:
                        # Case 3: unknown — already ended, or never seen.
                        _log.debug(f"Cancel for unknown rid={target_rid} — ignoring")
                        continue
                    if not claimed:
                        _log.debug(
                            f"Cancel for rid={target_rid} whose handler already ended it — nothing to send",
                        )
                        continue
                    with active_requests_lock:
                        ar = active_requests.pop(key, None)
                    if ar is not None:
                        ar.raw_queue.put(None)
                    # A cancelled producer must not hang on credit (L13, L17).
                    credit_router.close_request(target_rid, reason.terminal_code())
                    # Its peer calls end under the SAME reason — a peer of a
                    # cancelled request is collateral of the same failure. Their
                    # response queues end without an END, so a reader of one gets
                    # StreamAbandoned.
                    with pending_lock:
                        peers = [
                            (peer_key, pending)
                            for peer_key, pending in pending_peer_requests.items()
                            if pending.origin == key
                        ]
                        for peer_key, _ in peers:
                            del pending_peer_requests[peer_key]
                    for peer_key, pending in peers:
                        try:
                            sync_writer.write(Frame.cancel(pending.rid, reason))
                        except Exception as write_err:
                            _log.error(f"Failed to write peer Cancel: {write_err}")
                        pending.queue.put(None)
                    _log.info(f"Cancelled in-flight request (cooperative): rid={target_rid}")

                elif frame.frame_type == FrameType.HEARTBEAT:
                    # ALREADY ANSWERED, by the reader's own thread (see
                    # ``spawn_frame_reader``). It is passed on so this loop
                    # turns: a probe may have raised a pool's capacity, and a
                    # limit that rose may let requests in line go.
                    _admit_waiting()

                elif frame.frame_type == FrameType.CREDIT:
                    # Flow-control grant for one of this request's output streams
                    # (ours or a peer-call arg stream). Grants only ever unblock a
                    # credit-waiting sender; a grant for a request with no
                    # registered gate (request finished, or its output is not
                    # credit-blocked) is a correct no-op.
                    credit_router.grant(frame)

                elif frame.frame_type == FrameType.HELLO:
                    # Unexpected HELLO after handshake - protocol error
                    err_frame = Frame.err(
                        frame.id,
                        "PROTOCOL_ERROR",
                        AttributionClass.INTERNAL,
                        "Unexpected HELLO after handshake",
                    )
                    try:
                        sync_writer.write(err_frame)
                    except Exception:
                        pass

                elif frame.frame_type in (
                    FrameType.STREAM_START, FrameType.CHUNK, FrameType.STREAM_END, FrameType.LOG,
                ):
                    # Route to the active (live) request's raw queue, or to a
                    # pending peer-response queue. No frame-level validation
                    # here — that is the receiving demux's job
                    # (`demux_multi_stream` / peer-response consumption), exactly
                    # like the Rust reference's routing-only main loop.
                    frame_id_str = frame.id.to_string()
                    with active_requests_lock:
                        ar = active_requests.get(frame_id_str)
                    if ar is not None:
                        ar.raw_queue.put(frame)
                        continue
                    with pending_lock:
                        peer = pending_peer_requests.get(frame_id_str)
                        if peer is not None:
                            peer.queue.put(frame)
                    if peer is None:
                        _log.warning(
                            f"{frame.frame_type} rid={frame_id_str} not found "
                            "in active_requests or pending_peer_requests",
                        )

                elif frame.frame_type == FrameType.END:
                    # Route END like any other flow frame, then stop routing
                    # further frames for this request — the demux thread sees
                    # END and stops draining (matches the Rust reference: the
                    # active_requests entry is dropped right after routing END).
                    frame_id_str = frame.id.to_string()
                    with active_requests_lock:
                        ar = active_requests.pop(frame_id_str, None)
                    if ar is not None:
                        ar.raw_queue.put(frame)
                        continue

                    # Not an incoming request end - must be a peer response end
                    # Forward bare Frame to handler's queue and close channel
                    with pending_lock:
                        if frame_id_str in pending_peer_requests:
                            pending_req = pending_peer_requests[frame_id_str]
                            pending_req.ended = True
                            pending_req.queue.put(frame)
                            pending_req.queue.put(None)  # Signal end of stream
                            del pending_peer_requests[frame_id_str]

                elif frame.frame_type == FrameType.ERR:
                    # Error frame from host - could be response to peer request
                    # Forward bare Frame to handler's queue and close channel
                    frame_id_str = frame.id.to_string()
                    with active_requests_lock:
                        ar = active_requests.pop(frame_id_str, None)
                    if ar is not None:
                        ar.raw_queue.put(frame)
                        continue
                    with pending_lock:
                        if frame_id_str in pending_peer_requests:
                            pending_req = pending_peer_requests[frame_id_str]
                            pending_req.ended = True
                            pending_req.queue.put(frame)
                            pending_req.queue.put(None)  # Signal end of stream
                            del pending_peer_requests[frame_id_str]

                elif frame.frame_type in (FrameType.RELAY_NOTIFY, FrameType.RELAY_STATE):
                    # Relay-level frames must never reach a cartridge runtime.
                    # If they do, it's a bug in the relay layer — fail hard.
                    raise ProtocolError(
                        f"Relay frame {frame.frame_type} must not reach cartridge runtime"
                    )

                elif frame.frame_type == FrameType.POLICY:
                    # The host's new policy (12.2 §Policy): every handler's
                    # network() reads it at its next check, running ones too.
                    try:
                        self._policy.set(frame.host_policy())
                    except ValueError as e:
                        raise ProtocolError(str(e)) from None
        finally:
            # A loop that ends, however it ends, stops the reader too:
            # nothing is left answering for a runtime that has stopped.
            feed.stop()

        if input_ended:
            # The host has closed stdin, or its process has ended (docs 13.1,
            # "When the host goes"): nothing more will ask this cartridge for
            # anything, and nothing it writes will be read. Every live feed is
            # closed and what it still holds is dropped, as an abort's is, and every
            # running handler is cancelled as a Cancel does, writing no frame:
            # its input ends, a writer waiting for credit is released, and its
            # peer calls go unanswered. A handler that reads a feed whole ends
            # with the feed; one that does not end within the grace is not
            # waited for, and the process exits.
            grace = time.monotonic() + HOST_GONE_GRACE
            with self._lf_handles_lock:
                feeds = [handle for handles in self._live_feed_handles_by_rid.values() for handle in handles]
            for handle in feeds:
                handle.discard()
            with active_requests_lock:
                ending = list(active_requests.items())
                active_requests.clear()
            for key, ar in ending:
                ar.raw_queue.put(None)
            credit_router.close_all("CANCELLED")
            with pending_lock:
                peers = list(pending_peer_requests.values())
                pending_peer_requests.clear()
            for pending in peers:
                pending.queue.put(None)
            for thread in active_handlers:
                thread.join(timeout=max(0.0, grace - time.monotonic()))
            # What the handlers wrote before they ended goes out, when the
            # host still reads it.
            try:
                sys.stdout.buffer.flush()
            except Exception:
                pass
            # Exits here rather than returning: a handler still running past
            # the grace, or a thread a provider started, would keep the
            # interpreter alive.
            os._exit(0)

        # Wait for all active handlers to complete before exiting
        for thread in active_handlers:
            thread.join(timeout=5.0)  # 5 second timeout per thread

    def find_cap_by_alias(self, manifest: CapManifest, alias: str) -> Optional[Cap]:
        """Find a cap by one of its aliases (the CLI subcommand). Aliases are
        globally unique, so at most one cap matches."""
        for cap in manifest.all_caps():
            if cap.has_alias(alias):
                return cap
        return None

    def _get_positional_args(self, args: List[str]) -> List[str]:
        """Get positional arguments (non-flag arguments).

        Filters out CLI flags (starting with '-') and their values.
        """
        positional = []
        skip_next = False

        for arg in args:
            if skip_next:
                skip_next = False
                continue
            if arg.startswith('-'):
                # This is a flag - skip its value too
                if '=' not in arg:
                    skip_next = True
            else:
                positional.append(arg)

        return positional

    def _get_cli_flag_value(self, args: List[str], flag: str) -> Optional[str]:
        """Get value for a CLI flag (e.g., --model "value").

        Supports both formats:
        - --flag value
        - --flag=value
        """
        i = 0
        while i < len(args):
            arg = args[i]
            if arg == flag:
                if i + 1 < len(args):
                    return args[i + 1]
                return None
            # Handle --flag=value format
            if arg.startswith(f"{flag}="):
                return arg[len(flag) + 1:]
            i += 1
        return None

    def _read_stdin_if_available(self) -> Optional[bytes]:
        """Read piped stdin, or None when there is none.

        Mirrors capdag/src/bifaci/cartridge_runtime.rs::read_piped_stdin, and
        the mirroring is the point: a terminal means nothing was piped, and
        anything else is read to the end.

        This used to ask `select.select()` whether data was ready first. On
        Windows `select` accepts ONLY sockets — a pipe raises `OSError` — and
        the exception was caught and turned into "no stdin". So on Windows
        every Python cartridge silently believed nothing was piped to it: the
        cap's required argument was never filled, and the runtime refused with
        `MissingArgumentError` naming an argument the caller HAD supplied,
        before the handler was ever reached.

        The check was also wrong where it worked. `select` reports readiness,
        not existence: a producer that has not written its first byte yet is
        not ready, and a fast enough consumer read "no stdin" from a pipe that
        was about to deliver megabytes.

        There is nothing to be non-blocking about. A cartridge invoked with
        stdin redirected is being given input; one invoked from a terminal is
        not, and `isatty` is the portable question that separates them.
        """
        # A terminal means nobody piped anything: reading would block on a
        # person who is not there to type.
        if sys.stdin.isatty():
            return None

        # pytest replaces stdin with an object that raises on read to catch
        # tests that accidentally block. It is not a pipe and has no bytes.
        if 'DontReadFromInput' in type(sys.stdin).__name__:
            return None

        buffer = getattr(sys.stdin, "buffer", None)
        if buffer is None:
            # Something replaced stdin with a text-only stream — a harness, a
            # notebook. Not a pipe carrying bytes, and encoding a str back into
            # bytes here would guess at an encoding the producer never stated.
            return None
        data = buffer.read()
        return data or None

    def _build_payload_from_streaming_reader(self, cap: Cap, reader, max_chunk: int) -> bytes:
        """Build CBOR payload from streaming reader (testable version).

        This simulates the CBOR chunked request flow for CLI piped stdin:
        - Pure binary chunks from reader
        - Accumulated in chunks (respecting max_chunk size)
        - Built into CBOR arguments array (same format as CBOR mode)

        This makes all 4 modes use the SAME payload format:
        - CLI file path → read file → payload
        - CLI piped binary → chunk reader → payload
        - CBOR chunked → payload
        - CBOR file path → auto-convert → payload

        Args:
            cap: The capability being invoked
            reader: Binary stream reader (e.g., io.BytesIO)
            max_chunk: Maximum chunk size for reading

        Returns:
            CBOR-encoded array of CapArgumentValue objects

        Raises:
            IOError: If reader encounters an error
        """
        # Accumulate chunks
        chunks = []
        total_bytes = 0

        while True:
            chunk = reader.read(max_chunk)
            if not chunk:
                break
            chunks.append(chunk)
            total_bytes += len(chunk)

        # Concatenate chunks
        complete_payload = b''.join(chunks)

        # Build CBOR arguments array (same format as CBOR mode)
        cap_urn = CapUrn.from_string(cap.urn_string())
        expected_media_urn = cap_urn.in_spec()

        arg = CapArgumentValue(media_urn=expected_media_urn, value=complete_payload)

        # Encode as CBOR array
        cbor_args = [
            {
                "media_urn": arg.media_urn,
                "value": arg.value,
            }
        ]

        return cbor2.dumps(cbor_args)


    def build_payload_from_cli(self, cap: Cap, cli_args: List[str]) -> bytes:
        """Build the raw CBOR arguments payload from CLI args.

        Mirrors capdag/src/bifaci/cartridge_runtime.rs::build_payload_from_cli.

        File-path values stay as raw path/glob strings here — file reading
        and glob expansion happen later in extract_effective_payload (after
        CLI-mode foreach iteration via build_cli_foreach_iterations).
        """
        # Check for stdin data if cap accepts stdin (non-blocking).
        stdin_data: Optional[bytes] = None
        if cap.accepts_stdin():
            stdin_data = self._read_stdin_if_available()

        arguments: List[CapArgumentValue] = []
        for arg_def in cap.get_args():
            value, came_from_stdin = self._extract_arg_value(arg_def, cli_args, stdin_data)
            if value is not None:
                # Determine media_urn: if value came from stdin source, use stdin's media_urn.
                # Otherwise use arg's media_urn as-is (file-path conversion happens later).
                media_urn = arg_def.media_urn
                if came_from_stdin:
                    from capdag.cap.definition import StdinSource as _StdinSource
                    for s in arg_def.sources:
                        if isinstance(s, _StdinSource):
                            media_urn = s.stdin
                            break
                arguments.append(CapArgumentValue(media_urn=media_urn, value=value))
            elif arg_def.required:
                raise MissingArgumentError(f"Required argument '{arg_def.media_urn}' not provided")

        # If no arguments are defined but stdin data exists, use it as raw payload.
        if not cap.get_args():
            if stdin_data is not None:
                return stdin_data
            return b''

        if arguments:
            cbor_args = [
                {"media_urn": arg.media_urn, "value": arg.value}
                for arg in arguments
            ]
            try:
                return cbor2.dumps(cbor_args)
            except Exception as e:
                raise SerializeError(f"Failed to encode CBOR payload: {e}")

        return b''

    def _extract_arg_value(
        self,
        arg_def: CapArg,
        cli_args: List[str],
        stdin_data: Optional[bytes],
    ) -> Tuple[Optional[bytes], bool]:
        """Extract a single argument value from CLI args or stdin.

        Mirrors capdag/src/bifaci/cartridge_runtime.rs::extract_arg_value.

        Returns (value, came_from_stdin). RAW values only — file-path
        auto-conversion happens later in extract_effective_payload, after
        CLI-mode foreach iteration.
        """
        from capdag.cap.definition import StdinSource, PositionSource, CliFlagSource

        for source in arg_def.sources:
            if isinstance(source, CliFlagSource):
                value = self._get_cli_flag_value(cli_args, source.cli_flag)
                if value is not None:
                    return value.encode('utf-8'), False
            elif isinstance(source, PositionSource):
                positional = self._get_positional_args(cli_args)
                pos = source.position
                if pos < len(positional):
                    return positional[pos].encode('utf-8'), False
            elif isinstance(source, StdinSource):
                if stdin_data is not None:
                    return stdin_data, True

        # Try default value.
        #
        # The wire contract for an arg stream is "bytes of the typed
        # media URN". For a `media:enc=utf8`-shaped arg that's plain
        # UTF-8 text — NOT a JSON-encoded form. A naive
        # `json.dumps(default).encode('utf-8')` would corrupt every
        # string default by wrapping it in `"…"` quotes — the
        # handler's UTF-8 decode would surface a literal quoted
        # string and downstream parsers (model-spec, system-prompt,
        # etc.) would silently choke. Encode each scalar JSON
        # value as its lexical wire form, matching exactly what
        # the same value typed at the CLI flag would produce.
        # Composite defaults (list, dict) ARE JSON on the wire by
        # design and route through `json.dumps`.
        if arg_def.default_value is not None:
            default = arg_def.default_value
            try:
                # `bool` is a subclass of `int` in Python; check it
                # first or `True` falls into the integer branch and
                # serialises as `b"1"` instead of `b"true"`.
                if isinstance(default, bool):
                    return (b'true' if default else b'false'), False
                if isinstance(default, str):
                    return default.encode('utf-8'), False
                if isinstance(default, (int, float)):
                    # JSON's numeric grammar matches Python's
                    # `json.dumps` here — and consumers parse via
                    # `int()` / `float()` which accept the same
                    # forms. Route through `json.dumps` so the wire
                    # form is exactly the JSON representation.
                    return json.dumps(default).encode('utf-8'), False
                if default is None:
                    return b'', False
                # list / dict / nested structures — JSON on the wire.
                return json.dumps(default).encode('utf-8'), False
            except Exception as e:
                raise SerializeError(str(e))

        return None, False


    def print_help(self, manifest: CapManifest) -> None:
        """Print help message showing all available subcommands."""
        print(f"{manifest.name} v{manifest.version}", file=sys.stderr)
        print(manifest.description, file=sys.stderr)
        print(file=sys.stderr)
        print("USAGE:", file=sys.stderr)
        print(f"    {manifest.name.lower()} <COMMAND> [OPTIONS]", file=sys.stderr)
        print(file=sys.stderr)
        print("COMMANDS:", file=sys.stderr)
        print("    manifest    Output the cartridge manifest as JSON", file=sys.stderr)

        for cap in manifest.all_caps():
            desc = cap.cap_description or cap.title
            print(f"    {cap.primary_alias():<12} {desc}", file=sys.stderr)

        print(file=sys.stderr)
        print(f"Run '{manifest.name.lower()} <COMMAND> --help' for more information on a command.", file=sys.stderr)

    def print_cap_help(self, cap: Cap) -> None:
        """Print help for a specific cap."""
        print(cap.title, file=sys.stderr)
        if cap.cap_description:
            print(cap.cap_description, file=sys.stderr)
        print(file=sys.stderr)
        print("USAGE:", file=sys.stderr)
        print(f"    cartridge {cap.primary_alias()} [OPTIONS]", file=sys.stderr)
        print(file=sys.stderr)

        args = cap.get_args()
        if args:
            print("OPTIONS:", file=sys.stderr)
            for arg in args:
                required = " (required)" if arg.required else ""
                desc = arg.arg_description or ""

                for source in arg.sources:
                    if isinstance(source, dict) and 'cli_flag' in source:
                        print(f"    {source['cli_flag']:<16} {desc}{required}", file=sys.stderr)
                    elif isinstance(source, dict) and 'position' in source:
                        print(f"    <arg{source['position']}>          {desc}{required}", file=sys.stderr)
                    elif isinstance(source, dict) and 'stdin' in source:
                        print(f"    (stdin: {source['stdin']}) {desc}{required}", file=sys.stderr)

    def get_limits(self) -> Limits:
        """Get the current protocol limits"""
        return self.limits
