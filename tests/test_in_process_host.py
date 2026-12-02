"""Tests for InProcessCartridgeHost — direct dispatch to in-process FrameHandlers.

Mirrors the Rust ``bifaci::in_process_host`` test module 1:1. The host speaks
the Frame protocol over a socket pair: it emits an initial RelayNotify, then
routes REQ frames to registered FrameHandler objects (or the built-in identity
handler) and forwards continuation frames by request id.

The Python mirror is thread-based (blocking FrameReader/FrameWriter), so each
test runs the host in a daemon thread and drives it from the test thread.
"""

from capdag.bifaci.policy import HostPolicy, NetworkPolicy
import json
import queue
import socket
import threading

import pytest

import cbor2

from capdag.bifaci.in_process_host import (
    FrameHandler,
    InProcessCartridgeHost,
    InProcessHostIdentity,
    INPUT_ENDED_WITHOUT_END,
    ResponseWriter,
    accumulate_input,
)
from capdag.bifaci.frame import AttributionClass, CancelReason, Frame, FrameType, MessageId, compute_checksum
from capdag.bifaci.io import FrameReader, FrameWriter, identity_nonce
from capdag.bifaci import decode_chunk_payload
from capdag.cap.definition import Cap
from capdag.urn.cap_urn import CapUrn
from capdag.urn.media_urn import MediaUrn
from capdag.standard.caps import CAP_IDENTITY


def make_test_cap(urn_str: str) -> Cap:
    return Cap(CapUrn.from_string(urn_str), "test", ["test"])


def cbor_bytes_payload(data: bytes) -> bytes:
    """Build a CBOR-encoded chunk payload from raw bytes (matching the wire format)."""
    return cbor2.dumps(data)


def make_host_conn():
    """Create a socket pair connecting the host to a test driver.

    Returns (host_read, host_write, test_reader, test_writer, host_socks, test_socks).
    The host reads what the test writes and vice versa.
    """
    # Channel 1: test writes -> host reads
    s1a, s1b = socket.socketpair()
    # Channel 2: host writes -> test reads
    s2a, s2b = socket.socketpair()

    host_read = s1a.makefile("rb")
    test_write = s1b.makefile("wb")
    host_write = s2a.makefile("wb")
    test_read = s2b.makefile("rb")

    return host_read, host_write, test_read, test_write, [s1a, s2a], [s1b, s2b]


def close_socks(socks):
    for s in socks:
        try:
            s.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            s.close()
        except Exception:
            pass


def _aggregate_cap_urns(payload: dict):
    out = []
    for ic in payload.get("installed_cartridges", []):
        for group in ic.get("cap_groups", []):
            for cap in group.get("caps", []):
                out.append(cap["urn"])
    return out


class EchoHandler(FrameHandler):
    """Echo handler: accumulates input, echoes raw bytes back."""

    def handle_request(self, cap_urn, input_q, output, peer, network):
        try:
            args, meta = accumulate_input(input_q)
        except ValueError as e:
            output.emit_error("ACCUMULATE_ERROR", str(e))
            return
        data = b"".join(a.value for a in args)
        output.emit_response(None, data)


# TEST7201: every response stream the in-process host opens states its cardinality: a handler's response stream and the identity echo each open with is_sequence false, so the engine's output audit can hold them to the declared shape.
def test_7201_response_streams_state_is_sequence():
    cap_urn = 'cap:in="media:text";echo;out="media:text"'
    host = InProcessCartridgeHost(
        InProcessHostIdentity.for_test("in-process-test"), [("echo", [make_test_cap(cap_urn)], EchoHandler())]
    )
    host_read, host_write, test_read, test_write, host_socks, test_socks = make_host_conn()
    host_thread = threading.Thread(target=lambda: host.run(host_read, host_write), daemon=True)
    host_thread.start()
    reader = FrameReader(test_read)
    writer = FrameWriter(test_write)
    writer.write(Frame.policy(HostPolicy(NetworkPolicy.FULL)))
    _ = reader.read()

    for xid, cap, stream, media, payload in [
        (1, cap_urn, "arg0", "media:text", cbor_bytes_payload(b"hello")),
        (2, CAP_IDENTITY, "identity-verify", "media:", identity_nonce()),
    ]:
        rid = MessageId.new_uuid()
        req = Frame.req(rid, cap, b"", "application/cbor")
        host.identity.address().stamp(req)
        req.routing_id = MessageId(xid)
        writer.write(req)
        writer.write(Frame.stream_start(rid, stream, media))
        writer.write(Frame.chunk(rid, stream, 0, payload, 0, compute_checksum(payload)))
        writer.write(Frame.stream_end(rid, stream, 1))
        writer.write(Frame.end(rid, None))

        start = reader.read()
        assert start.frame_type == FrameType.STREAM_START, cap
        assert start.is_sequence is False, f"{cap}: the response stream states it is scalar"
        while reader.read().frame_type != FrameType.END:
            pass

    close_socks(test_socks)
    close_socks(host_socks)
    host_thread.join(timeout=2)


