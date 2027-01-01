"""Tests for RelaySwitch — TEST426-TEST435, TEST7025/7035-7038/7085/7091/7093"""

import dataclasses
import itertools
import json
import queue
import socket
import threading
import time
from io import BytesIO

import pytest

from capdag.bifaci.frame import AttributionClass, CancelReason, CreditDirection, DEFAULT_INITIAL_CREDIT, DropReason, Frame, FrameType, Limits, MessageId, compute_checksum
from capdag.bifaci.io import CborError
from capdag.bifaci.io import FrameReader, FrameWriter, identity_probe_frames
from capdag.bifaci.host_view import HostClock
from capdag.bifaci.relay_switch import (
    CartridgeAttachmentError,
    CartridgeAttachmentErrorKind,
    RelaySwitch,
    SocketPair,
    InvalidRequestError,
    NoHandlerError,
    ProtocolError,
    _parse_relay_notify_payload,
)
from capdag.bifaci.request_state import RequestState, RoutingEntry
from capdag.bifaci.cartridge_address import (
    CartridgeAddress,
    TARGET_CARTRIDGE_META,
    take_target_cartridge,
)
from capdag.bifaci.cartridge_repo import CartridgeChannel
from capdag.bifaci.policy import HostPolicy, NetworkPolicy
from capdag.urn.cap_urn import CapUrn

# The policy a test switch is built with: `full`, so nothing a test routes is
# refused for reaching the network.
_FULL_POLICY = HostPolicy(NetworkPolicy.FULL)
from capdag.bifaci.stats import DropCounters

CAP_IDENTITY = "cap:effect=none"
CAP_GENERIC = "cap:echo"


def _master_for(switch, cap_urn: str, preferred_cap=None):
    """The master a call for ``cap_urn`` is routed through, or None when no
    attached cartridge serves it."""
    with switch._lock:
        route = switch._find_route_for_cap(
            CapUrn.from_string(cap_urn),
            None if preferred_cap is None else CapUrn.from_string(preferred_cap),
        )
    return None if route is None else route.master_idx


def send_notify(writer: FrameWriter, manifest_json: dict, limits: Limits):
    """Helper to send RelayNotify"""
    manifest_bytes = json.dumps(manifest_json).encode("utf-8")
    notify = Frame.relay_notify(
        manifest_bytes,
        limits.max_frame,
        limits.max_chunk,
        limits.max_reorder_buffer,
    )
    writer.write(notify)


_make_manifest_counter = itertools.count(1)


def _test_pool_states_json(cap_urns) -> dict:
    """A roster pools map for test stats: one at-rest singleton per cap
    (canonical URN) plus the mandatory ``all`` pool — the pool-map
    equivalent of the retired scalar handler_capacity."""
    from capdag.urn.cap_urn import CapUrn

    def at_rest():
        return {"declared": 0, "configured": 0, "active": 0, "queued": 0}

    pools = {CapUrn.from_string(u).to_string(): at_rest() for u in cap_urns}
    pools["all"] = at_rest()
    return pools


def make_manifest(*caps: str) -> dict:
    """Build a RelayNotify-shaped manifest dict from a flat cap-urn list.

    The wire schema embeds caps inside ``installed_cartridges[*].cap_groups``,
    so this helper wraps the test's flat list (always prepended with
    CAP_IDENTITY) in a single synthetic installed-cartridge.

    Each call gets a unique ``id`` so aggregate-capability tests that
    register multiple slaves see them as distinct installed cartridges
    (the production dedup is by ``(id, version)``).
    """
    all_caps = [CAP_IDENTITY, *caps]
    group_caps = [
        {"urn": urn, "title": "test", "aliases": ["test"], "args": []}
        for urn in all_caps
    ]
    cartridge_id = f"test-cartridge-{next(_make_manifest_counter)}"
    return {
        "discovered": True, "installed_cartridges": [
            {
                "registry_url": None,
                "channel": "release",
                "id": cartridge_id,
                "version": "0.0.0",
                "sha256": "0" * 64,
                # v4: an advertised installed cartridge always carries its
                # runtime stats — the switch resolves admission capacities
                # from the pool map.
                "runtime_stats": {"running": True, "pools": _test_pool_states_json(all_caps)},
                "cap_groups": [
                    {
                        "name": "test",
                        "caps": group_caps,
                        "adapter_urns": [],
                    },
                ],
            }
        ]
    }


def expect_policy(reader: FrameReader) -> None:
    """Read the frame a switch sends right after a master's first RelayNotify:
    its policy (12.2 §Policy)."""
    policy = reader.read()
    assert policy is not None and policy.frame_type == FrameType.POLICY, "the frame after RelayNotify must be the switch's policy"


def _joined(pairs, policy, **clock) -> RelaySwitch:
    """A switch whose every host is ready: joining itself waits for no answer."""
    switch = RelaySwitch(pairs, policy, **clock)
    for idx in range(len(pairs)):
        _await_ready(switch, idx)
    return switch


def _joins(switch: RelaySwitch, pair: SocketPair) -> int:
    """``add_master``, waiting until the host is ready."""
    idx = switch.add_master(pair)
    _await_ready(switch, idx)
    return idx


def _waiting_reason(switch: RelaySwitch, idx: int):
    """Why a host is not ready; ``None`` when it is."""
    with switch._lock:
        return switch._masters[idx].waiting_reason()


def _eventually(holds, what="it never came to hold", within=5.0):
    deadline = time.monotonic() + within
    while not holds():
        assert time.monotonic() < deadline, what() if callable(what) else what
        time.sleep(0.002)


def _await_ready(switch: RelaySwitch, idx: int) -> None:
    _eventually(lambda: _waiting_reason(switch, idx) is None, lambda: f"host {idx} is not ready: {_waiting_reason(switch, idx)}")


def complete_identity_verification(reader: FrameReader, writer: FrameWriter) -> None:
    expect_policy(reader)
    req = reader.read()
    assert req is not None
    assert req.frame_type == FrameType.REQ
    assert req.cap == CAP_IDENTITY
    assert req.meta is not None and TARGET_CARTRIDGE_META in req.meta, (
        "the identity probe is addressed to one of the master's cartridges"
    )

    stream_start = reader.read()
    chunk = reader.read()
    stream_end = reader.read()
    end = reader.read()

    assert stream_start is not None and stream_start.frame_type == FrameType.STREAM_START
    assert chunk is not None and chunk.frame_type == FrameType.CHUNK
    assert stream_end is not None and stream_end.frame_type == FrameType.STREAM_END
    assert end is not None and end.frame_type == FrameType.END

    response_stream_id = stream_start.stream_id or "identity-verify"
    payload = chunk.payload or b""
    for frame in (
        Frame.stream_start(req.id, response_stream_id, "media:"),
        Frame.chunk(req.id, response_stream_id, 0, payload, 0, compute_checksum(payload)),
        Frame.stream_end(req.id, response_stream_id, 1),
        Frame.end(req.id, None),
    ):
        frame.routing_id = req.routing_id
        writer.write(frame)


_build_switch_counter = itertools.count(1)


def _build_switch_with_n_masters(n: int) -> RelaySwitch:
    """Build a RelaySwitch over ``n`` connected masters, each ready.

    Each master sends a RelayNotify and answers the switch's question.
    """
    pairs = []
    dones = []
    batch = next(_build_switch_counter)
    for i in range(n):
        engine_read, slave_write = socket.socketpair()
        slave_read, engine_write = socket.socketpair()
        done = threading.Event()
        dones.append(done)

        caps = (f'cap:in="media:t{i}";noop;out="media:t{i}"',)

        def slave_thread(sr=slave_read, sw=slave_write, dn=done, cps=caps):
            reader = FrameReader(sr.makefile("rb"))
            writer = FrameWriter(sw.makefile("wb"))
            send_notify(writer, make_manifest(*cps), Limits.default())
            dn.set()
            complete_identity_verification(reader, writer)
            # A host that has answered stays connected.
            while reader.read() is not None:
                pass

        threading.Thread(target=slave_thread, daemon=True).start()
        pairs.append(SocketPair(
            id=f"ready-master-b{batch}-{i}",
            read=engine_read.makefile("rb"),
            write=engine_write.makefile("wb"),
        ))

    for done in dones:
        done.wait(timeout=2)

    return _joined(pairs, _FULL_POLICY)


# TEST7199: Every RelayNotify carries all four limits as positive integers: a master whose first RelayNotify says max_chunk 0 is not taken (the switch fails naming max_chunk), and a later RelayNotify missing initial_credit is a protocol error naming it, leaving the limits the master last announced.
def test_7199_relay_notify_limits_required_every_time():
    def notify_with(change):
        limits = Limits.default()
        frame = Frame.relay_notify(
            json.dumps({"discovered": True, "installed_cartridges": []}).encode(),
            limits.max_frame,
            limits.max_chunk,
            limits.max_reorder_buffer,
            limits.initial_credit,
        )
        change(frame.meta)
        return frame

    engine_read, slave_write = socket.socketpair()
    slave_read, engine_write = socket.socketpair()

    def broken_first():
        writer = FrameWriter(slave_write.makefile('wb'))
        writer.write(notify_with(lambda m: m.__setitem__("max_chunk", 0)))

    threading.Thread(target=broken_first, daemon=True).start()
    with pytest.raises(ProtocolError, match="max_chunk"):
        RelaySwitch([SocketPair(id="m0", read=engine_read.makefile('rb'), write=engine_write.makefile('wb'))], _FULL_POLICY)

    engine_read, slave_write = socket.socketpair()
    slave_read, engine_write = socket.socketpair()
    sent, joined, mended = threading.Event(), threading.Event(), threading.Event()

    def broken_update():
        reader = FrameReader(slave_read.makefile('rb'))
        writer = FrameWriter(slave_write.makefile('wb'))
        writer.write(notify_with(lambda m: None))
        expect_policy(reader)
        joined.wait(timeout=5)
        writer.write(notify_with(lambda m: m.pop("initial_credit")))
        sent.set()
        mended.wait(timeout=5)
        writer.write(notify_with(lambda m: None))

    threading.Thread(target=broken_update, daemon=True).start()
    switch = _joined([SocketPair(id="m0", read=engine_read.makefile('rb'), write=engine_write.makefile('wb'))], _FULL_POLICY)
    announced = switch.limits()
    joined.set()
    assert sent.wait(timeout=5)
    _eventually(lambda: "initial_credit" in (_waiting_reason(switch, 0) or ""), "its host is not ready until it announces again")
    kept = switch.limits()
    assert (kept.max_frame, kept.max_chunk, kept.initial_credit) == (
        announced.max_frame, announced.max_chunk, announced.initial_credit
    ), "the limits last announced are kept"
    mended.set()
    _await_ready(switch, 0)


# TEST7420: one master holding two distinct cartridges that serve one cap:
# each call is addressed to the cartridge the switch chooses (the first
# attached, of equals), and admitted against that cartridge's pools: with its
# `all` pool of one held, a second call waits, though the other cartridge's
# pools are free, and reaches no cartridge.
def test_7420_two_cartridges_on_one_master_serve_one_cap_and_each_call_is_addressed_and_admitted_on_the_chosen_one():
    import queue as _queue

    served = 'cap:in="media:void";stamp;out="media:void"'

    def cartridge(cartridge_id, sha, all_capacity):
        pools = _test_pool_states_json([CAP_IDENTITY, served])
        pools["all"] = {"declared": all_capacity, "configured": all_capacity, "active": 0, "queued": 0}
        return {
            "registry_url": None,
            "channel": "release",
            "id": cartridge_id,
            "version": "1.0.0",
            "sha256": sha,
            "runtime_stats": {"running": True, "pools": pools},
            "cap_groups": [{
                "name": "stamp",
                "caps": [
                    {"urn": CAP_IDENTITY, "title": "identity", "aliases": ["identity"], "args": []},
                    {"urn": served, "title": "stamp", "aliases": ["stamp"], "args": []},
                ],
                "adapter_urns": [],
            }],
        }

    first_sha = "a" * 64
    roster = {"discovered": True, "installed_cartridges": [
        cartridge("stamper-a", first_sha, 1),
        cartridge("stamper-b", "b" * 64, 8),
    ]}

    engine_read, slave_write = socket.socketpair()
    slave_read, engine_write = socket.socketpair()
    reqs: "_queue.Queue[Frame]" = _queue.Queue()

    def slave_thread():
        reader = FrameReader(slave_read.makefile('rb'))
        writer = FrameWriter(slave_write.makefile('wb'))
        send_notify(writer, roster, Limits.default())
        complete_identity_verification(reader, writer)
        while True:
            try:
                frame = reader.read()
            except Exception:
                return
            if frame is None:
                return
            if frame.frame_type == FrameType.REQ:
                reqs.put(frame)

    threading.Thread(target=slave_thread, daemon=True).start()

    switch = _joined([SocketPair(id="host", read=engine_read.makefile('rb'), write=engine_write.makefile('wb'))], _FULL_POLICY)

    switch.send_to_master(Frame.req(MessageId.new_uuid(), served, b"", "application/cbor"))
    first = reqs.get(timeout=5)
    target, named = take_target_cartridge(first)
    assert named, "the switch names the cartridge the call is addressed to"
    assert target == CartridgeAddress(None, CartridgeChannel.RELEASE, "stamper-a", "1.0.0", first_sha), (
        f"the call is addressed to the first attached cartridge, got {target}"
    )

    second_done = threading.Event()
    second_error = []

    def second_call():
        try:
            switch.send_to_master(Frame.req(MessageId.new_uuid(), served, b"", "application/cbor"))
        except Exception as e:
            second_error.append(e)
        second_done.set()

    threading.Thread(target=second_call, daemon=True).start()
    assert not second_done.wait(timeout=0.2), (
        "the second call must wait for the chosen cartridge's one permit, though the other "
        f"cartridge is free; it returned {second_error}"
    )
    assert reqs.empty(), "no second call reaches the master while the chosen cartridge's permit is held"


def _own_cap(cartridge_id):
    return f'cap:in="media:void";test-{cartridge_id};out="media:void"'


ECHO, SILENT = "echo", "silent"


class _ScriptedHost:
    """A connected host a test plays, holding the cartridges ``ids``, in this
    attach order, each serving identity and a cap of its own name. ``answers``
    says how it answers a question put through each: an echo, silence, or an ERR
    of that code. It attaches every one as it joins (``joins_with``), or nothing
    until :meth:`announce`; ``first`` is announced in place of either, as it is.
    ``asked`` gives the cartridges asked, in order."""

    def __init__(self, ids, answers, joins_with, slot="host", first=None):
        engine_read, self._write = socket.socketpair()
        self._read, engine_write = socket.socketpair()
        self.pair = SocketPair(id=slot, read=engine_read.makefile("rb"), write=engine_write.makefile("wb"))
        self._kept = (engine_read, engine_write)
        self.asked = queue.Queue()
        #: Each frame of a request the host was sent: its request, its type and
        #: its number.
        self.numbered = queue.Queue()
        #: Called with a cartridge's id before the question put through it is
        #: answered: what the host announces first.
        self.says_first = lambda cartridge_id: None
        self._lock = threading.Lock()
        self._hung_up = False
        self._writer = FrameWriter(self._write.makefile("wb"))
        self.rows = []
        for number, cartridge_id in enumerate(ids):
            caps = [CAP_IDENTITY, _own_cap(cartridge_id)]
            self.rows.append({
                "registry_url": None,
                "channel": "release",
                "id": cartridge_id,
                "version": "1.0.0",
                "sha256": f"{number:064x}",
                "runtime_stats": {"running": True, "pools": _test_pool_states_json(caps)},
                "cap_groups": [{"name": "test", "adapter_urns": [], "caps": [
                    {"urn": urn, "title": "test", "aliases": ["test"], "args": []} for urn in caps
                ]}],
            })
        if first is None:
            self.announce(self.rows if joins_with else [])
        else:
            send_notify(self._writer, first, Limits.default())
        threading.Thread(target=self._play, args=(answers,), daemon=True).start()

    def _play(self, answers):
        reader = FrameReader(self._read.makefile("rb"))
        call, nonce = None, bytearray()
        while (frame := reader.read()) is not None:
            if frame.is_flow_frame():
                self.numbered.put((frame.id, frame.frame_type, frame.seq))
            if frame.frame_type == FrameType.REQ:
                call, nonce = frame, bytearray()
            elif frame.frame_type == FrameType.CHUNK:
                nonce.extend(frame.payload)
            elif frame.frame_type == FrameType.END:
                cartridge_id = CartridgeAddress.from_meta(call.meta[TARGET_CARTRIDGE_META]).id
                self.asked.put(cartridge_id)
                self.says_first(cartridge_id)
                self.answer(call, bytes(nonce), answers[cartridge_id], f"{cartridge_id} is broken")

    def answer(self, call, nonce, how, why):
        if how == SILENT:
            return
        if how == ECHO:
            frames = [
                Frame.stream_start(call.id, "echo", "media:"),
                Frame.chunk(call.id, "echo", 0, nonce, 0, compute_checksum(nonce)),
                Frame.stream_end(call.id, "echo", 1),
                Frame.end(call.id, None),
            ]
        else:
            frames = [Frame.err(call.id, how, AttributionClass.ENVIRONMENT, why)]
        with self._lock:
            for frame in frames:
                frame.routing_id = call.routing_id
                try:
                    self._writer.write(frame)
                except CborError:
                    if not self._hung_up:
                        raise
                    return

    def announce(self, rows, **payload):
        with self._lock:
            send_notify(self._writer, {"discovered": True, "installed_cartridges": rows, **payload}, Limits.default())

    def hang_up(self):
        """Close the host's end of its connection: what it was still to say is
        said to nobody."""
        self._hung_up = True
        for sock in (self._write, self._read):
            sock.shutdown(socket.SHUT_RDWR)

    def refused(self, cartridge_id, why):
        """The cartridge as the host announces it once it refuses it."""
        [row] = [dict(row) for row in self.rows if row["id"] == cartridge_id]
        del row["cap_groups"]
        row["declared_caps"] = [CAP_IDENTITY, _own_cap(cartridge_id)]
        row["attachment_error"] = {"kind": "identity_rejected", "message": why, "detected_at_unix_seconds": 7}
        return row


#: A clock on which a test sees what takes a person's host seconds.
QUICK = HostClock(ask_next=0.15, silence=5.0)


def _switch_with_a_host(clock=HostClock()):
    """A switch is made with a host; this one runs, and is not what is tested."""
    base = _ScriptedHost(["base"], {"base": ECHO}, joins_with=True, slot="base")
    switch = _joined([base.pair], _FULL_POLICY, clock=clock)
    switch.test_base = base
    return switch


def _serves(switch, cartridge_id) -> bool:
    return _master_for(switch, _own_cap(cartridge_id)) is not None


def _record_of(switch, cartridge_id):
    [record] = [row for row in switch.installed_cartridges() if row.id == cartridge_id]
    return record


# TEST25061: a host whose first cartridge it refuses serves the others. The host
# says what it refuses, and why, before it answers the question; that answer
# proves the host, and the refused one's record stands as the host gave it: the
# switch writes nothing of its own.
def test_25061_a_host_that_refuses_the_cartridge_asked_serves_the_others():
    host = _ScriptedHost(["one", "two"], {"one": "CARTRIDGE_REFUSED", "two": SILENT}, joins_with=False)

    def says_first(cartridge_id):
        if cartridge_id == "one":
            host.announce([host.refused("one", "it is broken"), host.rows[1]])

    host.says_first = says_first
    switch = _switch_with_a_host()
    idx = switch.add_master(host.pair)
    host.announce(host.rows)
    assert host.asked.get(timeout=5) == "one", "the first attached one is asked"

    _eventually(lambda: _serves(switch, "two"), "a refusal of one cartridge is the host's answer")
    assert not _serves(switch, "one")
    assert _record_of(switch, "one").attachment_error == CartridgeAttachmentError(
        kind=CartridgeAttachmentErrorKind.IDENTITY_REJECTED, message="it is broken", detected_at_unix_seconds=7
    )
    assert len(_record_of(switch, "one").declared_caps) == 2
    assert _serves(switch, "two")
    assert _waiting_reason(switch, idx) is None


# TEST25062: what a host attaches after it joined with nothing is asked and
# routed, and its last announcement is what is so: a cartridge it refused once,
# as it was asked too, is routed as soon as it attaches it again.
def test_25062_the_last_announcement_of_a_running_host_is_what_is_routed():
    host = _ScriptedHost(["one", "two"], {"one": "CARTRIDGE_UNAVAILABLE", "two": ECHO}, joins_with=False)
    switch = _switch_with_a_host()
    idx = _joins(switch, host.pair)
    assert idx == 1, "beside the host the switch was made with"
    assert host.asked.empty(), "a host with nothing attached is ready and is asked nothing"

    host.announce(host.rows)
    _eventually(lambda: _serves(switch, "one") and _serves(switch, "two"))
    host.announce([host.refused("one", "it is broken"), host.rows[1]])
    _eventually(lambda: not _serves(switch, "one"))
    assert _serves(switch, "two")
    host.announce(host.rows)
    _eventually(lambda: _serves(switch, "one"), "a refusal does not outlast the host's word")
    assert host.asked.qsize() == 1, "a host that has answered is not asked again"



# TEST7424: a host is asked by its attached cartridges in turn. One that is
# silent holds nothing up past the interval: the next is asked as well, and what
# it answers makes the host ready.
def test_7424_a_host_is_asked_by_its_attached_cartridges_in_turn():
    host = _ScriptedHost(["hangs", "runs", "last"], {"hangs": SILENT, "runs": ECHO, "last": ECHO}, joins_with=True)
    switch = _switch_with_a_host(QUICK)
    idx = switch.add_master(host.pair)  # joining waits for no answer
    assert host.asked.get(timeout=5) == "hangs"
    assert "has not answered yet" in _waiting_reason(switch, idx)
    assert host.asked.get(timeout=5) == "runs"
    _eventually(lambda: _serves(switch, "last"))
    time.sleep(2 * QUICK.ask_next)
    assert host.asked.empty(), "a host that has answered is asked no more"



# TEST25150: a host whose every cartridge answers with an error that is not its
# host's refusal of it is not ready, and says why for each; asked again later, it
# is ready as soon as one answers.
def test_25150_a_host_that_gives_no_answer_is_not_ready_says_why_and_is_asked_again():
    host = _ScriptedHost(["one", "two"], {"one": "PROTOCOL_VIOLATION", "two": "CARTRIDGE_NOT_FOUND"}, joins_with=True)
    switch = _switch_with_a_host(QUICK)
    idx = switch.add_master(host.pair)
    assert host.asked.get(timeout=5) == "one"
    assert host.asked.get(timeout=5) == "two", "the next is asked at once when one gave no answer"

    def says_why():
        why = _waiting_reason(switch, idx) or ""
        return (
            "[PROTOCOL_VIOLATION] one is broken" in why
            and "[CARTRIDGE_NOT_FOUND] two is broken" in why
            and "has not answered yet" not in why
        )

    _eventually(says_why, lambda: f"every reason is said: {_waiting_reason(switch, idx)}")
    assert not _serves(switch, "one")
    assert _record_of(switch, "one").attachment_error is None, "the cartridge's record is its host's"
    assert host.asked.get(timeout=5) == "one", "the questions begin again"


# TEST25151: an answer that comes after the next was asked as well still counts.
def test_25151_a_late_echo_counts():
    host = _ScriptedHost(["slow", "hangs"], {"slow": SILENT, "hangs": SILENT}, joins_with=True)
    switch = _switch_with_a_host(QUICK)
    idx = switch.add_master(host.pair)
    assert host.asked.get(timeout=5) == "slow"
    with switch._lock:
        [question] = [q for q in switch._masters[idx].host.questions.values() if q.cartridge.id == "slow"]
    assert host.asked.get(timeout=5) == "hangs"

    xid, rid = question.key
    call = Frame.req(rid, CAP_IDENTITY, b"", "application/cbor")
    call.routing_id = xid
    host.answer(call, identity_probe_frames(rid, xid)[2].payload, ECHO, "")
    _await_ready(switch, idx)
    assert _serves(switch, "hangs")


# TEST25152: an announcement that cannot be read makes its host not ready, with
# why, whether it is the first on the connection or a later one, and the next
# that can be read makes it what it says.
def test_25152_a_malformed_announcement_holds_until_a_well_formed_one():
    host = _ScriptedHost(["one"], {"one": ECHO}, joins_with=False)
    switch = _switch_with_a_host(QUICK)
    idx = _joins(switch, host.pair)
    host.announce(host.rows)
    _eventually(lambda: _serves(switch, "one"))

    for malformed, why in (
        ({**host.refused("one", "why"), "cap_groups": []}, "carries both `attachment_error` and `cap_groups`"),
        ({**host.rows[0], "declared_caps": []}, "is attached and carries `declared_caps`"),
        ({**host.rows[0], "lifecycle": "operational"}, "carries a `lifecycle`"),
    ):
        host.announce([malformed])
        _eventually(lambda: not _serves(switch, "one"))
        assert why in _waiting_reason(switch, idx)
        assert _record_of(switch, "one").attachment_error is None, "the inventory keeps what was last said"
        host.announce(host.rows)
        _eventually(lambda: _serves(switch, "one"))

    # The first one on a connection: the host joins, not ready.
    unreadable = _ScriptedHost([], {}, joins_with=False, slot="unreadable", first={"installed_cartridges": []})
    idx = switch.add_master(unreadable.pair)
    assert "discovered" in _waiting_reason(switch, idx)
    unreadable.announce([])
    _await_ready(switch, idx)


# TEST426: Single master REQ/response routing
def test_426_single_master_req_response():
    """Verify basic single-master request/response flow"""
    # Create socket pair for master
    engine_read, slave_write = socket.socketpair()
    slave_read, engine_write = socket.socketpair()

    done = threading.Event()

    # Spawn mock slave that sends RelayNotify then echoes frames
    def slave_thread():
        reader = FrameReader(slave_read.makefile('rb'))
        writer = FrameWriter(slave_write.makefile('wb'))

        manifest = make_manifest(CAP_GENERIC)
        send_notify(writer, manifest, Limits.default())
        done.set()
        complete_identity_verification(reader, writer)

        # Read one REQ and send response. A real host echoes the incoming
        # REQ's routing_id (XID) on every response frame — the switch's
        # unified request table routes replies by that XID, matching real
        # cartridge_runtime.py behavior.
        frame = reader.read()
        if frame and frame.frame_type == FrameType.REQ:
            response = Frame.end(frame.id, bytes([42]))
            response.routing_id = frame.routing_id
            writer.write(response)

    threading.Thread(target=slave_thread, daemon=True).start()

    # Wait for RelayNotify
    done.wait(timeout=2)

    # Create RelaySwitch
    switch = _joined([SocketPair(id="test-master-0", read=engine_read.makefile('rb'), write=engine_write.makefile('wb'))], _FULL_POLICY)

    # Send REQ
    req = Frame.req(
        MessageId(1),
        CAP_GENERIC,
        bytes([1, 2, 3]),
        "text/plain"
    )
    switch.send_to_master(req)

    # Read response
    response = switch.read_from_masters()
    assert response is not None
    assert response.frame_type == FrameType.END
    assert response.id.to_string() == MessageId(1).to_string()
    assert response.payload == bytes([42])