class LabellingHandler(FrameHandler):
    """Answers every request with an empty JSON list, labelled as it is told."""

    def __init__(self, label):
        self.label = label

    def handle_request(self, cap_urn, input_q, output, peer, network):
        try:
            accumulate_input(input_q)
        except ValueError as e:
            output.emit_error("ACCUMULATE_ERROR", str(e))
            return
        output.emit_response(self.label, b"[]")


# TEST7274: a handler in the in-process host labels its response as a cartridge runtime's handler does. Stating no label sends the label the served cap's effect derives; a label inside a declared cap's out= is sent as stated; a label outside it, or any label for an effect=none cap, sends ERR HANDLER_ERROR naming both labels, and no response stream.
def test_7274_in_process_handler_states_its_label_inside_the_cap():
    save = 'cap:in="media:enc=utf8;fmt=json;!ext";save;out="media:enc=utf8;fmt=json;?list;?record"'
    tidy = 'cap:effect=none;in="media:enc=utf8;fmt=json";tidy;out="media:enc=utf8;fmt=json"'
    declared_out = str(MediaUrn.from_string("media:enc=utf8;fmt=json;?list;?record"))
    list_of_records = MediaUrn.from_string("media:enc=utf8;fmt=json;list;record")
    yaml = MediaUrn.from_string("media:enc=utf8;fmt=yaml")

    def answer(cap_urn, label):
        """The frames the host sends for one request to `cap_urn`, served by
        a handler that states `label`, up to its terminal."""
        host = InProcessCartridgeHost(
            InProcessHostIdentity.for_test("in-process-test"),
            [("labelling", [make_test_cap(cap_urn)], LabellingHandler(label))],
        )
        host_read, host_write, test_read, test_write, host_socks, test_socks = make_host_conn()
        host_thread = threading.Thread(target=lambda: host.run(host_read, host_write), daemon=True)
        host_thread.start()
        reader = FrameReader(test_read)
        writer = FrameWriter(test_write)
        writer.write(Frame.policy(HostPolicy(NetworkPolicy.FULL)))
        assert reader.read().frame_type == FrameType.RELAY_NOTIFY

        rid = MessageId.new_uuid()
        req = Frame.req(rid, cap_urn, b"", "application/cbor")
        host.identity.address().stamp(req)
        req.routing_id = MessageId(1)
        payload = cbor_bytes_payload(b"[]")
        writer.write(req)
        writer.write(Frame.stream_start(rid, "arg0", "media:enc=utf8;fmt=json"))
        writer.write(Frame.chunk(rid, "arg0", 0, payload, 0, compute_checksum(payload)))
        writer.write(Frame.stream_end(rid, "arg0", 1))
        writer.write(Frame.end(rid, None))

        frames = []
        while True:
            frame = reader.read()
            frames.append(frame)
            if frame.frame_type in (FrameType.END, FrameType.ERR):
                break
        close_socks(test_socks)
        close_socks(host_socks)
        host_thread.join(timeout=2)
        return frames

    def label_of(frames):
        assert frames[-1].frame_type == FrameType.END, frames
        starts = [f for f in frames if f.frame_type == FrameType.STREAM_START]
        assert starts, f"the response opens a stream: {frames}"
        return starts[0].media_urn

    def refusal(frames):
        assert len(frames) == 1, f"the refusal is the request's only frame: {frames}"
        assert frames[0].frame_type == FrameType.ERR
        assert frames[0].error_code() == "HANDLER_ERROR"
        return frames[0].error_message()

    assert label_of(answer(save, None)) == declared_out, "no label: the derived one"
    assert label_of(answer(save, list_of_records)) == str(list_of_records)

    outside = refusal(answer(save, yaml))
    assert str(yaml) in outside and declared_out in outside, outside
    fixed = refusal(answer(tidy, list_of_records))
    assert "fixed by its input" in fixed and str(list_of_records) in fixed, fixed
    assert label_of(answer(tidy, None)) == str(MediaUrn.from_string("media:enc=utf8;fmt=json"))