# TEST427: Multi-master cap routing
def test_427_multi_master_cap_routing():
    """Verify routing to correct master based on cap URN"""
    # Create two masters with different caps
    engine_read1, slave_write1 = socket.socketpair()
    slave_read1, engine_write1 = socket.socketpair()
    engine_read2, slave_write2 = socket.socketpair()
    slave_read2, engine_write2 = socket.socketpair()

    done1 = threading.Event()
    done2 = threading.Event()

    # Spawn slave 1 (echo cap)
    def slave1_thread():
        reader = FrameReader(slave_read1.makefile('rb'))
        writer = FrameWriter(slave_write1.makefile('wb'))

        manifest = make_manifest(CAP_GENERIC)
        send_notify(writer, manifest, Limits.default())
        done1.set()
        complete_identity_verification(reader, writer)

        while True:
            frame = reader.read()
            if not frame:
                break
            if frame.frame_type == FrameType.REQ:
                response = Frame.end(frame.id, bytes([1]))
                response.routing_id = frame.routing_id
                writer.write(response)

    # Spawn slave 2 (double cap)
    def slave2_thread():
        reader = FrameReader(slave_read2.makefile('rb'))
        writer = FrameWriter(slave_write2.makefile('wb'))

        manifest = make_manifest('cap:in="media:void";double;out="media:void"')
        send_notify(writer, manifest, Limits.default())
        done2.set()
        complete_identity_verification(reader, writer)

        while True:
            frame = reader.read()
            if not frame:
                break
            if frame.frame_type == FrameType.REQ:
                response = Frame.end(frame.id, bytes([2]))
                response.routing_id = frame.routing_id
                writer.write(response)

    threading.Thread(target=slave1_thread, daemon=True).start()
    threading.Thread(target=slave2_thread, daemon=True).start()

    done1.wait(timeout=2)
    done2.wait(timeout=2)

    switch = _joined([
        SocketPair(id="test-master-1", read=engine_read1.makefile('rb'), write=engine_write1.makefile('wb')),
        SocketPair(id="test-master-2", read=engine_read2.makefile('rb'), write=engine_write2.makefile('wb')),
    ], _FULL_POLICY)

    # Send REQ for echo cap → routes to master 1
    req1 = Frame.req(
        MessageId(1),
        CAP_GENERIC,
        bytes(),
        "text/plain"
    )
    switch.send_to_master(req1)

    resp1 = switch.read_from_masters()
    assert resp1.payload == bytes([1])

    # Send REQ for double cap → routes to master 2
    req2 = Frame.req(
        MessageId(2),
        'cap:in="media:void";double;out="media:void"',
        bytes(),
        "text/plain"
    )
    switch.send_to_master(req2)

    resp2 = switch.read_from_masters()
    assert resp2.payload == bytes([2])


# TEST7193: A peer request takes no router admission permit. With the serving cartridge's `all` pool at capacity one and that one permit held by an engine call, a peer REQ for the same cap from another master's cartridge still reaches the serving master at once, while a second engine call stays queued.
def test_7193_peer_request_takes_no_admission_permit():
    from capdag.urn.cap_urn import CapUrn

    served = 'cap:in="media:void";test;out="media:void"'
    engine_read0, slave_write0 = socket.socketpair()
    slave_read0, engine_write0 = socket.socketpair()
    engine_read1, slave_write1 = socket.socketpair()
    slave_read1, engine_write1 = socket.socketpair()
    engine_seen = threading.Event()
    peer_seen = []
    peer_arrived = threading.Event()
    send_peer = threading.Event()

    def server_thread():
        reader = FrameReader(slave_read0.makefile("rb"))
        writer = FrameWriter(slave_write0.makefile("wb"))
        capacity_one = make_manifest(served)
        capacity_one["installed_cartridges"][0]["runtime_stats"]["pools"]["all"] = {
            "declared": 1, "configured": 1, "active": 0, "queued": 0,
        }
        send_notify(writer, capacity_one, Limits.default())
        complete_identity_verification(reader, writer)
        reqs = 0
        while True:
            frame = reader.read()
            if frame is None:
                return
            if frame.frame_type != FrameType.REQ:
                continue
            reqs += 1
            if reqs == 1:
                engine_seen.set()
            elif reqs == 2:
                peer_seen.append(frame)
                peer_arrived.set()

    def caller_thread():
        reader = FrameReader(slave_read1.makefile("rb"))
        writer = FrameWriter(slave_write1.makefile("wb"))
        send_notify(writer, make_manifest(), Limits.default())
        complete_identity_verification(reader, writer)
        send_peer.wait()
        writer.write(Frame.req(MessageId.new_uuid(), served, b"", "application/cbor"))

    threading.Thread(target=server_thread, daemon=True).start()
    threading.Thread(target=caller_thread, daemon=True).start()

    switch = _joined([
        SocketPair(id="server", read=engine_read0.makefile("rb"), write=engine_write0.makefile("wb")),
        SocketPair(id="caller", read=engine_read1.makefile("rb"), write=engine_write1.makefile("wb")),
    ], _FULL_POLICY)
    # The switch routes a peer REQ as it reads the masters.
    switch.start_background_pump()

    switch.send_to_master(Frame.req(MessageId.new_uuid(), served, b"", "application/cbor"))
    assert engine_seen.wait(timeout=5), "the first engine call reaches the serving master"
    second_done = threading.Event()

    def second_call():
        switch.send_to_master(Frame.req(MessageId.new_uuid(), served, b"", "application/cbor"))
        second_done.set()

    threading.Thread(target=second_call, daemon=True).start()
    assert not second_done.wait(timeout=0.2), "the second engine call waits for the one permit"

    send_peer.set()
    assert peer_arrived.wait(timeout=2), "a peer request must not wait for an admission permit"
    assert CapUrn.from_string(peer_seen[0].cap).is_equivalent(CapUrn.from_string(served)), (
        f"the peer REQ names the served cap: {peer_seen[0].cap}"
    )
    assert not second_done.is_set(), "the second engine call is still queued"


# TEST428: Unknown cap returns error
def test_428_unknown_cap_returns_error():
    """Verify NoHandlerError for unknown cap"""
    engine_read, slave_write = socket.socketpair()
    slave_read, engine_write = socket.socketpair()

    done = threading.Event()

    def slave_thread():
        reader = FrameReader(slave_read.makefile('rb'))
        writer = FrameWriter(slave_write.makefile('wb'))

        manifest = make_manifest(CAP_GENERIC)
        send_notify(writer, manifest, Limits.default())
        done.set()
        complete_identity_verification(reader, writer)

    threading.Thread(target=slave_thread, daemon=True).start()

    done.wait(timeout=2)

    switch = _joined([SocketPair(id="test-master-3", read=engine_read.makefile('rb'), write=engine_write.makefile('wb'))], _FULL_POLICY)

    # Send REQ for unknown cap
    req = Frame.req(
        MessageId(1),
        'cap:in="media:void";unknown;out="media:void"',
        bytes(),
        "text/plain"
    )

    with pytest.raises(NoHandlerError):
        switch.send_to_master(req)


# TEST429: Cap routing logic (find_master_for_cap)
def test_429_find_master_for_cap():
    """Verify find_master_for_cap logic with exact and URN matching"""
    # Create two masters with different caps
    engine_read1, slave_write1 = socket.socketpair()
    slave_read1, engine_write1 = socket.socketpair()
    engine_read2, slave_write2 = socket.socketpair()
    slave_read2, engine_write2 = socket.socketpair()

    done1 = threading.Event()
    done2 = threading.Event()

    def slave1_thread():
        reader = FrameReader(slave_read1.makefile('rb'))
        writer = FrameWriter(slave_write1.makefile('wb'))
        manifest = make_manifest(CAP_GENERIC)
        send_notify(writer, manifest, Limits.default())
        done1.set()
        complete_identity_verification(reader, writer)

    def slave2_thread():
        reader = FrameReader(slave_read2.makefile('rb'))
        writer = FrameWriter(slave_write2.makefile('wb'))
        manifest = make_manifest('cap:in="media:void";double;out="media:void"')
        send_notify(writer, manifest, Limits.default())
        done2.set()
        complete_identity_verification(reader, writer)

    threading.Thread(target=slave1_thread, daemon=True).start()
    threading.Thread(target=slave2_thread, daemon=True).start()

    done1.wait(timeout=2)
    done2.wait(timeout=2)

    switch = _joined([
        SocketPair(id="test-master-4", read=engine_read1.makefile('rb'), write=engine_write1.makefile('wb')),
        SocketPair(id="test-master-5", read=engine_read2.makefile('rb'), write=engine_write2.makefile('wb')),
    ], _FULL_POLICY)

    # Verify routing
    assert _master_for(switch, CAP_GENERIC) == 0
    assert _master_for(switch, 'cap:in="media:void";double;out="media:void"') == 1
    assert _master_for(switch, 'cap:in="media:void";unknown;out="media:void"') is None

    # Verify aggregate capabilities. The wire payload carries caps
    # inside `installed_cartridges[*].cap_groups[*].caps`; flatten the
    # union across all masters and assert against the canonical URN
    # strings.
    payload = json.loads(switch.capabilities())
    cap_list = []
    for ic in payload.get("installed_cartridges", []):
        for group in ic.get("cap_groups", []):
            for cap in group.get("caps", []):
                cap_list.append(cap["urn"])
    # Each slave contributes its own cap; identity (`cap:`) is
    # included once per slave under canonical normalization, so the
    # flat union is 2 (one identity + one specific cap each).
    assert CAP_IDENTITY in cap_list
    assert "cap:double;in=media:void;out=media:void" in cap_list


# TEST437: find_master_for_cap with preferred_cap routes to generic handler With is_dispatchable semantics: - Generic candidate (in=media:) CAN dispatch specific request (in="media:document;ext=pdf") because media: (wildcard) accepts any input type - Preference routes to preferred among dispatchable candidates
def test_437_preferred_cap_routes_to_generic():
    engine_read1, slave_write1 = socket.socketpair()
    slave_read1, engine_write1 = socket.socketpair()
    engine_read2, slave_write2 = socket.socketpair()
    slave_read2, engine_write2 = socket.socketpair()

    done1 = threading.Event()
    done2 = threading.Event()

    def slave1_thread():
        reader = FrameReader(slave_read1.makefile('rb'))
        writer = FrameWriter(slave_write1.makefile('wb'))
        send_notify(writer, make_manifest(CAP_GENERIC), Limits.default())
        done1.set()
        complete_identity_verification(reader, writer)

    def slave2_thread():
        reader = FrameReader(slave_read2.makefile('rb'))
        writer = FrameWriter(slave_write2.makefile('wb'))
        send_notify(writer, make_manifest('cap:in=\"media:document;ext=pdf\";out=media:'), Limits.default())
        done2.set()
        complete_identity_verification(reader, writer)

    threading.Thread(target=slave1_thread, daemon=True).start()
    threading.Thread(target=slave2_thread, daemon=True).start()
    done1.wait(timeout=2)
    done2.wait(timeout=2)

    switch = _joined([
        SocketPair(id="test-master-6", read=engine_read1.makefile('rb'), write=engine_write1.makefile('wb')),
        SocketPair(id="test-master-7", read=engine_read2.makefile('rb'), write=engine_write2.makefile('wb')),
    ], _FULL_POLICY)

    assert _master_for(switch, 
        'cap:in=\"media:document;ext=pdf\";out=media:',
        preferred_cap=CAP_GENERIC,
    ) == 0


# TEST7431: the router chooses by the proved rule, on parsed caps: of two masters whose caps tie, the first registered, every time; a request whose cap is no cap URN, and one whose preferred cap is none, is a malformed request, never one nothing serves; and a master that advertises a cap that is no cap URN is routed to no more, marked unhealthy, its error naming the cap.
def test_7431_the_router_routes_parsed_caps_by_the_proved_choice():
    shared = 'cap:in="media:void";shared;out="media:void"'
    malformed_now = threading.Event()
    sockets = []
    ready = []

    def host(read_sock, write_sock, done, sends_malformed):
        reader = FrameReader(read_sock.makefile('rb'))
        writer = FrameWriter(write_sock.makefile('wb'))
        send_notify(writer, make_manifest(shared), Limits.default())
        done.set()
        complete_identity_verification(reader, writer)
        if sends_malformed:
            malformed_now.wait(timeout=5)
            # A cartridge whose cap group advertises a cap that is no cap URN.
            malformed = make_manifest(shared)
            malformed["installed_cartridges"][0]["cap_groups"][0]["caps"].append(
                {"urn": "not-a-cap", "title": "test", "aliases": ["test"], "args": []}
            )
            send_notify(writer, malformed, Limits.default())
        while reader.read() is not None:  # a host that has answered stays connected
            pass

    for index in range(2):
        engine_read, slave_write = socket.socketpair()
        slave_read, engine_write = socket.socketpair()
        done = threading.Event()
        threading.Thread(target=host, args=(slave_read, slave_write, done, index == 0), daemon=True).start()
        sockets.append((engine_read, engine_write))
        ready.append(done)
    for done in ready:
        done.wait(timeout=2)
    switch = _joined([
        SocketPair(id=f"test-master-7431-{index}", read=read.makefile('rb'), write=write.makefile('wb'))
        for index, (read, write) in enumerate(sockets)
    ], _FULL_POLICY)

    for _ in range(16):
        assert _master_for(switch, shared) == 0, "of caps that tie, the first registered is chosen, every time"

    with pytest.raises(InvalidRequestError, match=r"^'not-a-cap' is no cap URN: "):
        switch.admission_capacity_for_cap("not-a-cap")
    with pytest.raises(InvalidRequestError, match=r"^the preferred cap 'not-a-cap' is no cap URN: "):
        switch._acquire_cap_admission(shared, "not-a-cap")

    malformed_now.set()
    _eventually(lambda: _waiting_reason(switch, 0) is not None, "the host is not ready")
    assert "advertises 'not-a-cap', which is no cap URN" in _waiting_reason(switch, 0)
    assert _master_for(switch, shared) == 1, "the malformed master is routed to no more"


# TEST438: find_master_for_cap with preference falls back to closest-specificity when preferred cap is not in the comparable set
def test_438_preferred_cap_falls_back_when_not_comparable():
    engine_read1, slave_write1 = socket.socketpair()
    slave_read1, engine_write1 = socket.socketpair()
    engine_read2, slave_write2 = socket.socketpair()
    slave_read2, engine_write2 = socket.socketpair()

    done1 = threading.Event()
    done2 = threading.Event()

    def slave1_thread():
        reader = FrameReader(slave_read1.makefile('rb'))
        writer = FrameWriter(slave_write1.makefile('wb'))
        send_notify(writer, make_manifest('cap:in=\"media:text\";out=media:text'), Limits.default())
        done1.set()
        complete_identity_verification(reader, writer)

    def slave2_thread():
        reader = FrameReader(slave_read2.makefile('rb'))
        writer = FrameWriter(slave_write2.makefile('wb'))
        send_notify(writer, make_manifest(CAP_GENERIC), Limits.default())
        done2.set()
        complete_identity_verification(reader, writer)

    threading.Thread(target=slave1_thread, daemon=True).start()
    threading.Thread(target=slave2_thread, daemon=True).start()
    done1.wait(timeout=2)
    done2.wait(timeout=2)

    switch = _joined([
        SocketPair(id="test-master-8", read=engine_read1.makefile('rb'), write=engine_write1.makefile('wb')),
        SocketPair(id="test-master-9", read=engine_read2.makefile('rb'), write=engine_write2.makefile('wb')),
    ], _FULL_POLICY)

    assert _master_for(switch, 
        'cap:in=\"media:text\";out=media:text',
        preferred_cap='cap:in=\"media:document;ext=pdf\";out=\"media:document;ext=pdf\"',
    ) == 0


# TEST439: Generic candidate CAN dispatch specific request (but only matches if no more specific candidate exists) With is_dispatchable: generic candidate (in=media:) CAN handle specific request (in="media:document;ext=pdf") because media: accepts any input type. With preference, can route to generic even when more specific exists.
def test_439_generic_candidate_can_dispatch_specific_request():
    engine_read1, slave_write1 = socket.socketpair()
    slave_read1, engine_write1 = socket.socketpair()
    engine_read2, slave_write2 = socket.socketpair()
    slave_read2, engine_write2 = socket.socketpair()

    done1 = threading.Event()
    done2 = threading.Event()

    def slave1_thread():
        reader = FrameReader(slave_read1.makefile('rb'))
        writer = FrameWriter(slave_write1.makefile('wb'))
        send_notify(writer, make_manifest(CAP_GENERIC), Limits.default())
        done1.set()
        complete_identity_verification(reader, writer)

    def slave2_thread():
        reader = FrameReader(slave_read2.makefile('rb'))
        writer = FrameWriter(slave_write2.makefile('wb'))
        send_notify(writer, make_manifest('cap:in=\"media:document;ext=pdf\";out=media:'), Limits.default())
        done2.set()
        complete_identity_verification(reader, writer)

    threading.Thread(target=slave1_thread, daemon=True).start()
    threading.Thread(target=slave2_thread, daemon=True).start()
    done1.wait(timeout=2)
    done2.wait(timeout=2)

    switch = _joined([
        SocketPair(id="test-master-10", read=engine_read1.makefile('rb'), write=engine_write1.makefile('wb')),
        SocketPair(id="test-master-11", read=engine_read2.makefile('rb'), write=engine_write2.makefile('wb')),
    ], _FULL_POLICY)

    assert _master_for(switch, 'cap:in=\"media:document;ext=pdf\";out=media:') == 1
    assert _master_for(switch, 
        'cap:in=\"media:document;ext=pdf\";out=media:',
        preferred_cap=CAP_GENERIC,
    ) == 0


# TEST430: Tie-breaking (same cap on multiple masters - first match wins, routing is consistent)
def test_430_tie_breaking_same_cap_multiple_masters():
    """Verify consistent routing when multiple masters advertise same cap"""
    # Create two masters with the SAME cap
    engine_read1, slave_write1 = socket.socketpair()
    slave_read1, engine_write1 = socket.socketpair()
    engine_read2, slave_write2 = socket.socketpair()
    slave_read2, engine_write2 = socket.socketpair()

    done1 = threading.Event()
    done2 = threading.Event()

    same_cap = CAP_GENERIC

    # Spawn slave 1
    def slave1_thread():
        reader = FrameReader(slave_read1.makefile('rb'))
        writer = FrameWriter(slave_write1.makefile('wb'))
        manifest = make_manifest(same_cap)
        send_notify(writer, manifest, Limits.default())
        done1.set()
        complete_identity_verification(reader, writer)

        # Echo with marker 1
        while True:
            frame = reader.read()
            if not frame:
                break
            if frame.frame_type == FrameType.REQ:
                response = Frame.end(frame.id, bytes([1]))
                response.routing_id = frame.routing_id
                writer.write(response)

    # Spawn slave 2
    def slave2_thread():
        reader = FrameReader(slave_read2.makefile('rb'))
        writer = FrameWriter(slave_write2.makefile('wb'))
        manifest = make_manifest(same_cap)
        send_notify(writer, manifest, Limits.default())
        done2.set()
        complete_identity_verification(reader, writer)

        # Echo with marker 2 (should never be called if routing is consistent)
        while True:
            frame = reader.read()
            if not frame:
                break
            if frame.frame_type == FrameType.REQ:
                response = Frame.end(frame.id, bytes([2]))
                response.routing_id = frame.routing_id
                writer.write(response)

    threading.Thread(target=slave1_thread, daemon=True).start()
    threading.Thread(target=slave2_thread, daemon=True).start()

    done1.wait(timeout=2)
    done2.wait(timeout=2)

    switch = _joined([
        SocketPair(id="test-master-12", read=engine_read1.makefile('rb'), write=engine_write1.makefile('wb')),
        SocketPair(id="test-master-13", read=engine_read2.makefile('rb'), write=engine_write2.makefile('wb')),
    ], _FULL_POLICY)

    # Send first request - should go to master 0 (first match)
    req1 = Frame.req(MessageId(1), same_cap, bytes(), "text/plain")
    switch.send_to_master(req1)

    resp1 = switch.read_from_masters()
    assert resp1.payload == bytes([1])  # From master 0

    # Send second request - should ALSO go to master 0 (consistent routing)
    req2 = Frame.req(MessageId(2), same_cap, bytes(), "text/plain")
    switch.send_to_master(req2)

    resp2 = switch.read_from_masters()
    assert resp2.payload == bytes([1])  # Also from master 0


# TEST431: Continuation frame routing (CHUNK, END follow REQ)
def test_431_continuation_frame_routing():
    """Verify continuation frames route to same master as REQ"""
    engine_read, slave_write = socket.socketpair()
    slave_read, engine_write = socket.socketpair()

    done = threading.Event()

    def slave_thread():
        reader = FrameReader(slave_read.makefile('rb'))
        writer = FrameWriter(slave_write.makefile('wb'))

        manifest = make_manifest('cap:in="media:void";test;out="media:void"')
        send_notify(writer, manifest, Limits.default())
        done.set()
        complete_identity_verification(reader, writer)

        # Read REQ
        req = reader.read()
        assert req.frame_type == FrameType.REQ

        # Read CHUNK continuation
        chunk = reader.read()
        assert chunk.frame_type == FrameType.CHUNK
        assert chunk.id.to_string() == req.id.to_string()

        # Read END continuation
        end = reader.read()
        assert end.frame_type == FrameType.END
        assert end.id.to_string() == req.id.to_string()

        # Send response
        response = Frame.end(req.id, bytes([42]))
        response.routing_id = req.routing_id
        writer.write(response)

    threading.Thread(target=slave_thread, daemon=True).start()

    done.wait(timeout=2)

    switch = _joined([SocketPair(id="test-master-14", read=engine_read.makefile('rb'), write=engine_write.makefile('wb'))], _FULL_POLICY)

    req_id = MessageId(1)

    # Send REQ
    req = Frame.req(req_id, 'cap:in="media:void";test;out="media:void"', bytes(), "text/plain")
    switch.send_to_master(req)

    # Send CHUNK continuation
    chunk_payload = bytes([1, 2, 3])
    chunk = Frame.chunk(req_id, "stream1", 0, chunk_payload, 0, compute_checksum(chunk_payload))
    switch.send_to_master(chunk)

    # Send END continuation
    end = Frame.end(req_id, None)
    switch.send_to_master(end)

    # Read response
    response = switch.read_from_masters()
    assert response.frame_type == FrameType.END
    assert response.payload == bytes([42])


# TEST432: Empty masters list creates empty switch, add_master works
def test_432_empty_masters_list_error():
    """Verify error when creating RelaySwitch with empty masters list"""
    with pytest.raises(ProtocolError) as exc_info:
        RelaySwitch([], _FULL_POLICY)
    assert "at least one master" in str(exc_info.value)


# TEST433: Capability aggregation deduplicates caps
def test_433_capability_aggregation_deduplicates():
    """Verify aggregate capabilities deduplicate overlapping caps"""
    # Create two masters with overlapping caps
    engine_read1, slave_write1 = socket.socketpair()
    slave_read1, engine_write1 = socket.socketpair()
    engine_read2, slave_write2 = socket.socketpair()
    slave_read2, engine_write2 = socket.socketpair()

    done1 = threading.Event()
    done2 = threading.Event()

    def slave1_thread():
        reader = FrameReader(slave_read1.makefile('rb'))
        writer = FrameWriter(slave_write1.makefile('wb'))
        manifest = make_manifest(
            CAP_GENERIC,
            'cap:in="media:void";double;out="media:void"',
        )
        send_notify(writer, manifest, Limits.default())
        done1.set()
        complete_identity_verification(reader, writer)

    def slave2_thread():
        reader = FrameReader(slave_read2.makefile('rb'))
        writer = FrameWriter(slave_write2.makefile('wb'))
        manifest = make_manifest(
            CAP_GENERIC,
            'cap:in="media:void";triple;out="media:void"',
        )
        send_notify(writer, manifest, Limits.default())
        done2.set()
        complete_identity_verification(reader, writer)

    threading.Thread(target=slave1_thread, daemon=True).start()
    threading.Thread(target=slave2_thread, daemon=True).start()

    done1.wait(timeout=2)
    done2.wait(timeout=2)

    switch = _joined([
        SocketPair(id="test-master-15", read=engine_read1.makefile('rb'), write=engine_write1.makefile('wb')),
        SocketPair(id="test-master-16", read=engine_read2.makefile('rb'), write=engine_write2.makefile('wb')),
    ], _FULL_POLICY)

    payload = json.loads(switch.capabilities())
    # Walk installed_cartridges → cap_groups → caps and dedup by URN.
    cap_set = set()
    for ic in payload.get("installed_cartridges", []):
        for group in ic.get("cap_groups", []):
            for cap in group.get("caps", []):
                cap_set.add(cap["urn"])
    cap_list = sorted(cap_set)

    # Both slaves declare the explicit identity cap, the shared legal
    # generic cap, and a unique double/triple cap. The generic cap
    # remains stable without collapsing to an illegal bare top form.
    # The unique caps are
    # `cap:double;in=media:void;out=media:void` and
    # `cap:triple;in=media:void;out=media:void` (alphabetical tag
    # order). Total: 4 unique URNs.
    assert len(cap_list) == 4
    assert CAP_GENERIC in cap_list
    assert CAP_IDENTITY in cap_list
    assert 'cap:double;in=media:void;out=media:void' in cap_list
    assert 'cap:in=media:void;out=media:void;triple' in cap_list


# TEST434: Limits negotiation takes minimum
def test_434_limits_negotiation_minimum():
    """Verify negotiated limits take minimum across all masters"""
    engine_read1, slave_write1 = socket.socketpair()
    slave_read1, engine_write1 = socket.socketpair()
    engine_read2, slave_write2 = socket.socketpair()
    slave_read2, engine_write2 = socket.socketpair()

    done1 = threading.Event()
    done2 = threading.Event()

    def slave1_thread():
        reader = FrameReader(slave_read1.makefile('rb'))
        writer = FrameWriter(slave_write1.makefile('wb'))
        manifest = make_manifest()
        limits1 = Limits(max_frame=1_000_000, max_chunk=100_000)
        send_notify(writer, manifest, limits1)
        done1.set()
        complete_identity_verification(reader, writer)

    def slave2_thread():
        reader = FrameReader(slave_read2.makefile('rb'))
        writer = FrameWriter(slave_write2.makefile('wb'))
        manifest = make_manifest()
        limits2 = Limits(max_frame=2_000_000, max_chunk=50_000)  # Larger frame, smaller chunk
        send_notify(writer, manifest, limits2)
        done2.set()
        complete_identity_verification(reader, writer)

    threading.Thread(target=slave1_thread, daemon=True).start()
    threading.Thread(target=slave2_thread, daemon=True).start()

    done1.wait(timeout=2)
    done2.wait(timeout=2)

    switch = _joined([
        SocketPair(id="test-master-17", read=engine_read1.makefile('rb'), write=engine_write1.makefile('wb')),
        SocketPair(id="test-master-18", read=engine_read2.makefile('rb'), write=engine_write2.makefile('wb')),
    ], _FULL_POLICY)

    # Should take minimum of each limit
    assert switch.limits().max_frame == 1_000_000  # min(1M, 2M)
    assert switch.limits().max_chunk == 50_000     # min(100K, 50K)