# TEST6748: InProcessCartridgeHost routes REQ to matching handler and returns response
def test_6748_routes_req_to_handler():
    cap_urn = 'cap:in="media:text";echo;out="media:text"'
    cap = make_test_cap(cap_urn)
    handlers = [("echo", [cap], EchoHandler())]

    host = InProcessCartridgeHost(
        InProcessHostIdentity.for_test("in-process-test"), handlers
    )

    host_read, host_write, test_read, test_write, host_socks, test_socks = make_host_conn()

    host_thread = threading.Thread(target=lambda: host.run(host_read, host_write), daemon=True)
    host_thread.start()

    reader = FrameReader(test_read)
    writer = FrameWriter(test_write)
    # The switch gives its policy before it routes anything (12.2 §Policy).
    writer.write(Frame.policy(HostPolicy(NetworkPolicy.FULL)))

    # First frame should be RelayNotify with manifest
    notify = reader.read()
    assert notify is not None and notify.frame_type == FrameType.RELAY_NOTIFY
    manifest = notify.relay_notify_manifest()
    payload = json.loads(manifest)
    caps = _aggregate_cap_urns(payload)
    assert len(caps) >= 2  # identity + echo cap
    assert caps[0] == CAP_IDENTITY
    assert len(payload["installed_cartridges"]) == 1
    assert payload["installed_cartridges"][0]["id"] == "in-process-test"

    # Send a REQ + STREAM_START + CHUNK (CBOR-encoded) + STREAM_END + END
    rid = MessageId.new_uuid()
    req = Frame.req(rid, cap_urn, b"", "application/cbor")
    host.identity.address().stamp(req)
    req.routing_id = MessageId(1)
    writer.write(req)

    writer.write(Frame.stream_start(rid, "arg0", "media:text"))

    payload_bytes = cbor_bytes_payload(b"hello world")
    writer.write(Frame.chunk(rid, "arg0", 0, payload_bytes, 0, compute_checksum(payload_bytes)))
    writer.write(Frame.stream_end(rid, "arg0", 1))
    writer.write(Frame.end(rid, None))

    # Read response: STREAM_START + CHUNK (CBOR-encoded) + STREAM_END + END
    resp_ss = reader.read()
    assert resp_ss.frame_type == FrameType.STREAM_START
    assert resp_ss.id == rid
    assert resp_ss.stream_id == "result"
    # What a handler answers with is its cap's main output: the stream names
    # no output.
    assert resp_ss.output_urn() is None

    resp_chunk = reader.read()
    assert resp_chunk.frame_type == FrameType.CHUNK
    resp_data = decode_chunk_payload(resp_chunk.payload)
    assert resp_data == b"hello world"

    resp_se = reader.read()
    assert resp_se.frame_type == FrameType.STREAM_END

    resp_end = reader.read()
    assert resp_end.frame_type == FrameType.END

    close_socks(test_socks)
    close_socks(host_socks)
    host_thread.join(timeout=2)