# TEST435: URN matching (exact vs accepts())
def test_435_urn_matching_exact_and_accepts():
    """Verify exact and is_dispatchable contravariant/covariant matching for cap routing"""
    engine_read, slave_write = socket.socketpair()
    slave_read, engine_write = socket.socketpair()

    done = threading.Event()

    # Master advertises a specific cap
    registered_cap = 'cap:in="media:text;utf8";process;out="media:text;utf8"'

    def slave_thread():
        reader = FrameReader(slave_read.makefile('rb'))
        writer = FrameWriter(slave_write.makefile('wb'))
        manifest = make_manifest(registered_cap)
        send_notify(writer, manifest, Limits.default())
        done.set()
        complete_identity_verification(reader, writer)

        # Respond to request
        while True:
            frame = reader.read()
            if not frame:
                break
            if frame.frame_type == FrameType.REQ:
                response = Frame.end(frame.id, bytes([42]))
                response.routing_id = frame.routing_id
                writer.write(response)

    threading.Thread(target=slave_thread, daemon=True).start()

    done.wait(timeout=2)

    switch = _joined([SocketPair(id="test-master-19", read=engine_read.makefile('rb'), write=engine_write.makefile('wb'))], _FULL_POLICY)

    # Exact match should work
    req1 = Frame.req(MessageId(1), registered_cap, bytes(), "text/plain")
    switch.send_to_master(req1)
    resp1 = switch.read_from_masters()
    assert resp1.payload == bytes([42])

    # More specific request SHOULD match under is_dispatchable semantics:
    # Input (contravariant): request's media:text;utf8;normalized conforms_to candidate's media:text;utf8
    # Output (covariant): candidate's media:text;utf8 conforms_to request's media:text
    req2 = Frame.req(
        MessageId(2),
        'cap:in="media:text;utf8;normalized";process;out="media:text"',
        bytes(),
        "text/plain"
    )
    switch.send_to_master(req2)
    resp2 = switch.read_from_masters()
    assert resp2.payload == bytes([42])


# TEST487: RelaySwitch construction verifies identity through relay chain
def test_487_relay_switch_identity_verification_succeeds():
    engine_read, slave_write = socket.socketpair()
    slave_read, engine_write = socket.socketpair()

    def slave_thread():
        reader = FrameReader(slave_read.makefile("rb"))
        writer = FrameWriter(slave_write.makefile("wb"))
        send_notify(writer, make_manifest('cap:in="media:void";test;out="media:void"'), Limits.default())
        complete_identity_verification(reader, writer)

    threading.Thread(target=slave_thread, daemon=True).start()

    switch = _joined([SocketPair(id="test-master-20", read=engine_read.makefile("rb"), write=engine_write.makefile("wb"))], _FULL_POLICY)
    assert _master_for(switch, 'cap:in="media:void";test;out="media:void"') == 0


# TEST488: a host that gives no answer but a broken cartridge's own error joins
# and is not ready: nothing of it is routed, and its record stands as the host
# gave it.
def test_488_relay_switch_identity_verification_fails():
    host = _ScriptedHost(["broken"], {"broken": "BROKEN"}, joins_with=True)
    switch = RelaySwitch([host.pair], _FULL_POLICY)  # a host joins whatever its cartridges answer
    _eventually(lambda: "[BROKEN] broken is broken" in (_waiting_reason(switch, 0) or ""))
    assert _record_of(switch, "broken").attachment_error is None
    assert not _serves(switch, "broken"), "its cap is not routed"


def test_666_preferred_cap_routing():
    engine_read1, slave_write1 = socket.socketpair()
    slave_read1, engine_write1 = socket.socketpair()
    engine_read2, slave_write2 = socket.socketpair()
    slave_read2, engine_write2 = socket.socketpair()

    done1 = threading.Event()
    done2 = threading.Event()

    generic_cap = CAP_GENERIC
    specific_cap = 'cap:in="media:document;ext=pdf";out=media:'

    def slave1_thread():
        reader = FrameReader(slave_read1.makefile("rb"))
        writer = FrameWriter(slave_write1.makefile("wb"))
        send_notify(writer, make_manifest(generic_cap), Limits.default())
        done1.set()
        complete_identity_verification(reader, writer)

    def slave2_thread():
        reader = FrameReader(slave_read2.makefile("rb"))
        writer = FrameWriter(slave_write2.makefile("wb"))
        send_notify(writer, make_manifest(specific_cap), Limits.default())
        done2.set()
        complete_identity_verification(reader, writer)

    threading.Thread(target=slave1_thread, daemon=True).start()
    threading.Thread(target=slave2_thread, daemon=True).start()
    done1.wait(timeout=2)
    done2.wait(timeout=2)

    switch = _joined([
        SocketPair(id="test-master-22", read=engine_read1.makefile("rb"), write=engine_write1.makefile("wb")),
        SocketPair(id="test-master-23", read=engine_read2.makefile("rb"), write=engine_write2.makefile("wb")),
    ], _FULL_POLICY)

    request = 'cap:in="media:document;ext=pdf";out=media:'
    assert _master_for(switch, request) == 1
    assert _master_for(switch, request, preferred_cap=specific_cap) == 1
    assert _master_for(switch, request, preferred_cap=generic_cap) == 0


# ============================================================
# Reattach-by-id tests for the cardinality-stable slot model.
#
# When a master dies and the host reconnects, the new socket MUST
# attach to the same slot index — preserving routing entries
# keyed by index. Accumulating zombie slots on each reconnect was
# the bug class these tests guard against.


def test_133_reattach_by_id_preserves_slot_index():
    """After ``handle_master_death`` the slot stays in place, and a
    reconnect via ``add_master`` with the same id MUST land back in
    the same slot index — not append a new slot."""
    engine_read, slave_write = socket.socketpair()
    slave_read, engine_write = socket.socketpair()

    done1 = threading.Event()

    def slave1_thread():
        reader = FrameReader(slave_read.makefile("rb"))
        writer = FrameWriter(slave_write.makefile("wb"))
        send_notify(writer, make_manifest(CAP_GENERIC), Limits.default())
        done1.set()
        complete_identity_verification(reader, writer)

    threading.Thread(target=slave1_thread, daemon=True).start()
    done1.wait(timeout=2)

    switch = _joined([
        SocketPair(id="xpc-service", read=engine_read.makefile("rb"), write=engine_write.makefile("wb")),
    ], _FULL_POLICY)
    assert len(switch._masters) == 1
    assert switch._masters[0].id == "xpc-service"
    assert switch._masters[0].ready()

    # Simulate master death via the same code path the frame loop
    # uses on EOF. Bypassing the frame loop keeps the test focused
    # on the reattach contract itself.
    switch._handle_master_death(0)
    assert len(switch._masters) == 1, (
        "_handle_master_death must NOT remove the slot — reattach depends on it staying in place"
    )
    assert not switch._masters[0].ready()

    # Reconnect: build a fresh slave + socket pair under the SAME id.
    engine_read2, slave_write2 = socket.socketpair()
    slave_read2, engine_write2 = socket.socketpair()

    done2 = threading.Event()

    def slave2_thread():
        reader = FrameReader(slave_read2.makefile("rb"))
        writer = FrameWriter(slave_write2.makefile("wb"))
        send_notify(writer, make_manifest(CAP_GENERIC), Limits.default())
        done2.set()
        complete_identity_verification(reader, writer)

    threading.Thread(target=slave2_thread, daemon=True).start()
    done2.wait(timeout=2)

    new_idx = _joins(switch, SocketPair(
        id="xpc-service",
        read=engine_read2.makefile("rb"),
        write=engine_write2.makefile("wb"),
    ))
    assert new_idx == 0, (
        "reattach MUST return the same slot index (0), not append a new slot"
    )
    assert len(switch._masters) == 1, (
        "reattach MUST NOT grow the slot count — that was the zombie-slot bug"
    )
    assert switch._masters[0].ready()
    assert switch._masters[0].id == "xpc-service", (
        "slot id MUST be preserved across reattach"
    )


# TEST134: Add master with duplicate healthy id errors
def test_134_add_master_with_duplicate_healthy_id_errors():
    """Adding a master with the id of an already-healthy slot is a
    wiring bug; surface as a hard ProtocolError."""
    engine_read, slave_write = socket.socketpair()
    slave_read, engine_write = socket.socketpair()

    done = threading.Event()

    def slave_thread():
        reader = FrameReader(slave_read.makefile("rb"))
        writer = FrameWriter(slave_write.makefile("wb"))
        send_notify(writer, make_manifest(CAP_GENERIC), Limits.default())
        done.set()
        complete_identity_verification(reader, writer)

    threading.Thread(target=slave_thread, daemon=True).start()
    done.wait(timeout=2)

    switch = _joined([
        SocketPair(id="xpc-service", read=engine_read.makefile("rb"), write=engine_write.makefile("wb")),
    ], _FULL_POLICY)
    assert switch._masters[0].ready()

    # Try to add a second master with the same id while healthy.
    # The duplicate-id check fires BEFORE any I/O on the dummy
    # socket, so the dummy never has to go through a handshake.
    dummy_a, dummy_b = socket.socketpair()
    with pytest.raises(ProtocolError) as exc_info:
        switch.add_master(SocketPair(
            id="xpc-service",
            read=dummy_a.makefile("rb"),
            write=dummy_b.makefile("wb"),
        ))
    assert "already attached to a ready slot" in str(exc_info.value)
    assert len(switch._masters) == 1, (
        "no slot should be created when the duplicate-id check fires"
    )


# TEST1965: attachment is decided by the SOCKET, not the health flag.
def test_1965_attach_decided_by_socket_liveness_not_health():
    """A slot whose identity probe is pending is unhealthy yet attached —
    its socket is open — and reattaching over it would strand the host;
    ``slot_accepts_attach`` says no and ``add_master`` refuses, so a host
    that asks first never dials a slot it holds. Once the slave drops its
    socket (reader EOF → the slot detaches) the same id reattaches in
    place."""
    engine_read, slave_write = socket.socketpair()
    slave_read, engine_write = socket.socketpair()
    done = threading.Event()
    release = threading.Event()

    def slave_thread():
        reader = FrameReader(slave_read.makefile("rb"))
        writer = FrameWriter(slave_write.makefile("wb"))
        send_notify(writer, make_manifest(CAP_GENERIC), Limits.default())
        done.set()
        complete_identity_verification(reader, writer)
        release.wait(timeout=10)
        slave_write.close()
        slave_read.close()

    threading.Thread(target=slave_thread, daemon=True).start()
    done.wait(timeout=2)

    switch = _joined([
        SocketPair(id="xpc-service", read=engine_read.makefile("rb"), write=engine_write.makefile("wb")),
    ], _FULL_POLICY)
    assert switch.slot_accepts_attach("xpc-service") is False, (
        "a healthy attached slot must not accept a second attach"
    )
    assert switch.slot_accepts_attach("never-seen") is True

    # Unhealthy but attached (the identity-probe-pending state): the
    # health flag alone must not open the slot.
    with switch._lock:
        host = switch._masters[0].host
        host.view = dataclasses.replace(host.view, heard=False)
    assert switch.slot_accepts_attach("xpc-service") is False, (
        "an unhealthy slot whose socket is still open is still attached"
    )
    dummy_a, dummy_b = socket.socketpair()
    with pytest.raises(ProtocolError) as exc_info:
        switch.add_master(SocketPair(
            id="xpc-service", read=dummy_a.makefile("rb"), write=dummy_b.makefile("wb"),
        ))
    assert "connected but not ready" in str(exc_info.value)
    with switch._lock:
        host = switch._masters[0].host
        host.view = dataclasses.replace(host.view, heard=True)

    # The slave drops its socket: the reader exits, the slot detaches —
    # without the pump having to run.
    release.set()
    deadline = time.monotonic() + 5
    while not switch.slot_accepts_attach("xpc-service"):
        assert time.monotonic() < deadline, "the slot must detach once its socket is gone"
        time.sleep(0.02)

    # Reattach in place.
    engine_read2, slave_write2 = socket.socketpair()
    slave_read2, engine_write2 = socket.socketpair()
    done2 = threading.Event()

    def slave2_thread():
        reader = FrameReader(slave_read2.makefile("rb"))
        writer = FrameWriter(slave_write2.makefile("wb"))
        send_notify(writer, make_manifest(CAP_GENERIC), Limits.default())
        done2.set()
        complete_identity_verification(reader, writer)
        reader.read()

    threading.Thread(target=slave2_thread, daemon=True).start()
    done2.wait(timeout=2)
    idx = _joins(switch, SocketPair(
        id="xpc-service", read=engine_read2.makefile("rb"), write=engine_write2.makefile("wb"),
    ))
    assert idx == 0
    assert len(switch._masters) == 1
    assert switch.slot_accepts_attach("xpc-service") is False


# TEST6745: RelaySwitch::new rejects duplicate ids in its cardinality list.
def test_6745_relay_switch_init_rejects_duplicate_ids():
    """The constructor rejects duplicate ids before any I/O. Without
    this guard the first reconnect would reattach to whichever slot
    is found first by the linear scan, leaving the other stuck
    unhealthy forever."""
    a_read, a_other = socket.socketpair()
    b_read, b_other = socket.socketpair()

    with pytest.raises(ProtocolError) as exc_info:
        RelaySwitch([
            SocketPair(id="dup-id", read=a_read.makefile("rb"), write=a_other.makefile("wb")),
            SocketPair(id="dup-id", read=b_read.makefile("rb"), write=b_other.makefile("wb")),
        ], _FULL_POLICY)
    assert "duplicate master id 'dup-id'" in str(exc_info.value)