# TEST1961: the in-process host answers a Cancel in the cancel's OWN
# attribution — ERR ABORTED/resource for a host abort (message carries the
# reason), ERR ABORTED_COLLATERAL with the originating failure's class for
# collateral, ERR CANCELLED/user for an operator's cancel, and ERR
# CANCELLED/internal for an UNATTRIBUTED cancel, which still cancels. A
# CLOSE_STREAM is a no-op for a handler with no live feed: the request
# continues and completes normally with END.
def test_1961_cancel_terminal_carries_its_attribution():
    cap_urn = 'cap:in="media:text";echo;out="media:text"'

    def run(control):
        cap = make_test_cap(cap_urn)
        host = InProcessCartridgeHost(
            InProcessHostIdentity.for_test("in-process-test"), [("echo", [cap], EchoHandler())]
        )
        host_read, host_write, test_read, test_write, host_socks, test_socks = make_host_conn()
        host_thread = threading.Thread(target=lambda: host.run(host_read, host_write), daemon=True)
        host_thread.start()
        reader = FrameReader(test_read)
        writer = FrameWriter(test_write)
        # The switch gives its policy before it routes anything (12.2 §Policy).
        writer.write(Frame.policy(HostPolicy(NetworkPolicy.FULL)))
        notify = reader.read()
        assert notify is not None and notify.frame_type == FrameType.RELAY_NOTIFY

        # Open the request and its input stream, but do not END it — the
        # handler is active when the control frame arrives.
        rid = MessageId.new_uuid()
        req = Frame.req(rid, cap_urn, b"", "application/cbor")
        host.identity.address().stamp(req)
        req.routing_id = MessageId(1)
        writer.write(req)
        writer.write(Frame.stream_start(rid, "arg0", "media:text"))

        control.id = rid
        control.routing_id = MessageId(1)
        writer.write(control)

        if control.frame_type == FrameType.CLOSE_STREAM:
            # Finish the request: it was never cancelled.
            payload_bytes = cbor_bytes_payload(b"still here")
            writer.write(Frame.chunk(rid, "arg0", 0, payload_bytes, 0, compute_checksum(payload_bytes)))
            writer.write(Frame.stream_end(rid, "arg0", 1))
            writer.write(Frame.end(rid, None))
            while True:
                frame = reader.read()
                assert frame is not None and frame.id == rid
                assert frame.frame_type != FrameType.ERR, "a CloseStream never aborts"
                outcome = frame
                if frame.frame_type == FrameType.END:
                    break
        else:
            outcome = reader.read()
            assert outcome is not None and outcome.id == rid

        close_socks(test_socks)
        close_socks(host_socks)
        host_thread.join(timeout=2)
        return outcome

    def cancel(reason):
        return Frame.cancel(MessageId(0), reason)

    err = run(cancel(CancelReason.host(AttributionClass.RESOURCE, "memory pressure relief")))
    assert err.frame_type == FrameType.ERR
    assert err.error_code() == "ABORTED"
    assert err.attribution_class() is AttributionClass.RESOURCE
    assert "memory pressure relief" in err.error_message()

    err = run(cancel(CancelReason.collateral(AttributionClass.INPUT, "step s1 failed")))
    assert err.error_code() == "ABORTED_COLLATERAL"
    assert err.attribution_class() is AttributionClass.INPUT

    err = run(cancel(CancelReason.user()))
    assert err.error_code() == "CANCELLED"
    assert err.attribution_class() is AttributionClass.USER

    err = run(cancel(CancelReason.unattributed()))
    assert err.error_code() == "CANCELLED", "an unattributed Cancel still cancels"
    assert err.attribution_class() is AttributionClass.INTERNAL

    end = run(Frame.close_stream(MessageId(0)))
    assert end.frame_type == FrameType.END


# TEST6749: InProcessCartridgeHost handles identity verification (echo nonce)
def test_6749_identity_verification():
    host = InProcessCartridgeHost(InProcessHostIdentity.for_test("in-process-test"), [])

    host_read, host_write, test_read, test_write, host_socks, test_socks = make_host_conn()
    host_thread = threading.Thread(target=lambda: host.run(host_read, host_write), daemon=True)
    host_thread.start()

    reader = FrameReader(test_read)
    writer = FrameWriter(test_write)
    # The switch gives its policy before it routes anything (12.2 §Policy).
    writer.write(Frame.policy(HostPolicy(NetworkPolicy.FULL)))

    # Skip RelayNotify
    _ = reader.read()

    # Send identity verification
    rid = MessageId.new_uuid()
    req = Frame.req(rid, CAP_IDENTITY, b"", "application/cbor")
    host.identity.address().stamp(req)
    req.routing_id = MessageId(0)
    writer.write(req)

    # Send nonce via stream (already CBOR-encoded by identity_nonce)
    nonce = identity_nonce()
    writer.write(Frame.stream_start(rid, "identity-verify", "media:"))
    writer.write(Frame.chunk(rid, "identity-verify", 0, nonce, 0, compute_checksum(nonce)))
    writer.write(Frame.stream_end(rid, "identity-verify", 1))
    writer.write(Frame.end(rid, None))

    # Read echoed response — identity echoes raw bytes (no CBOR decode/encode)
    resp_ss = reader.read()
    assert resp_ss.frame_type == FrameType.STREAM_START

    resp_chunk = reader.read()
    assert resp_chunk.frame_type == FrameType.CHUNK
    assert resp_chunk.payload == nonce

    resp_se = reader.read()
    assert resp_se.frame_type == FrameType.STREAM_END

    resp_end = reader.read()
    assert resp_end.frame_type == FrameType.END

    close_socks(test_socks)
    close_socks(host_socks)
    host_thread.join(timeout=2)