# TEST132: add_master dynamically connects new host to running switch
def test_132_add_master_dynamic():
    from capdag.bifaci.in_process_host import (
        FrameHandler,
        InProcessCartridgeHost,
        InProcessHostIdentity,
    )
    from capdag.bifaci.relay import RelaySlave
    from capdag.cap.caller import CapArgumentValue
    from capdag.cap.definition import Cap
    from capdag.urn.cap_urn import CapUrn

    class ConstHandler(FrameHandler):
        """Handler that returns a constant byte string (ignores input)."""

        def __init__(self, value: str):
            self.value = value

        def handle_request(self, cap_urn, input_q, output, peer, network):
            while True:
                frame = input_q.get()
                if frame is None:
                    break
                if frame.frame_type == FrameType.END:
                    break
            output.emit_response(None, self.value.encode("utf-8"))

    threads = []

    def wire_host(host):
        """Wire host -> slave -> switch; return the switch-side SocketPair plus
        the sockets to keep alive."""
        # host <-> slave-local
        host_sock_a, slave_local_a = socket.socketpair()
        # slave <-> switch
        slave_sock_a, switch_sock_a = socket.socketpair()

        host_read = host_sock_a.makefile("rb")
        host_write = host_sock_a.makefile("wb")

        def host_run():
            host.run(host_read, host_write)

        ht = threading.Thread(target=host_run, daemon=True)
        ht.start()
        threads.append(ht)

        slave_local_reader = FrameReader(slave_local_a.makefile("rb"))
        slave_local_writer = FrameWriter(slave_local_a.makefile("wb"))
        slave = RelaySlave(slave_local_reader, slave_local_writer)

        slave_socket_reader = FrameReader(slave_sock_a.makefile("rb"))
        slave_socket_writer = FrameWriter(slave_sock_a.makefile("wb"))

        def slave_run():
            slave.run(slave_socket_reader, slave_socket_writer, None)

        st = threading.Thread(target=slave_run, daemon=True)
        st.start()
        threads.append(st)

        switch_pair = SocketPair(
            id=None,  # filled by caller
            read=switch_sock_a.makefile("rb"),
            write=switch_sock_a.makefile("wb"),
        )
        return switch_pair

    def make_const_host(host_id: str, cap_urn: str, value: str):
        cap = Cap(CapUrn.from_string(cap_urn), value, ["const"])
        return InProcessCartridgeHost(
            InProcessHostIdentity.for_test(host_id),
            [(value, [cap], ConstHandler(value))],
        )

    # Create initial switch with handler A.
    cap_a = 'cap:in="media:void";alpha;out="media:void"'
    host_a = make_const_host("alpha-host", cap_a, "alpha")
    pair_a = wire_host(host_a)
    pair_a = SocketPair(id="test-master-0", read=pair_a.read, write=pair_a.write)

    switch = _joined([pair_a], _FULL_POLICY)
    with switch._lock:
        assert len(switch._masters) == 1

    # Add handler B dynamically.
    cap_b = 'cap:in="media:void";beta;out="media:void"'
    host_b = make_const_host("beta-host", cap_b, "beta")
    pair_b = wire_host(host_b)
    pair_b = SocketPair(id="test-master-1", read=pair_b.read, write=pair_b.write)

    idx = _joins(switch, pair_b)
    assert idx == 1
    with switch._lock:
        assert len(switch._masters) == 2

    # Verify both caps are in aggregate capabilities.
    caps_payload = json.loads(switch.capabilities())
    advertised = [
        cap["urn"]
        for ic in caps_payload.get("installed_cartridges", [])
        for group in ic.get("cap_groups", [])
        for cap in group.get("caps", [])
    ]
    assert any("alpha" in c for c in advertised)
    assert any("beta" in c for c in advertised)

    # Execute against beta (dynamically added master).
    rid = MessageId.new_uuid()
    max_chunk = switch.limits().max_chunk
    frames = CapArgumentValue.build_request_frames(rid, cap_b, [], max_chunk)
    for frame in frames:
        switch.send_to_master(frame, None)

    response_data = bytearray()
    while True:
        frame = switch.read_from_masters()
        if frame is None:
            break
        if frame.id != rid:
            continue
        if frame.frame_type == FrameType.CHUNK:
            if frame.payload is not None:
                import cbor2
                value = cbor2.loads(frame.payload)
                assert isinstance(value, bytes), f"unexpected CBOR: {value!r}"
                response_data.extend(value)
        elif frame.frame_type == FrameType.END:
            break
        elif frame.frame_type == FrameType.ERR:
            raise AssertionError(f"ERR: {frame.error_message()}")

    assert bytes(response_data) == b"beta"


# ============================================================
# Deferred runtime identity-probe cluster (parity with the Rust
# RelaySwitch tests of the same numbers). A master that advertises
# EMPTY caps at connect skips the synchronous probe; a later
# RelayNotify that transitions empty→non-empty must be re-verified
# end-to-end before the new caps become routable.

# Canonical form of the post-init advertised non-identity cap. Routability
# is always checked via the dispatch path (_find_route_for_cap), never by
# string-comparing URNs.
DEFERRED_TEST_CAP = 'cap:in="media:void";test;out="media:void"'


def _deferred_identity_slave(slave_read, slave_write, caps, succeed: bool, starting: float = 0.0):
    """Mirror of the Rust ``slave_deferred_identity`` helper.

    Sends an EMPTY initial RelayNotify (so construction skips the synchronous
    probe and the master joins capless+healthy), then a populated RelayNotify
    carrying ``caps`` (the empty→non-empty transition the relay must
    re-verify). It then answers the runtime identity probe: if ``succeed`` it
    echoes the probe's nonce back on the same flow (probe passes → master
    flips healthy → caps routable); otherwise it replies ERR (probe fails →
    master stays unhealthy, caps held back).
    """
    reader = FrameReader(slave_read.makefile("rb"))
    writer = FrameWriter(slave_write.makefile("wb"))

    # 1. Empty initial RelayNotify — construction skips the probe.
    send_notify(writer, {"discovered": True, "installed_cartridges": []}, Limits.default())

    # 2. Populated RelayNotify — the empty→non-empty transition.
    group_caps = [
        {"urn": urn, "title": "test", "aliases": ["test"], "args": []}
        for urn in caps
    ]
    populated = {
        "discovered": True, "installed_cartridges": [
            {
                "registry_url": None,
                "channel": "release",
                "id": "test-cartridge",
                "version": "0.0.0",
                "sha256": "0" * 64,
                # v4: an advertised installed cartridge always carries its
                # runtime stats — the switch resolves admission capacities
                # from the pool map.
                "runtime_stats": {"running": True, "pools": _test_pool_states_json(caps)},
                "cap_groups": [
                    {"name": "test", "caps": group_caps, "adapter_urns": []},
                ],
            }
        ]
    }
    send_notify(writer, populated, Limits.default())

    # 3. Answer the runtime identity probe.
    probe_rid = None
    probe_xid = None
    nonce = bytearray()
    while True:
        frame = reader.read()
        if frame is None:
            return
        if frame.frame_type == FrameType.REQ:
            probe_rid = frame.id
            probe_xid = frame.routing_id
            if not succeed:
                err = Frame.err(frame.id, "BROKEN", AttributionClass.INTERNAL, "test cartridge")
                err.routing_id = frame.routing_id
                writer.write(err)
                while reader.read() is not None:
                    pass
                return
        elif frame.frame_type == FrameType.CHUNK:
            if frame.payload is not None:
                nonce.extend(frame.payload)
        elif frame.frame_type == FrameType.END:
            # Echo the nonce back on the probe's flow → probe passes, once
            # the cartridge has taken ``starting`` seconds to start.
            time.sleep(starting)
            stream_id = "identity-echo"
            ss = Frame.stream_start(probe_rid, stream_id, "media:")
            ss.routing_id = probe_xid
            chunk = Frame.chunk(
                probe_rid, stream_id, 0, bytes(nonce), 0, compute_checksum(bytes(nonce))
            )
            chunk.routing_id = probe_xid
            se = Frame.stream_end(probe_rid, stream_id, 1)
            se.routing_id = probe_xid
            end = Frame.end(probe_rid, None)
            end.routing_id = probe_xid
            for fr in (ss, chunk, se, end):
                writer.write(fr)
            # Stay connected after a successful probe — a real host does not
            # disconnect right after identity verification. Closing here would
            # race an EOF-driven master death against the healthy-flip the
            # probe just performed. Block until the switch tears the socket
            # down (EOF), keeping the master healthy for the test's assertions.
            while reader.read() is not None:
                pass
            return


def _build_deferred_switch(succeed: bool, starting: float = 0.0):
    """Construct a single-master switch whose master defers identity to a
    runtime RelayNotify, and start the background pump so probe echoes route.
    Its echo comes ``starting`` seconds after the probe, as from a host whose
    cartridge takes that long to start."""
    engine_read, slave_write = socket.socketpair()
    slave_read, engine_write = socket.socketpair()

    threading.Thread(
        target=_deferred_identity_slave,
        args=(slave_read, slave_write, [CAP_IDENTITY, DEFERRED_TEST_CAP], succeed, starting),
        daemon=True,
    ).start()

    switch = _joined([SocketPair(
        id="deferred-master-0",
        read=engine_read.makefile("rb"),
        write=engine_write.makefile("wb"),
    )], _FULL_POLICY)
    switch.start_background_pump()
    return switch


# TEST0131: a host that joins with nothing attached and then attaches a cartridge
# is asked before anything of it is routed; one that gives no answer is not
# ready, and its caps are in no cap table.
def test_0131_runtime_identity_probe_required_on_empty_to_nonempty_transition():
    host = _ScriptedHost(["late"], {"late": "BROKEN"}, joins_with=False)
    switch = _joined([host.pair], _FULL_POLICY)
    host.announce(host.rows)
    assert host.asked.get(timeout=5) == "late"
    _eventually(lambda: "[BROKEN] late is broken" in (_waiting_reason(switch, 0) or ""))
    assert not _serves(switch, "late")


# TEST0135: the SUCCESS path — a master that advertises caps after connecting
# and then passes the probe flips healthy and its caps become routable.
def test_0135_runtime_identity_probe_success_makes_caps_routable():
    switch = _build_deferred_switch(succeed=True)

    deadline = time.monotonic() + 15
    routable = False
    while time.monotonic() < deadline:
        if _master_for(switch, DEFERRED_TEST_CAP) == 0:
            routable = True
            break
        time.sleep(0.05)
    assert routable, (
        "after a successful runtime identity probe the master's post-init "
        "advertised cap must become routable"
    )
    with switch._lock:
        assert switch._masters[0].ready(), (
            "master must be healthy after a successful runtime identity probe"
        )


# TEST1715: a runtime identity probe whose answer comes after longer than the
# probe's answer alone is given, as when its host starts the cartridge to
# answer it, passes: the probe waits as long as a host gives a start, and the
# master's caps become routable.
def test_1715_an_identity_probe_waits_for_its_cartridge_to_start():
    starting = 12.0
    switch = _build_deferred_switch(succeed=True, starting=starting)

    deadline = time.monotonic() + starting + 15
    while time.monotonic() < deadline:
        if _master_for(switch, DEFERRED_TEST_CAP) == 0:
            return
        why = _waiting_reason(switch, 0)
        assert why is None or "has not answered yet" in why, f"the question was given up on a cartridge that was starting: {why}"
        time.sleep(0.05)
    raise AssertionError("the master's caps never became routable")


# TEST1897: the installed-cartridge INVENTORY is NOT health-filtered. A
# master held unhealthy by its runtime probe still has its cartridges visible in
# the inventory aggregate, even though its caps are excluded from routing.
def test_1897_unhealthy_master_inventory_retained_but_not_routable():
    switch = _build_deferred_switch(succeed=True, starting=3600.0)

    deadline = time.monotonic() + 15
    unhealthy = False
    while time.monotonic() < deadline:
        with switch._lock:
            if switch._masters:
                m = switch._masters[0]
                if not m.ready():
                    unhealthy = True
                    break
        time.sleep(0.05)
    assert unhealthy, "a master is unhealthy until its probe is answered"

    # ROUTING: the unhealthy master's caps are excluded (dispatch path).
    assert _master_for(switch, DEFERRED_TEST_CAP) is None, (
        "an unhealthy master's caps must NOT be routable"
    )

    # INVENTORY: the cartridge is STILL visible — not health-filtered.
    inventory = switch.installed_cartridges()
    assert any(c.id == "test-cartridge" for c in inventory), (
        "an unhealthy master's installed cartridges must remain visible in "
        f"the inventory aggregate, got: {[c.id for c in inventory]}"
    )


# TEST7502: a cartridge one host serves and another host refuses, as a copy
# of it, stays in the inventory both ways: the attached record first, then the
# refused one with its reason.
def test_7502_a_refused_copy_of_a_served_cartridge_stays_in_the_inventory():
    served = make_manifest(CAP_GENERIC)
    copied = dict(served["installed_cartridges"][0])
    del copied["cap_groups"]
    copied["attachment_error"] = {
        "kind": "duplicate", "message": "there are two of it", "detected_at_unix_seconds": 0,
    }
    refused = {"discovered": True, "installed_cartridges": [copied]}

    def slave(read, write, manifest):
        reader = FrameReader(read.makefile("rb"))
        writer = FrameWriter(write.makefile("wb"))
        send_notify(writer, manifest, Limits.default())
        if manifest is served:
            complete_identity_verification(reader, writer)
        while reader.read() is not None:
            pass

    # The host that refuses it is there first.
    sockets = []
    for name, manifest in (("refuses", refused), ("serves", served)):
        engine_read, slave_write = socket.socketpair()
        slave_read, engine_write = socket.socketpair()
        threading.Thread(target=slave, args=(slave_read, slave_write, manifest), daemon=True).start()
        sockets.append(SocketPair(id=name, read=engine_read.makefile("rb"), write=engine_write.makefile("wb")))
    switch = _joined(sockets, _FULL_POLICY)

    inventory = switch.installed_cartridges()
    assert len(inventory) == 2, "the refusal is not hidden behind the served one"
    assert inventory[0].attachment_error is None
    assert inventory[1].attachment_error.message == "there are two of it"
    assert inventory[0].sha256 == inventory[1].sha256


# TEST1898: the routable-capability watch (subscribe_capabilities). A
# subscriber must receive the CURRENT routable cap set on subscribe even
# though it was rebuilt during construction — BEFORE any receiver existed
# (the watch must persist the value, i.e. send_replace, not a plain
# broadcast that drops it with zero receivers). The delivered set is the
# health-filtered routable cap URNs.
def test_1898_subscribe_capabilities_delivers_routable_set():
    engine_read, slave_write = socket.socketpair()
    slave_read, engine_write = socket.socketpair()
    done = threading.Event()

    def slave_thread():
        reader = FrameReader(slave_read.makefile("rb"))
        writer = FrameWriter(slave_write.makefile("wb"))
        send_notify(writer, make_manifest(DEFERRED_TEST_CAP), Limits.default())
        done.set()
        complete_identity_verification(reader, writer)

    threading.Thread(target=slave_thread, daemon=True).start()
    done.wait(timeout=2)

    # Capabilities are rebuilt inside __init__ — before we subscribe.
    switch = _joined([SocketPair(
        id="watch-master-0",
        read=engine_read.makefile("rb"),
        write=engine_write.makefile("wb"),
    )], _FULL_POLICY)

    rx = switch.subscribe_capabilities()
    watched = rx.borrow()

    # The watch must mirror the synchronous routable-set getter: identical
    # serialized snapshot from the same source (a snapshot-identity check,
    # NOT a URN comparison). This is also what catches the bug the test
    # guards: the snapshot is rebuilt before any subscriber exists, so the
    # watch must persist it (send_replace). A plain broadcast would leave the
    # watch holding the empty initial value while the getter returns the
    # populated set — making these two diverge.
    assert watched == switch.routable_capabilities(), (
        "the capability watch must deliver the same routable-set snapshot as "
        "routable_capabilities()"
    )

    # The watch must have persisted a NON-empty routable set (the populated
    # caps), proving send_replace semantics rather than the dropped-empty bug.
    assert json.loads(watched), (
        "the routable set must be non-empty after a healthy master verified"
    )

    # Prove the snapshot is the live ROUTABLE set the only correct way — via
    # dispatch conformance, not string comparison of URNs.
    assert _master_for(switch, DEFERRED_TEST_CAP) == 0, (
        "the routable set the watch delivers must make the master's "
        "advertised cap dispatchable"
    )


# TEST1904: a host added while the switch runs, whose only cartridge gives no
# answer, joins and is not ready: nothing of it is routed, its cartridge stays in
# the inventory as its host gave it, and the host that was there is unaffected.
def test_1904_add_master_joins_a_host_that_gives_no_answer():
    switch = _switch_with_a_host()
    host = _ScriptedHost(["one"], {"one": "BROKEN"}, joins_with=True)
    assert switch.add_master(host.pair) == 1, "add_master must still register the slot (not raise)"
    _eventually(lambda: "[BROKEN] one is broken" in (_waiting_reason(switch, 1) or ""))
    assert not _serves(switch, "one")
    assert _record_of(switch, "one").attachment_error is None
    assert _serves(switch, "base")


# TEST25123: what comes late of a connection the slot has replaced is not taken for
# the new one's: its end does not end the new one.
def test_25123_the_end_of_a_former_connection_does_not_end_the_present_one():
    switch = _switch_with_a_host()
    former = _ScriptedHost(["one"], {"one": ECHO}, joins_with=True)
    _joins(switch, former.pair)
    # The host hangs up, and its end stands in the switch's queue, unread, when the
    # host has already connected again.
    former.hang_up()
    _eventually(lambda: switch.slot_accepts_attach("host"))
    present = _ScriptedHost(["one", "two"], {"one": ECHO}, joins_with=True)
    idx = _joins(switch, present.pair)

    # What is announced now is read after all that stood in the queue.
    present.announce(present.rows)
    present.announce(present.rows[:1])
    last = threading.Event()

    def read():
        seen_both = False
        while (frame := switch.read_from_masters()) is not None:
            if frame.frame_type != FrameType.RELAY_NOTIFY:
                continue
            said = [row["id"] for row in json.loads(frame.relay_notify_manifest())["installed_cartridges"]]
            seen_both = seen_both or said == ["one", "two"]
            if seen_both and said == ["one"]:
                last.set()

    threading.Thread(target=read, daemon=True).start()
    assert last.wait(timeout=5), "the last announcement is handed on"
    assert _waiting_reason(switch, idx) is None
    assert not switch.slot_accepts_attach("host"), "the present connection is attached"
    assert _serves(switch, "one")


# TEST25133: what a host announces right behind its first word, while it joins,
# stands: its announcements are taken in the order they came.
def test_25133_the_second_announcement_of_a_joining_host_stands():
    switch = _switch_with_a_host()
    switch.start_background_pump()
    for n in range(200):
        joining = _ScriptedHost([], {}, joins_with=False, slot="joining", first={"discovered": False, "installed_cartridges": []})
        joining.announce([])
        idx = switch.add_master(joining.pair)
        _eventually(lambda: switch._masters[idx].discovered, f"join {n}: the last word stands")
        joining.hang_up()
        _eventually(lambda: switch.slot_accepts_attach("joining"))


# TEST25134: a host that has connected and says nothing holds nothing up: another
# joins meanwhile, and the policy can be changed. It is given the one in force when it
# joins.
def test_25134_a_host_that_says_nothing_holds_nothing_up():
    switch = _switch_with_a_host()
    engine, silent = socket.socketpair()
    pair = SocketPair(id="says nothing", read=engine.makefile("rb"), write=engine.makefile("wb"))
    joining = threading.Thread(target=switch.add_master, args=(pair,), daemon=True)
    joining.start()
    time.sleep(0.05)
    other = _ScriptedHost([], {}, joins_with=False, slot="other")
    offline = HostPolicy(NetworkPolicy.OFFLINE)

    def beside():
        switch.set_policy(offline)
        switch.add_master(other.pair)

    rest = threading.Thread(target=beside, daemon=True)
    rest.start()
    rest.join(timeout=5)
    assert not rest.is_alive(), "a host that says nothing holds up the rest"
    send_notify(FrameWriter(silent.makefile("wb")), {"discovered": True, "installed_cartridges": []}, Limits.default())
    joining.join(timeout=5)
    assert not joining.is_alive()
    assert FrameReader(silent.makefile("rb")).read().meta == Frame.policy(offline).meta


# TEST25124: the calls of a host that has become not ready are ended when its
# connection ends, like those of a ready one.
def test_25124_the_calls_of_a_host_no_longer_ready_end_with_its_connection():
    switch = _switch_with_a_host()
    host = _ScriptedHost(["one"], {"one": ECHO}, joins_with=True)
    idx = _joins(switch, host.pair)
    ended = queue.Queue()
    switch._requests.register((MessageId(5), MessageId.new_uuid()), _state(idx, None, ended.put))
    switch.start_background_pump()

    host.announce([{"id": "unreadable"}])
    _eventually(lambda: _waiting_reason(switch, idx) is not None)
    assert ended.empty(), "a host that cannot be read keeps its calls"
    host.hang_up()
    assert ended.get(timeout=5).error_code() == "MASTER_DIED"


# TEST25165: what a switch writes to a host is numbered, each request's frames from
# 0 on, as a relay checks: the question it puts to the host, and a call of the
# engine, whatever numbers the engine gave. A new connection begins anew.
def test_25165_a_switch_numbers_what_it_writes_to_a_host():
    switch = _switch_with_a_host()
    rid = MessageId.new_uuid()
    for _ in range(2):
        host = _ScriptedHost(["one"], {"one": ECHO}, joins_with=True)
        _joins(switch, host.pair)
        call = identity_probe_frames(rid, MessageId(7))
        call[0].cap = _own_cap("one")
        for frame in call:
            frame.routing_id, frame.seq = None, 3
            switch.send_to_master(frame, None)
        got = {}
        while len(got.get(rid, [])) < len(call):
            of, kind, number = host.numbered.get(timeout=5)
            got.setdefault(of, []).append((kind, number))
        assert len(got) == 2, "the question and the call"
        kinds = (FrameType.REQ, FrameType.STREAM_START, FrameType.CHUNK, FrameType.STREAM_END, FrameType.END)
        for frames in got.values():
            assert frames == [(kind, number) for number, kind in enumerate(kinds)]
        host.hang_up()
        _eventually(lambda: switch.slot_accepts_attach("host"))


# ============================================================
# Unified RequestTable / protocol_stats() cluster (protocol v4, L7/L8).
# Parity with the reference RelaySwitch tests of the same numbers: the
# unified request table replaces the smeared routing/peer/parent maps with
# one register()/terminate() per request, drop-counted no_route/channel_closed
# frames, cancel cascade via linked children, and a master-death sweep — all
# observable through protocol_stats().


def _state(dest: int, origin, channel=None, is_peer: bool = False) -> RequestState:
    return RequestState(
        routing=RoutingEntry(source_master_idx=origin, destination_master_idx=dest),
        origin=origin,
        external_channel=channel,
        is_peer=is_peer,
        initial_credit=DEFAULT_INITIAL_CREDIT,
    )


# TEST7025: A flow frame for a request with no routing state is a counted
# no_route drop — not a protocol error and not a silent loss — observable in
# the protocol stats snapshot. (The reference builds a switch with ZERO
# masters; this mirror's constructor requires at least one — see TEST432 —
# so this uses a single connected, healthy master instead. The drop-counting
# behavior under test is unaffected by that setup difference.)
def test_7025_unroutable_flow_frame_is_counted_drop():
    switch = _build_switch_with_n_masters(1)

    # Response continuation (has XID) for a key that was never registered
    # (or already terminated): must be dropped + counted, never an error.
    orphan = Frame.progress(MessageId.new_uuid(), 0.5, "orphan")
    orphan.routing_id = MessageId(999)
    result = switch._handle_master_frame(0, orphan)
    assert result is None, "nothing to deliver"

    # Request continuation (no XID) for an unknown RID: same law.
    chunk = Frame.chunk(MessageId.new_uuid(), "s", 0, b"", 0, compute_checksum(b""))
    result = switch._handle_master_frame(0, chunk)
    assert result is None

    stats = switch.protocol_stats()
    assert stats.drops.by_reason.get("no_route") == 2, (
        f"both drops counted, exactly once each (L8): {stats.drops}"
    )
    assert stats.requests.active == []


# TEST8114: A flow frame that CROSSED its request's terminal in flight is a
# BENIGN straggler — the ordinary teardown race of credit-based flow control
# must not pollute the routing-anomaly alarm, nor the drop counters at all:
# the crossing is counted as a straggler, named by frame type. A frame for a
# RID the table never knew stays a no_route DROP (TEST7025).
def test_8114_straggler_for_terminated_request_is_benign_not_a_drop():
    switch = _build_switch_with_n_masters(1)

    xid = MessageId(21)
    rid = MessageId.new_uuid()
    key = (xid, rid)
    delivered = []
    switch._requests.register(key, _state(0, None, delivered.append))

    end = Frame.end_ok_with(rid, None, 1.0, None)
    end.routing_id = xid
    assert switch._handle_master_frame(0, end) is None
    assert delivered and delivered[0].frame_type == FrameType.END

    # A response continuation (has XID) that raced the END.
    late = Frame.progress(rid, 0.9, "late")
    late.routing_id = xid
    assert switch._handle_master_frame(0, late) is None

    # A request continuation (no XID) for the same terminated RID.
    chunk = Frame.chunk(rid, "s", 0, b"", 0, compute_checksum(b""))
    assert switch._handle_master_frame(0, chunk) is None

    # A duplicate terminal for the released request.
    dup_end = Frame.end_ok_with(rid, None, 1.0, None)
    dup_end.routing_id = xid
    assert switch._handle_master_frame(0, dup_end) is None

    stats = switch.protocol_stats()
    assert stats.stragglers.total == 3, (
        f"all three post-terminal frames counted as benign stragglers: {stats.stragglers}"
    )
    assert stats.stragglers.by_frame_type.get("log") == 1, (
        "the late progress LOG is named by frame type"
    )
    assert stats.stragglers.by_frame_type.get("chunk") == 1, (
        "the late request continuation CHUNK is named by frame type"
    )
    assert stats.stragglers.by_frame_type.get("end") == 1, (
        "the duplicate terminal END is named by frame type"
    )
    assert stats.drops.total == 0, (
        f"a terminated request's stragglers are benign — never drops: {stats.drops}"
    )


# TEST8118: the flow ledger is a WINDOW — seeded with the request's negotiated
# initial credit, consumed by chunks, replenished by grants — and
# engine-originated frames sent through send_to_master are recorded as its
# outbound half. Before this, engine grants and chunks bypassed the ledger
# entirely, so every healthy stream snapshot read as negative by exactly the
# un-seeded initial window.
def test_8118_send_to_master_records_outbound_flow_and_window():
    switch = _build_switch_with_n_masters(1)

    xid = MessageId(31)
    rid = MessageId(310)
    key = (xid, rid)
    state = RequestState(
        routing=RoutingEntry(source_master_idx=None, destination_master_idx=0),
        origin=None,
        external_channel=None,
        is_peer=False,
        initial_credit=5,  # negotiated window under test — odd-sized so seed arithmetic is visible
    )
    switch._requests.register(key, state)

    # An outbound chunk and an outbound grant from the engine side. The
    # ledger records BEFORE the write, exactly like the inbound path records
    # before routing, so stats never depend on delivery succeeding — the mock
    # master's far end may already be closed, and that write failure is
    # irrelevant to the accounting under test.
    payload = bytes(7)
    chunk = Frame.chunk(rid, "s", 0, payload, 0, compute_checksum(payload))
    chunk.routing_id = xid
    try:
        switch.send_to_master(chunk)
    except CborError:
        pass

    credit = Frame.credit(rid, "s", 3, CreditDirection.RESPONSE)
    credit.routing_id = xid
    try:
        switch.send_to_master(credit)
    except CborError:
        pass

    stats = switch.protocol_stats()
    req = next((r for r in stats.requests.active if r.rid == str(rid)), None)
    assert req is not None, "request must still be active"
    stream = next((st for st in req.streams if st.stream_id == "s"), None)
    assert stream is not None, "stream ledger must exist for the outbound flow"
    assert stream.stats.chunks_out == 1, "outbound chunk recorded"
    assert stream.stats.bytes_out == 7, "outbound bytes recorded"
    assert stream.stats.credit_outstanding == 5 - 1 + 3, (
        "window = seed - chunks + grants, never a bare running delta"
    )