# TEST7197: The identity cap is recognised by equivalence, not by its text: a
# REQ for the identity spelled with its directions written out, sent before any
# policy, is served as the identity (the only request served before a policy),
# and a REQ whose cap is no cap URN is refused as an invalid request naming it.
def test_7197_identity_request_recognised_by_equivalence():
    host = InProcessCartridgeHost(InProcessHostIdentity.for_test("in-process-test"), [])

    host_read, host_write, test_read, test_write, host_socks, test_socks = make_host_conn()
    host_thread = threading.Thread(target=lambda: host.run(host_read, host_write), daemon=True)
    host_thread.start()

    reader = FrameReader(test_read)
    writer = FrameWriter(test_write)
    _ = reader.read()

    rid = MessageId.new_uuid()
    req = Frame.req(rid, "cap:effect=none;in=media:;out=media:", b"", "application/cbor")
    host.identity.address().stamp(req)
    req.routing_id = MessageId(0)
    writer.write(req)
    nonce = identity_nonce()
    writer.write(Frame.stream_start(rid, "identity-verify", "media:"))
    writer.write(Frame.chunk(rid, "identity-verify", 0, nonce, 0, compute_checksum(nonce)))
    writer.write(Frame.stream_end(rid, "identity-verify", 1))
    writer.write(Frame.end(rid, None))

    first = reader.read()
    assert first.frame_type == FrameType.STREAM_START, (
        f"the identity spelled out is served before any policy, got {first.error_code()} {first.error_message()}"
    )
    assert reader.read().payload == nonce
    assert reader.read().frame_type == FrameType.STREAM_END
    assert reader.read().frame_type == FrameType.END

    bad = MessageId.new_uuid()
    bad_req = Frame.req(bad, "cap:in=", b"", "application/cbor")
    host.identity.address().stamp(bad_req)
    bad_req.routing_id = MessageId(1)
    writer.write(bad_req)
    err = reader.read()
    assert err.frame_type == FrameType.ERR
    assert err.id == bad
    assert err.error_code() == "INVALID_REQUEST"
    assert "cap:in=" in err.error_message()

    close_socks(test_socks)
    close_socks(host_socks)
    host_thread.join(timeout=2)


# TEST6750: InProcessCartridgeHost returns NO_HANDLER for unregistered cap
def test_6750_no_handler_returns_err():
    host = InProcessCartridgeHost(InProcessHostIdentity.for_test("in-process-test"), [])

    host_read, host_write, test_read, test_write, host_socks, test_socks = make_host_conn()
    host_thread = threading.Thread(target=lambda: host.run(host_read, host_write), daemon=True)
    host_thread.start()

    reader = FrameReader(test_read)
    writer = FrameWriter(test_write)
    # The switch gives its policy before it routes anything (12.2 §Policy).
    writer.write(Frame.policy(HostPolicy(NetworkPolicy.FULL)))

    # Skip RelayNotify
    _ = reader.read()

    rid = MessageId.new_uuid()
    req = Frame.req(rid, 'cap:in="media:document;ext=pdf";unknown;out="media:text"', b"", "application/cbor")
    host.identity.address().stamp(req)
    req.routing_id = MessageId(1)
    writer.write(req)

    # Should get ERR back
    err_frame = reader.read()
    assert err_frame.frame_type == FrameType.ERR
    assert err_frame.id == rid
    assert err_frame.error_code() == "NO_HANDLER"

    close_socks(test_socks)
    close_socks(host_socks)
    host_thread.join(timeout=2)


# TEST7422: an in-process host serves only calls addressed to it. A REQ
# addressed to another cartridge is answered CARTRIDGE_NOT_FOUND naming it,
# and one that names no cartridge PROTOCOL_VIOLATION (internal); neither
# reaches a handler, and the host keeps serving.
def test_7422_an_in_process_host_refuses_a_call_not_addressed_to_it():
    host = InProcessCartridgeHost(InProcessHostIdentity.for_test("in-process-test"), [])

    host_read, host_write, test_read, test_write, host_socks, test_socks = make_host_conn()
    host_thread = threading.Thread(target=lambda: host.run(host_read, host_write), daemon=True)
    host_thread.start()

    reader = FrameReader(test_read)
    writer = FrameWriter(test_write)
    writer.write(Frame.policy(HostPolicy(NetworkPolicy.FULL)))
    _ = reader.read()  # RelayNotify

    elsewhere = MessageId.new_uuid()
    req = Frame.req(elsewhere, CAP_IDENTITY, b"", "application/cbor")
    InProcessHostIdentity.for_test("another-cartridge").address().stamp(req)
    req.routing_id = MessageId(1)
    writer.write(req)
    err = reader.read()
    assert err.frame_type == FrameType.ERR
    assert err.id == elsewhere
    assert err.error_code() == "CARTRIDGE_NOT_FOUND"
    message = err.error_message()
    assert "another-cartridge" in message, message

    unaddressed = MessageId.new_uuid()
    req = Frame.req(unaddressed, CAP_IDENTITY, b"", "application/cbor")
    req.routing_id = MessageId(2)
    writer.write(req)
    err = reader.read()
    assert err.frame_type == FrameType.ERR
    assert err.id == unaddressed
    assert err.error_code() == "PROTOCOL_VIOLATION"
    assert err.attribution_class() == AttributionClass.INTERNAL

    close_socks(test_socks)
    close_socks(host_socks)
    host_thread.join(timeout=2)
    assert not host_thread.is_alive(), "the host ends when its connection closes"