# TEST7035: After END, the switch holds zero state for the request — entry,
# rid index, and response channel all released atomically, with the terminal
# delivered and a terminated summary recorded.
def test_7035_end_terminates_and_releases_all_state():
    switch = _build_switch_with_n_masters(1)

    xid = MessageId(11)
    rid = MessageId.new_uuid()
    key = (xid, rid)
    delivered = []
    switch._requests.register(key, _state(0, None, delivered.append))
    assert len(switch.protocol_stats().requests.active) == 1

    # Terminal END arrives from the master side.
    end = Frame.end_ok_with(rid, None, 1.0, None)
    end.routing_id = xid
    switch._handle_master_frame(0, end)

    # The terminal was DELIVERED to the waiting channel...
    assert len(delivered) == 1, "END must reach the response channel"
    assert delivered[0].frame_type == FrameType.END
    assert delivered[0].final_progress() == 1.0

    # ...and zero state remains (L7), with the lifecycle recorded.
    stats = switch.protocol_stats()
    assert stats.requests.active == [], "no live entry after END"
    # Beside the question its host answered as it joined.
    assert stats.requests.terminated_by_kind.get("end") == 2
    summary = stats.requests.recent_terminated[-1]
    assert summary.rid == rid.to_string()
    assert summary.frames_in == 1, "ingress recording captured the terminal frame"

    # A follow-up frame for the released key is a BENIGN post-terminal
    # straggler — the expected teardown race, counted separately and never
    # as a drop; no_route stays reserved for RIDs the table never knew
    # (TEST8114).
    late = Frame.progress(rid, 1.0, "late")
    late.routing_id = xid
    switch._handle_master_frame(0, late)
    post_stats = switch.protocol_stats()
    assert post_stats.stragglers.by_frame_type.get("log") == 1
    assert post_stats.drops.total == 0, \
        "a just-terminated request's straggler is benign — never a drop"


# TEST7036: After ERR, the same total-cleanup invariant holds as after END,
# with kind err.
def test_7036_err_terminates_and_releases_all_state():
    switch = _build_switch_with_n_masters(1)

    xid = MessageId(21)
    rid = MessageId.new_uuid()
    delivered = []
    switch._requests.register((xid, rid), _state(0, None, delivered.append))

    err = Frame.err(rid, "HANDLER_ERROR", AttributionClass.INTERNAL, "boom")
    err.routing_id = xid
    switch._handle_master_frame(0, err)

    assert len(delivered) == 1, "ERR must reach the channel"
    assert delivered[0].frame_type == FrameType.ERR
    assert delivered[0].error_code() == "HANDLER_ERROR"

    stats = switch.protocol_stats()
    assert stats.requests.active == []
    assert stats.requests.terminated_by_kind.get("err") == 1


# TEST7037: Cancelling a request terminates it AND its recursively-linked
# peer children — Cancel frames reach the destination, waiting channels get
# ERR CANCELLED, and zero state remains for parent or child.
def test_7037_cancel_cascades_to_children_and_cleans_all_state():
    engine_read, slave_write = socket.socketpair()
    slave_read, engine_write = socket.socketpair()
    done = threading.Event()
    cancels = []
    collected = threading.Event()

    def slave_thread():
        reader = FrameReader(slave_read.makefile("rb"))
        writer = FrameWriter(slave_write.makefile("wb"))
        send_notify(writer, make_manifest(), Limits.default())
        done.set()
        complete_identity_verification(reader, writer)
        # Collect the Cancel frames the cascade sends us.
        while len(cancels) < 2:
            frame = reader.read()
            if frame is None:
                break
            if frame.frame_type == FrameType.CANCEL:
                cancels.append(frame.id)
        collected.set()

    threading.Thread(target=slave_thread, daemon=True).start()
    done.wait(timeout=2)

    switch = _joined([SocketPair(
        id="cancel-cascade-master-0",
        read=engine_read.makefile("rb"),
        write=engine_write.makefile("wb"),
    )], _FULL_POLICY)

    # Parent (engine-origin, has a waiting channel) + child peer call.
    parent_key = (MessageId(1), MessageId.new_uuid())
    child_key = (MessageId(2), MessageId.new_uuid())
    delivered = []
    switch._requests.register(parent_key, _state(0, None, delivered.append))
    switch._requests.register(child_key, _state(0, 0, None, is_peer=True))
    switch._requests.link_child(parent_key, child_key)

    switch.cancel_request(parent_key[1], CancelReason.user(False))

    # Parent's waiter observes ERR CANCELLED.
    assert len(delivered) == 1, "parent channel gets ERR"
    assert delivered[0].error_code() == "CANCELLED"

    # Both parent and child are fully released (L7), recorded cancelled.
    stats = switch.protocol_stats()
    assert stats.requests.active == [], (
        f"no state for parent or child remains: {stats.requests.active}"
    )
    assert stats.requests.terminated_by_kind.get("cancelled") == 2

    # The destination master received Cancel for BOTH rids.
    assert collected.wait(timeout=5), "slave must observe both Cancel frames"
    assert len(cancels) == 2, "parent + cascaded child Cancel frames"
    assert parent_key[1] in cancels
    assert child_key[1] in cancels


# TEST7038: Master death terminates every request routed to it with kind
# master_died, delivering synthetic MASTER_DIED ERRs to waiting channels and
# leaving zero state.
def test_7038_master_death_terminates_pending_requests():
    switch = _build_switch_with_n_masters(1)

    key = (MessageId(5), MessageId.new_uuid())
    delivered = []
    switch._requests.register(key, _state(0, None, delivered.append))

    switch._handle_master_death(0)

    assert len(delivered) == 1, "synthetic ERR must be delivered"
    assert delivered[0].error_code() == "MASTER_DIED"

    stats = switch.protocol_stats()
    assert stats.requests.active == [], "zero state remains (L7)"
    assert stats.requests.terminated_by_kind.get("master_died") == 1
    summary = stats.requests.recent_terminated[-1]
    assert summary.rid == key[1].to_string()


# TEST7093: A response frame for a LIVE request whose external consumer is
# gone (dropped/timed-out caller callback) is a counted channel_closed drop
# AND cancels the request upstream — the destination receives Cancel, the
# entry terminates as cancelled, and the cartridge stops producing for a dead
# channel instead of running to completion against it.
def test_7093_dead_consumer_cancels_upstream():
    engine_read, slave_write = socket.socketpair()
    slave_read, engine_write = socket.socketpair()
    done = threading.Event()
    cancel_seen = threading.Event()
    cap = 'cap:in="media:void";test;out="media:void"'

    def slave_thread():
        reader = FrameReader(slave_read.makefile("rb"))
        writer = FrameWriter(slave_write.makefile("wb"))
        send_notify(writer, make_manifest(cap), Limits.default())
        done.set()
        complete_identity_verification(reader, writer)

        # Serve one REQ: read it, then stream a response frame. The
        # engine-side consumer will already be gone — the switch must
        # answer with Cancel on this connection.
        req = None
        while req is None:
            frame = reader.read()
            if frame is None:
                return
            if frame.frame_type == FrameType.REQ:
                req = frame
        log = Frame.log(req.id, "info", AttributionClass.INTERNAL, "first result row")
        log.routing_id = req.routing_id
        writer.write(log)

        # The switch must now cancel this request (dead consumer).
        while True:
            frame = reader.read()
            if frame is None:
                return
            if frame.frame_type == FrameType.CANCEL:
                assert frame.id == req.id, "cancel targets the abandoned request"
                cancel_seen.set()
                return

    threading.Thread(target=slave_thread, daemon=True).start()
    done.wait(timeout=2)

    switch = _joined([SocketPair(
        id="dead-consumer-master-0",
        read=engine_read.makefile("rb"),
        write=engine_write.makefile("wb"),
    )], _FULL_POLICY)

    def raising_channel(frame):
        # The caller abandoned this request (dropped/timed-out future) —
        # calling its callback raises, exactly like a closed mpsc sender.
        raise RuntimeError("receiver gone")

    dest_idx = _master_for(switch, cap)
    with switch._lock:
        assert dest_idx == 0
        xid = switch._next_xid_locked()
        rid = MessageId.new_uuid()
        switch._requests.register(
            (xid, rid),
            _state(dest_idx, None, raising_channel),
        )
        req = Frame.req(rid, cap, b"", "application/cbor")
        req.routing_id = xid
        switch._masters[dest_idx].socket_writer.write(req)

    switch.start_background_pump()

    # The slave streams a frame into the dead channel; the switch must count
    # the drop and cancel upstream (the slave task asserts Cancel).
    assert cancel_seen.wait(timeout=5), "slave must observe Cancel before timeout"

    # Wait for the cascade (dispatched on a background thread) to finish
    # terminating the request before asserting the final snapshot.
    deadline = time.monotonic() + 5
    stats = switch.protocol_stats()
    while stats.requests.active and time.monotonic() < deadline:
        time.sleep(0.02)
        stats = switch.protocol_stats()

    assert stats.drops.by_reason.get("channel_closed") == 1, (
        "the abandoned frame is a counted channel_closed drop"
    )
    assert stats.requests.terminated_by_kind.get("cancelled") == 1, (
        "the abandoned request terminates as cancelled — it never lingers"
    )
    assert stats.requests.active == [], "no state remains for the abandoned request (L7)"


# TEST7085: The RelayNotify capabilities payload carries the host's protocol
# stats snapshot, surviving the wire round-trip. (Adapted: this mirror has no
# typed RelayNotifyCapabilitiesPayload — it builds/parses the manifest dict
# directly via `_parse_relay_notify_payload`.)
def test_7085_relay_notify_carries_host_protocol_stats():
    counters = DropCounters()
    counters.record(DropReason.NO_ROUTE, FrameType.CHUNK)
    counters.record(DropReason.NO_ROUTE, FrameType.CREDIT)

    manifest = {
        "discovered": True, "installed_cartridges": [],
        "host_protocol_stats": {
            "drops": counters.snapshot().to_dict(),
            "outgoing_rids": 3,
            "incoming_rxids": 5,
            "incoming_to_peer_rids": 1,
            "outgoing_max_seq": 4,
            "routing_gc_runs_total": 2,
            "routing_gc_evicted_total": 7,
        },
    }
    host_stats = _parse_relay_notify_payload(json.dumps(manifest).encode("utf-8")).host_protocol_stats
    assert host_stats is not None, "host stats must survive the round trip"
    assert host_stats.drops.total == 2
    assert host_stats.drops.by_reason.get("no_route") == 2
    assert host_stats.incoming_rxids == 5
    assert host_stats.routing_gc_evicted_total == 7

    # A payload WITHOUT stats (initial capability advertisement) still
    # parses — the field is a per-republish refresh, not a requirement.
    bare = {"discovered": True, "installed_cartridges": []}
    bare_stats = _parse_relay_notify_payload(json.dumps(bare).encode("utf-8")).host_protocol_stats
    assert bare_stats is None


# TEST7091: Host protocol stats carried by a master's RelayNotify are
# RETAINED by the switch (not parsed-and-discarded) and surface in
# `protocol_stats().hosts` keyed by master id; a master that has not yet
# advertised stats is absent from the map — never a zeroed placeholder.
def test_7091_switch_retains_host_protocol_stats_from_relay_notify():
    engine_read, slave_write = socket.socketpair()
    slave_read, engine_write = socket.socketpair()
    done = threading.Event()
    # Gates the second (stats-carrying) RelayNotify until AFTER the
    # "absent before any advertisement" assertion below has run — real OS
    # threads (unlike the reference's cooperative-scheduling test) would
    # otherwise race the reader thread against that assertion.
    send_stats = threading.Event()

    def slave_thread():
        reader = FrameReader(slave_read.makefile("rb"))
        writer = FrameWriter(slave_write.makefile("wb"))
        send_notify(writer, make_manifest(CAP_GENERIC), Limits.default())
        done.set()
        complete_identity_verification(reader, writer)

        send_stats.wait(timeout=5)

        # Republish the SAME inventory (no cap change → no re-verify), now
        # carrying host protocol stats — the periodic refresh path.
        manifest = make_manifest(CAP_GENERIC)
        manifest["host_protocol_stats"] = {
            "drops": {"total": 1, "by_reason": {"no_route": 1}},
            "stragglers": {"total": 2, "by_frame_type": {"credit": 2}},
            "outgoing_rids": 4,
            "incoming_rxids": 6,
            "incoming_to_peer_rids": 0,
            "outgoing_max_seq": 2,
            "routing_gc_runs_total": 1,
            "routing_gc_evicted_total": 9,
        }
        send_notify(writer, manifest, Limits.default())
        # Keep the connection open until the assertion side finishes.
        while reader.read() is not None:
            pass

    threading.Thread(target=slave_thread, daemon=True).start()
    done.wait(timeout=2)

    switch = _joined([SocketPair(
        id="host-stats-master-0",
        read=engine_read.makefile("rb"),
        write=engine_write.makefile("wb"),
    )], _FULL_POLICY)

    # The initial advertisement carried no host stats: absent, not zeroed.
    assert switch.protocol_stats().hosts == {}, "no host stats before a RelayNotify carries them"

    switch.start_background_pump()
    send_stats.set()

    deadline = time.monotonic() + 5
    host_stats = None
    while time.monotonic() < deadline:
        stats = switch.protocol_stats()
        if "host-stats-master-0" in stats.hosts:
            host_stats = stats.hosts["host-stats-master-0"]
            break
        time.sleep(0.02)
    assert host_stats is not None, (
        "host stats must surface in protocol_stats().hosts after RelayNotify"
    )
    assert host_stats.drops.total == 1
    assert host_stats.drops.by_reason.get("no_route") == 1
    assert host_stats.stragglers.by_frame_type.get("credit") == 2, (
        "benign stragglers surface separately from drops"
    )
    assert host_stats.incoming_rxids == 6
    assert host_stats.routing_gc_evicted_total == 9