# TEST6751: InProcessCartridgeHost manifest includes identity cap and handler caps
def test_6751_manifest_includes_all_caps():
    cap_urn = 'cap:in="media:document;ext=pdf";thumbnail;out="media:ext=png;image"'
    cap = make_test_cap(cap_urn)
    host = InProcessCartridgeHost(
        InProcessHostIdentity.for_test("thumb-host"),
        [("thumb", [cap], EchoHandler())],
    )

    manifest = host.build_manifest()
    payload = json.loads(manifest)
    caps = _aggregate_cap_urns(payload)
    assert caps[0] == CAP_IDENTITY
    assert any("thumbnail" in u for u in caps)
    assert len(payload["installed_cartridges"]) == 1
    assert payload["installed_cartridges"][0]["id"] == "thumb-host"
    assert len(payload["installed_cartridges"][0]["cap_groups"]) == 1
    stats = payload["installed_cartridges"][0]["runtime_stats"]
    assert stats["running"] is True
    # The pool map is the capacity surface: one at-rest unlimited singleton
    # per advertised cap plus the mandatory `all` pool.
    pools = stats["pools"]
    assert pools["all"]["configured"] == 0, "in-process hosts are unlimited"
    assert CAP_IDENTITY in pools


# TEST658: InProcessCartridgeHost handles heartbeat by echoing same ID
def test_658_heartbeat_response():
    host = InProcessCartridgeHost(InProcessHostIdentity.for_test("in-process-test"), [])

    host_read, host_write, test_read, test_write, host_socks, test_socks = make_host_conn()
    host_thread = threading.Thread(target=lambda: host.run(host_read, host_write), daemon=True)
    host_thread.start()

    reader = FrameReader(test_read)
    writer = FrameWriter(test_write)
    # The switch gives its policy before it routes anything (12.2 §Policy).
    writer.write(Frame.policy(HostPolicy(NetworkPolicy.FULL)))

    # Skip RelayNotify
    _ = reader.read()

    hb_id = MessageId.new_uuid()
    writer.write(Frame.heartbeat(hb_id))

    resp = reader.read()
    assert resp.frame_type == FrameType.HEARTBEAT
    assert resp.id == hb_id
    # The heartbeat reply's mandatory pool map replaces the retired scalar
    # handler_capacity meta.
    from capdag.bifaci.pools import decode_pool_states

    pool_bytes = resp.pool_state_bytes()
    assert pool_bytes is not None, "heartbeat reply must carry the pool map"
    states = decode_pool_states(pool_bytes)
    assert states["all"].configured == 0, "in-process hosts are unlimited"
    assert states["all"].active == 0

    close_socks(test_socks)
    close_socks(host_socks)
    host_thread.join(timeout=2)


# TEST659: InProcessCartridgeHost handler error returns ERR frame
def test_659_handler_error_returns_err_frame():
    class FailHandler(FrameHandler):
        """Handler that always fails."""

        def handle_request(self, cap_urn, input_q, output, peer, network):
            # Drain input
            while True:
                frame = input_q.get()
                if frame is None:
                    break
                if frame.frame_type == FrameType.END:
                    break
            output.emit_error("CARTRIDGE_ERROR", "cartridge crashed")

    cap_urn = 'cap:in="media:void";fail;out="media:void"'
    cap = make_test_cap(cap_urn)
    host = InProcessCartridgeHost(
        InProcessHostIdentity.for_test("fail-host"),
        [("fail", [cap], FailHandler())],
    )

    host_read, host_write, test_read, test_write, host_socks, test_socks = make_host_conn()
    host_thread = threading.Thread(target=lambda: host.run(host_read, host_write), daemon=True)
    host_thread.start()

    reader = FrameReader(test_read)
    writer = FrameWriter(test_write)
    # The switch gives its policy before it routes anything (12.2 §Policy).
    writer.write(Frame.policy(HostPolicy(NetworkPolicy.FULL)))

    # Skip RelayNotify
    _ = reader.read()

    # Send REQ + END (no streams, void input)
    rid = MessageId.new_uuid()
    req = Frame.req(rid, cap_urn, b"", "application/cbor")
    host.identity.address().stamp(req)
    req.routing_id = MessageId(1)
    writer.write(req)
    writer.write(Frame.end(rid, None))

    # Should get ERR frame
    err_frame = reader.read()
    assert err_frame.frame_type == FrameType.ERR
    assert err_frame.id == rid
    assert err_frame.error_code() == "CARTRIDGE_ERROR"
    assert "cartridge crashed" in err_frame.error_message()

    close_socks(test_socks)
    close_socks(host_socks)
    host_thread.join(timeout=2)


# TEST660: InProcessCartridgeHost closest-specificity routing prefers specific over identity
def test_660_closest_specificity_routing():
    specific_urn = 'cap:in="media:document;ext=pdf";thumbnail;out="media:ext=png;image"'
    generic_urn = 'cap:in="media:image";thumbnail;out="media:ext=png;image"'

    specific_cap = make_test_cap(specific_urn)
    generic_cap = make_test_cap(generic_urn)

    class TaggedHandler(FrameHandler):
        """Handler that tags its output with its name."""

        def __init__(self, name):
            self.name = name

        def handle_request(self, cap_urn, input_q, output, peer, network):
            while True:
                frame = input_q.get()
                if frame is None:
                    break
                if frame.frame_type == FrameType.END:
                    break
            output.emit_response(None, self.name.encode("utf-8"))

    handlers = [
        ("generic", [generic_cap], TaggedHandler("generic")),
        ("specific", [specific_cap], TaggedHandler("specific")),
    ]

    host = InProcessCartridgeHost(InProcessHostIdentity.for_test("in-process-test"), handlers)
    caps, owners = InProcessCartridgeHost.registered_caps(host.handlers)

    # Request for pdf thumbnail should match specific (pdf, specificity 3) over
    # generic (image, specificity 2).
    request = CapUrn.from_string('cap:in="media:document;ext=pdf";thumbnail;out="media:ext=png;image"')
    idx, served = InProcessCartridgeHost.find_handler_for_cap(caps, owners, request)
    assert idx == 1  # specific handler
    assert served.is_equivalent(specific_cap.urn), "it is served with the specific handler's cap"


# TEST7240: The in-process host chooses among tied handlers by the proved selection: the first registered, every time
def test_7240_in_process_host_ties_go_to_the_first_registered():
    first = "cap:in=media:;op;out=media:;x=a"
    second = "cap:in=media:;op;out=media:;y=b"
    request = CapUrn.from_string("cap:in=media:;op;out=media:")

    def chosen(order):
        handlers = [(name, [make_test_cap(urn)], AnswersAnywayHandler()) for name, urn in order]
        host = InProcessCartridgeHost(InProcessHostIdentity.for_test("ties"), handlers)
        caps, owners = InProcessCartridgeHost.registered_caps(host.handlers)
        found = InProcessCartridgeHost.find_handler_for_cap(caps, owners, request)
        assert found is not None, "both handlers serve the request"
        return host.handlers[found[0]].name

    for _ in range(32):
        assert chosen([("first", first), ("second", second)]) == "first"
        assert chosen([("second", second), ("first", first)]) == "second"


class AnswersAnywayHandler(FrameHandler):
    """Answers however its input ended: at END, or when the host closed its
    input. It stands for every handler that does not check — the host, not the
    handler, is what keeps a request to one terminal. Sets ``answered`` once it
    has sent its answer."""

    def __init__(self):
        self.answered = threading.Event()

    def handle_request(self, cap_urn, input_q, output, peer, network):
        while True:
            frame = input_q.get()
            if frame is None or frame.frame_type == FrameType.END:
                break
        output.emit_response(None, b"an answer")
        self.answered.set()


# TEST344: input that does not reach its END is refused, not returned as the
# request's arguments.
#
# The host closes a handler's input when the request is cancelled or its
# connection ends, and forwards an ERR from upstream. Each was accumulated as
# if the request were complete, so a handler answered a request that no longer
# existed, with whatever part of its input had arrived.
def test_344_accumulate_refuses_input_that_never_ended():
    rid = MessageId.new_uuid()
    payload = cbor_bytes_payload(b"part")
    start = Frame.stream_start(rid, "arg0", "media:text")
    chunk = Frame.chunk(rid, "arg0", 0, payload, 0, compute_checksum(payload))

    closed = queue.Queue()
    for frame in (start, chunk, None):
        closed.put(frame)
    with pytest.raises(ValueError) as refused:
        accumulate_input(closed)
    assert str(refused.value) == INPUT_ENDED_WITHOUT_END

    failed = queue.Queue()
    failed.put(start)
    failed.put(Frame.err(rid, "UPSTREAM_DIED", AttributionClass.INTERNAL, "the producer failed"))
    with pytest.raises(ValueError) as refused:
        accumulate_input(failed)
    assert "UPSTREAM_DIED" in str(refused.value) and "the producer failed" in str(refused.value)

    complete = queue.Queue()
    for frame in (start, chunk, Frame.stream_end(rid, "arg0", 1), Frame.end(rid, None)):
        complete.put(frame)
    args, _ = accumulate_input(complete)
    assert [a.value for a in args] == [b"part"]


# TEST345: once a request has its terminal, the host sends nothing more for it.
#
# Two ways a request ended and more followed: a CANCEL arriving after the
# handler finished, answered with a second terminal; and a CANCEL while input
# was open, after which a handler that answers anyway sent its response around
# the cancel's ERR. The ERR must be that request's only frame.
def test_345_a_request_ends_once():
    cap_urn = 'cap:in="media:text";echo;out="media:text"'

    def frames_for(script):
        """Run ``script`` against a fresh host; every frame the host sent for
        the request, up to the connection's end."""
        handler = AnswersAnywayHandler()
        host = InProcessCartridgeHost(
            InProcessHostIdentity.for_test("in-process-test"), [("answers", [make_test_cap(cap_urn)], handler)]
        )
        host_read, host_write, test_read, test_write, host_socks, test_socks = make_host_conn()
        host_thread = threading.Thread(target=lambda: host.run(host_read, host_write), daemon=True)
        host_thread.start()
        reader = FrameReader(test_read)
        writer = FrameWriter(test_write)
        # The switch gives its policy before it routes anything (12.2 §Policy).
        writer.write(Frame.policy(HostPolicy(NetworkPolicy.FULL)))
        notify = reader.read()
        assert notify is not None and notify.frame_type == FrameType.RELAY_NOTIFY

        rid = MessageId.new_uuid()
        req = Frame.req(rid, cap_urn, b"", "application/cbor")
        host.identity.address().stamp(req)
        req.routing_id = MessageId(1)
        writer.write(req)
        writer.write(Frame.stream_start(rid, "arg0", "media:text"))
        seen = script(rid, writer, reader, handler.answered)
        # The script is done writing: the host ends, and everything it sent is
        # read to the connection's end.
        test_write.close()
        test_socks[0].shutdown(socket.SHUT_WR)
        host_thread.join(timeout=10)
        assert not host_thread.is_alive(), "the host ends when its input does"
        close_socks(host_socks)
        while True:
            frame = reader.read()
            if frame is None:
                break
            seen.append(frame)
        close_socks(test_socks)
        return [f for f in seen if f.id == rid]

    def cancel_for(rid):
        cancel = Frame.cancel(MessageId(0), CancelReason.user())
        cancel.id = rid
        cancel.routing_id = MessageId(1)
        return cancel

    # A CANCEL after the handler finished: the request's END stands alone.
    def after_end(rid, writer, reader, answered):
        writer.write(Frame.end(rid, None))
        assert answered.wait(10)
        seen = []
        while True:
            frame = reader.read()
            assert frame is not None
            seen.append(frame)
            if frame.id == rid and frame.frame_type == FrameType.END:
                break
        writer.write(cancel_for(rid))
        return seen

    finished = frames_for(after_end)
    assert finished[-1].frame_type == FrameType.END
    assert not [f for f in finished if f.frame_type == FrameType.ERR], "a cancel after END adds no terminal"

    # A CANCEL while input is open: its ERR is the request's only frame.
    def cancelled_open(rid, writer, reader, answered):
        writer.write(cancel_for(rid))
        assert answered.wait(10), "the handler answered"
        return []

    cancelled = frames_for(cancelled_open)
    assert len(cancelled) == 1, cancelled
    assert cancelled[0].frame_type == FrameType.ERR
    assert cancelled[0].error_code() == "CANCELLED"

