"""Tests for CartridgeHost — multi-cartridge relay-based host.

Tests TEST413-TEST425 mirror the Go cartridge_host_multi_test.go tests.
Uses socket pairs and threads to simulate cartridges.

Socket lifecycle rules:
- Cartridge threads NEVER close host-side sockets (doing so discards unread data)
- For clean exit: cartridge handler returns, main thread closes all sockets after host.run
- For death simulation: cartridge closes only its own write end (cartridge_socks)
"""

import json
import logging
import io
import os
import queue
import socket
import tempfile
import threading
from typing import List
import time

import pytest

from capdag.bifaci.host_runtime import (
    CartridgeHost,
    _parse_cap_groups_from_manifest,
)
from capdag.bifaci.cartridge_address import TARGET_CARTRIDGE_META, CartridgeAddress
from capdag.bifaci.cartridge_repo import CartridgeChannel
from capdag.bifaci.relay_switch import CartridgeAttachmentErrorKind, CartridgeLifecycle
from capdag.bifaci.frame import AttributionClass, Frame, FrameType, Limits, MessageId, compute_checksum
from capdag.bifaci.io import (
    FrameReader,
    FrameWriter,
    handshake_accept,
)

CAP_IDENTITY = "cap:effect=none"


def address_of(host, idx) -> CartridgeAddress:
    """The address the switch would name the host's cartridge ``idx`` by."""
    return CartridgeAddress.of(host._cartridges[idx].installed_identity)


def addressed(host, idx, req: Frame) -> Frame:
    """``req`` addressed to the host's cartridge ``idx``, as the switch
    addresses every call it sends a host."""
    address_of(host, idx).stamp(req)
    return req


def register_temp_cartridge(host, name, cap_groups, registry_url=None):
    """Write a real (dummy) binary into a temp file and register it, so the
    binary-hash install identity resolves and the cartridge is advertised.
    Mirrors the reference tests, which register against a real tempfile rather
    than a fabricated path. Returns the binary path.

    The temp file is created with delete=False and intentionally leaked for the
    test's lifetime — the host only reads it to hash; the OS reclaims it on
    process exit. Tests assert on advertisement, not on cleanup.
    """
    fd, bin_path = tempfile.mkstemp(prefix=name + "_")
    with os.fdopen(fd, "wb") as f:
        f.write(b"#!/bin/false\n")
    os.chmod(bin_path, 0o755)
    host.register_cartridge(
        bin_path, name, "0.0.0", CartridgeChannel.RELEASE, registry_url, cap_groups
    )
    return bin_path


def make_conn():
    """Create a bidirectional connection using socket pairs.

    Returns (host_read, host_write, cartridge_read, cartridge_write, host_socks, cartridge_socks).
    - host_socks: [s1a, s2a] — close these to clean up from host side
    - cartridge_socks: [s1b, s2b] — close these to simulate cartridge death
    """
    # Channel 1: cartridge writes (s1b) → host reads (s1a)
    s1a, s1b = socket.socketpair()
    # Channel 2: host writes (s2a) → cartridge reads (s2b)
    s2a, s2b = socket.socketpair()

    host_read = s1a.makefile("rb")
    cartridge_write = s1b.makefile("wb")
    cartridge_read = s2b.makefile("rb")
    host_write = s2a.makefile("wb")

    return host_read, host_write, cartridge_read, cartridge_write, [s1a, s2a], [s1b, s2b]


def close_socks(socks):
    """Shutdown and close a list of sockets."""
    for s in socks:
        try:
            s.shutdown(socket.SHUT_RDWR)
        except Exception:
            pass
        try:
            s.close()
        except Exception:
            pass


def cleanup(*sock_lists):
    """Close all socket lists."""
    for socks in sock_lists:
        close_socks(socks)


def read_skipping_notify(reader):
    """Read the next non-RelayNotify frame from the relay.

    The host emits a RelayNotify whenever its inventory changes —
    including an initial one at ``run()`` start advertising the
    pre-registered roster, and one whenever a cartridge attaches / dies.
    Request/response tests care about the request-flow frames, so they
    skip the inventory notifications the same way the engine does. Returns
    None on EOF."""
    while True:
        frame = reader.read()
        if frame is None:
            return None
        if frame.frame_type == FrameType.RELAY_NOTIFY:
            continue
        return frame


def _policed_host():
    """A host given its policy (`full`) before anything is attached, as a host
    behind a switch is before the switch routes to it."""
    from capdag.bifaci.policy import HostPolicy, NetworkPolicy

    host = CartridgeHost()
    host.set_policy(HostPolicy(NetworkPolicy.FULL))
    return host


def simulate_cartridge(cartridge_read, cartridge_write, manifest_str, handler=None):
    """Run a simulated cartridge: handshake + optional handler."""
    reader = FrameReader(cartridge_read)
    writer = FrameWriter(cartridge_write)

    limits = handshake_accept(reader, writer, manifest_str.encode("utf-8"), {})
    reader.set_limits(limits)
    writer.set_limits(limits)

    req = reader.read()
    if req is None:
        return

    assert req.frame_type == FrameType.REQ
    if req.cap == CAP_IDENTITY:
        ss = reader.read()
        chunk = reader.read()
        se = reader.read()
        end = reader.read()
        assert ss is not None and ss.frame_type == FrameType.STREAM_START
        assert chunk is not None and chunk.frame_type == FrameType.CHUNK
        assert se is not None and se.frame_type == FrameType.STREAM_END
        assert end is not None and end.frame_type == FrameType.END
        writer.write(Frame.stream_start(req.id, "identity-verify", "media:"))
        writer.write(Frame.chunk(req.id, "identity-verify", 0, chunk.payload, 0, compute_checksum(chunk.payload)))
        writer.write(Frame.stream_end(req.id, "identity-verify", 1))
        writer.write(Frame.end(req.id, None))
        # The host gives its policy right after the identity check, before it
        # routes anything (12.2 §Policy). A test that ends the host without
        # routing anything may close it first; then the handler sees the end.
        policy = reader.read()
        if policy is None:
            if handler is not None:
                handler(reader, writer)
            return
        assert policy.frame_type == FrameType.POLICY, "the frame after the identity check must be the host's policy"
    else:
        if handler is None:
            return
        class _PrefixedReader:
            def __init__(self, first, wrapped):
                self._first = first
                self._wrapped = wrapped
            def read(self):
                if self._first is not None:
                    first = self._first
                    self._first = None
                    return first
                return self._wrapped.read()
        handler(_PrefixedReader(req, reader), writer)
        return

    if handler is not None:
        handler(reader, writer)


from tests.definitions import IDENTITY_CAP_JSON, complete_cap_json


# TEST6600: parse_cap_groups_from_manifest rejects manifest without CAP_IDENTITY
def test_6600_parse_cap_groups_rejects_manifest_without_identity():
    manifest = b'{"name":"Broken","version":"1.0","channel":"release","registry_url":null,"description":"Test","cap_groups":[{"name":"default","caps":[{"urn":"cap:test"}]}]}'

    with pytest.raises(ValueError) as exc_info:
        _parse_cap_groups_from_manifest(manifest)

    assert "CAP_IDENTITY" in str(exc_info.value)


# TEST12712: the host holds the definitions a cartridge advertises to the
# definition rules. A manifest that parses, declares identity, and carries
# a cap that breaks a rule is refused, naming the cap and the rule — the
# host does not route by a definition nobody checked.
def test_12712_parse_cap_groups_rejects_an_invalid_definition():
    def manifest_with(definition: dict) -> bytes:
        return json.dumps({
            "name": "Test", "version": "1.0", "channel": "release", "registry_url": None,
            "description": "Test",
            "cap_groups": [{"name": "default", "caps": [json.loads(IDENTITY_CAP_JSON), definition]}],
        }).encode("utf-8")

    cap_urn = 'cap:in="media:enc=utf8";compare;out="media:record"'

    def arg(media_urn: str, name: str, source: dict) -> dict:
        return {"media_urn": media_urn, "name": name, "required": True, "sources": [source]}

    output = {"media_urn": "media:record", "name": "result", "output_description": "The result"}
    left = arg("media:enc=utf8", "left", {"stdin": "media:enc=utf8"})

    groups = _parse_cap_groups_from_manifest(manifest_with({
        "urn": cap_urn, "title": "Compare", "aliases": ["compare"],
        "args": [left], "outputs": [output],
    }))
    assert len(groups[0]["caps"]) == 2, "a complete definition is accepted"

    def refused(definition: dict) -> str:
        with pytest.raises(ValueError) as exc_info:
            _parse_cap_groups_from_manifest(manifest_with(definition))
        text = str(exc_info.value)
        assert "invalid cap definition" in text
        assert "compare" in text, "the cap is named"
        return text

    # Two arguments claim the main input.
    assert "RULE3" in refused({
        "urn": cap_urn, "title": "Compare", "aliases": ["compare"],
        "args": [left, arg("media:enc=utf8;other", "right", {"stdin": "media:enc=utf8"})],
        "outputs": [output],
    })
    # The output the cap URN states is not declared.
    assert "RULE21" in refused({
        "urn": cap_urn, "title": "Compare", "aliases": ["compare"],
        "args": [left],
    })


# TEST485: attach_cartridge completes identity verification with working cartridge
def test_485_attach_cartridge_identity_verification_succeeds():
    manifest = '{"name":"IdentityTest","version":"1.0","channel":"release","registry_url":null,"description":"Test","cap_groups":[{"name":"default","caps":[' + IDENTITY_CAP_JSON + ',' + complete_cap_json("cap:test") + ']}]}'
    hr, hw, pr, pw, hs, ps = make_conn()

    t = threading.Thread(target=lambda: simulate_cartridge(pr, pw, manifest), daemon=True)
    t.start()

    host = _policed_host()
    idx = host.attach_cartridge(hr, hw)

    assert idx == 0
    with host._lock:
        cartridge = host._cartridges[0]
        assert cartridge.running
        urns = cartridge.cap_urns()
        assert CAP_IDENTITY in urns
        assert "cap:test" in urns

    cleanup(hs, ps)
    t.join(timeout=2)


# TEST486: attach_cartridge rejects cartridge that fails identity verification
def test_486_attach_cartridge_identity_verification_fails():
    manifest = '{"name":"BrokenIdentity","version":"1.0","channel":"release","registry_url":null,"description":"Test","cap_groups":[{"name":"default","caps":[' + IDENTITY_CAP_JSON + ']}]}'
    hr, hw, pr, pw, hs, ps = make_conn()

    def broken_cartridge():
        reader = FrameReader(pr)
        writer = FrameWriter(pw)
        limits = handshake_accept(reader, writer, manifest.encode("utf-8"), {})
        reader.set_limits(limits)
        writer.set_limits(limits)
        req = reader.read()
        assert req is not None and req.frame_type == FrameType.REQ
        writer.write(Frame.err(req.id, "BROKEN", AttributionClass.INTERNAL, "identity verification broken"))

    t = threading.Thread(target=broken_cartridge, daemon=True)
    t.start()

    host = _policed_host()
    with pytest.raises(Exception) as exc_info:
        host.attach_cartridge(hr, hw)
    assert "BROKEN" in str(exc_info.value)

    cleanup(hs, ps)
    t.join(timeout=2)


# TEST489: Full path identity verification: engine → host (attach_cartridge) → cartridge
def test_489_full_path_identity_verification():
    manifest = '{"name":"IdentityE2E","version":"1.0","channel":"release","registry_url":null,"description":"Test","cap_groups":[{"name":"default","caps":[' + IDENTITY_CAP_JSON + ',' + complete_cap_json("cap:test") + ']}]}'

    cartridge_host_read, cartridge_host_write, cartridge_read, cartridge_write, cartridge_host_socks, cartridge_socks = make_conn()
    relay_host_read, relay_host_write, engine_read, engine_write, relay_host_socks, engine_socks = make_conn()

    def cartridge_thread():
        def handler(r, w):
            req = r.read()
            assert req is not None
            assert req.frame_type == FrameType.REQ
            assert req.cap == "cap:test"
            while True:
                frame = r.read()
                assert frame is not None
                if frame.frame_type == FrameType.END:
                    break
            w.write(Frame.end(req.id, b"verified-and-working"))

        simulate_cartridge(cartridge_read, cartridge_write, manifest, handler)

    cartridge = threading.Thread(target=cartridge_thread, daemon=True)
    cartridge.start()

    host = _policed_host()
    host.attach_cartridge(cartridge_host_read, cartridge_host_write)

    host_thread = threading.Thread(
        target=lambda: host.run(relay_host_read, relay_host_write),
        daemon=True,
    )
    host_thread.start()

    engine_reader = FrameReader(engine_read)
    engine_writer = FrameWriter(engine_write)
    request_id = MessageId.new_uuid()
    engine_writer.write(addressed(host, 0, Frame.req(request_id, "cap:test", b"", "application/cbor")))
    engine_writer.write(Frame.end(request_id, None))

    response = read_skipping_notify(engine_reader)
    assert response is not None
    assert response.frame_type == FrameType.END
    assert response.payload == b"verified-and-working"

    cleanup(engine_socks)
    host_thread.join(timeout=2)
    cleanup(relay_host_socks, cartridge_host_socks, cartridge_socks)
    cartridge.join(timeout=2)


# TEST490: Identity verification with multiple cartridges through single relay Both cartridges must pass identity verification independently before any real requests are routed.
def test_490_identity_verification_multiple_cartridges():
    manifest_a = '{"name":"CartridgeA","version":"1.0","channel":"release","registry_url":null,"description":"Test","cap_groups":[{"name":"default","caps":[' + IDENTITY_CAP_JSON + ',' + complete_cap_json("cap:alpha") + ']}]}'
    manifest_b = '{"name":"CartridgeB","version":"1.0","channel":"release","registry_url":null,"description":"Test","cap_groups":[{"name":"default","caps":[' + IDENTITY_CAP_JSON + ',' + complete_cap_json("cap:beta") + ']}]}'

    ha_r, ha_w, ca_r, ca_w, ha_socks, ca_socks = make_conn()
    hb_r, hb_w, cb_r, cb_w, hb_socks, cb_socks = make_conn()
    relay_host_read, relay_host_write, engine_read, engine_write, relay_host_socks, engine_socks = make_conn()

    def cartridge_a():
        def handler(r, w):
            req = r.read()
            assert req is not None
            assert req.frame_type == FrameType.REQ
            assert req.cap == "cap:alpha"
            while True:
                frame = r.read()
                assert frame is not None
                if frame.frame_type == FrameType.END:
                    break
            w.write(Frame.end(req.id, b"from-alpha"))

        simulate_cartridge(ca_r, ca_w, manifest_a, handler)

    def cartridge_b():
        def handler(r, w):
            req = r.read()
            assert req is not None
            assert req.frame_type == FrameType.REQ
            assert req.cap == "cap:beta"
            while True:
                frame = r.read()
                assert frame is not None
                if frame.frame_type == FrameType.END:
                    break
            w.write(Frame.end(req.id, b"from-beta"))

        simulate_cartridge(cb_r, cb_w, manifest_b, handler)

    ta = threading.Thread(target=cartridge_a, daemon=True)
    tb = threading.Thread(target=cartridge_b, daemon=True)
    ta.start()
    tb.start()

    host = _policed_host()
    host.attach_cartridge(ha_r, ha_w)
    host.attach_cartridge(hb_r, hb_w)

    host_thread = threading.Thread(
        target=lambda: host.run(relay_host_read, relay_host_write),
        daemon=True,
    )
    host_thread.start()

    engine_reader = FrameReader(engine_read)
    engine_writer = FrameWriter(engine_write)

    alpha_id = MessageId.new_uuid()
    engine_writer.write(addressed(host, 0, Frame.req(alpha_id, "cap:alpha", b"", "application/cbor")))
    engine_writer.write(Frame.end(alpha_id, None))
    alpha_resp = read_skipping_notify(engine_reader)
    assert alpha_resp is not None
    assert alpha_resp.frame_type == FrameType.END
    assert alpha_resp.payload == b"from-alpha"

    beta_id = MessageId.new_uuid()
    engine_writer.write(addressed(host, 1, Frame.req(beta_id, "cap:beta", b"", "application/cbor")))
    engine_writer.write(Frame.end(beta_id, None))
    beta_resp = read_skipping_notify(engine_reader)
    assert beta_resp is not None
    assert beta_resp.frame_type == FrameType.END
    assert beta_resp.payload == b"from-beta"

    cleanup(engine_socks)
    host_thread.join(timeout=2)
    cleanup(relay_host_socks, ha_socks, hb_socks, ca_socks, cb_socks)
    ta.join(timeout=2)
    tb.join(timeout=2)


# TEST6601: An attached cartridge (raw-stream, no on-disk anchor) gets a
# resolvable install identity derived from its HELLO manifest. Advertisement is
# identity-gated, so without this the attached cartridge would be silently
# excluded from every RelayNotify and the engine could never route to it — the
# deadlock that hung the rust-rust-rust interop echo test. Mirrors the
# reference test6601.
def test_6601_attached_cartridge_identity_derived_from_manifest():
    from capdag.bifaci.host_runtime import _installed_cartridge_record_from_manifest

    manifest = (
        b'{"name":"InteropCartridge","version":"2.3.4","channel":"nightly",'
        b'"registry_url":null,"description":"x","cap_groups":[{"name":"default",'
        b'"caps":[' + IDENTITY_CAP_JSON.encode() + b'],'
        b'"adapter_urns":[]}]}'
    )

    record = _installed_cartridge_record_from_manifest(manifest)
    assert record is not None, "attached cartridge must have a resolvable identity"
    assert record.id == "InteropCartridge"
    assert record.version == "2.3.4"
    assert record.registry_url is None, "null registry_url ⇒ dev install"
    assert record.channel == "nightly"
    assert len(record.sha256) == 64, "sha256 hex must be 64 chars"
    # Deterministic.
    again = _installed_cartridge_record_from_manifest(manifest)
    assert record.sha256 == again.sha256
    # Attached ⇒ already verified ⇒ operational, no attachment error.
    assert record.attachment_error is None
    assert record.lifecycle == CartridgeLifecycle.OPERATIONAL

    # Garbage / incomplete manifest ⇒ no identity (caller still attaches; the
    # record is honestly absent rather than fabricated).
    assert _installed_cartridge_record_from_manifest(b"{not json") is None
    assert _installed_cartridge_record_from_manifest(
        b'{"name":"X","version":"1.0"}'  # missing channel
    ) is None
    # A manifest that parses and declares a cap definition breaking a
    # rule (its out= states a record, and it declares no output) is not a
    # manifest an identity is made from.
    invalid = (
        b'{"name":"X","version":"1.0","channel":"nightly","registry_url":null,"description":"x",'
        b'"cap_groups":[{"name":"default","caps":[{"urn":"cap:in=\\"media:void\\";bare;'
        b'out=\\"media:record\\"","title":"Bare","aliases":["bare"]}]}]}'
    )
    from capdag.bifaci.manifest import CapManifest, ManifestLoadError
    with pytest.raises(ManifestLoadError) as exc_info:
        CapManifest.from_advertised(invalid)
    assert not exc_info.value.unparseable, "the fixture parses; it is its definition that is refused"
    assert _installed_cartridge_record_from_manifest(invalid) is None


# TEST413: A registered cartridge carries its caps, in the order declared,
# before it is ever spawned.
def test_413_register_cartridge_records_its_caps():
    host = _policed_host()
    host.register_cartridge("/path/to/converter", "converter", "1.0", CartridgeChannel.RELEASE, None, [{
        "name": "default",
        "caps": [
            {"urn": "cap:convert", "title": "Convert", "aliases": ["convert"], "args": []},
            {"urn": "cap:analyze", "title": "Analyze", "aliases": ["analyze"], "args": []},
        ],
        "adapter_urns": [],
    }])

    with host._lock:
        assert len(host._cartridges) == 1
        assert host._cartridges[0].cap_urns() == ["cap:convert", "cap:analyze"]
        assert not host._cartridges[0].running, "registered cartridge must not be running"


# TEST6594: capabilities() with registered cartridge advertises after a
# rebuild. Mirrors Rust: registration populates cap_groups, then a
# call to `_rebuild_capabilities` materialises the inventory snapshot.
# The run loop normally drives rebuild as cartridges attach/die; for a
# unit test that drives registration directly we trigger it explicitly.
def test_6594_capabilities_empty_initially():
    host = _policed_host()
    assert host.capabilities() is None, "no cartridges → None capabilities"
    register_temp_cartridge(host, "cartridge", [{
        "name": "default",
        "caps": [{"urn": "cap:test", "title": "Test", "aliases": ["test"], "args": []}],
        "adapter_urns": [],
    }])
    with host._lock:
        host._rebuild_capabilities()
    payload = json.loads(host.capabilities())
    advertised = [
        cap["urn"]
        for ic in payload["installed_cartridges"]
        for group in ic["cap_groups"]
        for cap in group["caps"]
    ]
    assert "cap:test" in advertised, (
        "registered cartridge's caps must be advertised even before spawn"
    )


# TEST415: REQ for known cap triggers spawn attempt (verified by expected spawn error for non-existent binary)
def test_415_req_triggers_spawn(tmp_path):
    # A file the host can read, and so give an identity, but cannot run.
    binary = tmp_path / "cartridge"
    binary.write_bytes(b"not an executable")
    binary.chmod(0o644)
    host = _policed_host()
    host.register_cartridge(str(binary), "cartridge", "1.0", CartridgeChannel.RELEASE, None, [{
        "name": "default",
        "caps": [{"urn": "cap:test", "title": "Test", "aliases": ["test"], "args": []}],
        "adapter_urns": [],
    }])

    hr, hw, pr, pw, hs, ps = make_conn()
    err_frame = [None]

    def engine():
        w = FrameWriter(pw)
        r = FrameReader(pr)
        req_id = MessageId.new_uuid()
        w.write(addressed(host, 0, Frame.req(req_id, "cap:test", b"hello", "text/plain")))
        frame = read_skipping_notify(r)
        if frame is not None:
            err_frame[0] = frame
        close_socks(ps)

    t = threading.Thread(target=engine, daemon=True)
    t.start()

    host.run(hr, hw)
    cleanup(hs, ps)
    t.join(timeout=5)

    assert err_frame[0] is not None, "must receive ERR frame"
    assert err_frame[0].frame_type == FrameType.ERR
    assert err_frame[0].error_code() == "CARTRIDGE_UNAVAILABLE"


# TEST416: Attach cartridge performs HELLO handshake, extracts manifest, updates capabilities
def test_416_attach_cartridge_handshake():
    manifest = '{"name":"Test","version":"1.0","channel":"release","registry_url":null,"description":"Test","cap_groups":[{"name":"default","caps":[' + IDENTITY_CAP_JSON + ']}]}'
    hr, hw, pr, pw, hs, ps = make_conn()

    def cartridge():
        simulate_cartridge(pr, pw, manifest)
        # Don't close sockets — main thread handles cleanup

    t = threading.Thread(target=cartridge, daemon=True)
    t.start()

    host = _policed_host()
    idx = host.attach_cartridge(hr, hw)

    assert idx == 0
    with host._lock:
        cartridge = host._cartridges[0]
        assert cartridge.running
        assert cartridge.cap_urns() == [CAP_IDENTITY]

    caps = host.capabilities()
    assert caps is not None
    assert CAP_IDENTITY.encode("utf-8") in caps
    cleanup(hs, ps)
    t.join(timeout=5)


# TEST417: Route REQ to correct cartridge by cap_urn (with two attached cartridges)
def test_417_route_req_by_cap_urn():
    manifest_a = '{"name":"A","version":"1.0","channel":"release","registry_url":null,"description":"Test","cap_groups":[{"name":"default","caps":[' + IDENTITY_CAP_JSON + ',' + complete_cap_json("cap:convert") + ']}]}'
    manifest_b = '{"name":"B","version":"1.0","channel":"release","registry_url":null,"description":"Test","cap_groups":[{"name":"default","caps":[' + IDENTITY_CAP_JSON + ',' + complete_cap_json("cap:analyze") + ']}]}'

    hr_a, hw_a, pr_a, pw_a, hs_a, ps_a = make_conn()
    hr_b, hw_b, pr_b, pw_b, hs_b, ps_b = make_conn()

    def cartridge_a():
        def handler(r, w):
            frame = r.read()
            if frame is None:
                return
            req_id = frame.id
            while True:
                f = r.read()
                if f is None or f.frame_type == FrameType.END:
                    break
            w.write(Frame.end(req_id, b"converted"))
        simulate_cartridge(pr_a, pw_a, manifest_a, handler)

    def cartridge_b():
        def handler(r, w):
            r.read()  # waits for EOF
        simulate_cartridge(pr_b, pw_b, manifest_b, handler)

    t_a = threading.Thread(target=cartridge_a, daemon=True)
    t_b = threading.Thread(target=cartridge_b, daemon=True)
    t_a.start()
    t_b.start()

    host = _policed_host()
    host.attach_cartridge(hr_a, hw_a)
    host.attach_cartridge(hr_b, hw_b)

    r_hr, r_hw, r_pr, r_pw, r_hs, r_ps = make_conn()
    response_payload = [None]

    def engine():
        w = FrameWriter(r_pw)
        r = FrameReader(r_pr)
        req_id = MessageId.new_uuid()
        w.write(addressed(host, 0, Frame.req(req_id, "cap:convert", b"", "text/plain")))
        w.write(Frame.end(req_id))
        frame = read_skipping_notify(r)
        if frame is not None and frame.frame_type == FrameType.END:
            response_payload[0] = frame.payload
        close_socks(r_ps)

    t_eng = threading.Thread(target=engine, daemon=True)
    t_eng.start()

    host.run(r_hr, r_hw)
    cleanup(hs_a, ps_a, hs_b, ps_b, r_hs, r_ps)
    t_eng.join(timeout=5)
    t_a.join(timeout=5)
    t_b.join(timeout=5)

    assert response_payload[0] == b"converted"


# TEST418: Route STREAM_START/CHUNK/STREAM_END/END by req_id (not cap_urn) Verifies that after the initial REQ→cartridge routing, all subsequent continuation frames with the same req_id are routed to the same cartridge — even though no cap_urn is present on those frames.
def test_418_route_continuation_by_req_id():
    manifest = '{"name":"Test","version":"1.0","channel":"release","registry_url":null,"description":"Test","cap_groups":[{"name":"default","caps":[' + IDENTITY_CAP_JSON + ',' + complete_cap_json("cap:cont") + ']}]}'
    hr, hw, pr, pw, hs, ps = make_conn()

    def cartridge_thread():
        def handler(r, w):
            req = r.read()
            if req is None:
                return
            assert req.frame_type == FrameType.REQ
            req_id = req.id
            ss = r.read()
            assert ss.frame_type == FrameType.STREAM_START
            assert ss.id.to_string() == req_id.to_string()
            chunk = r.read()
            assert chunk.frame_type == FrameType.CHUNK
            assert chunk.payload == b"payload-data"
            se = r.read()
            assert se.frame_type == FrameType.STREAM_END
            end = r.read()
            assert end.frame_type == FrameType.END
            w.write(Frame.end(req_id, b"ok"))
        simulate_cartridge(pr, pw, manifest, handler)

    t_p = threading.Thread(target=cartridge_thread, daemon=True)
    t_p.start()

    host = _policed_host()
    host.attach_cartridge(hr, hw)

    r_hr, r_hw, r_pr, r_pw, r_hs, r_ps = make_conn()
    response = [None]

    def engine():
        w = FrameWriter(r_pw)
        r = FrameReader(r_pr)
        req_id = MessageId.new_uuid()
        w.write(addressed(host, 0, Frame.req(req_id, "cap:cont", b"", "text/plain")))
        w.write(Frame.stream_start(req_id, "arg-0", "media:"))
        w.write(Frame.chunk(req_id, "arg-0", 0, b"payload-data", 0, compute_checksum(b"payload-data")))
        w.write(Frame.stream_end(req_id, "arg-0", 1))
        w.write(Frame.end(req_id))
        frame = read_skipping_notify(r)
        if frame is not None and frame.frame_type == FrameType.END:
            response[0] = frame.payload
        close_socks(r_ps)

    t_eng = threading.Thread(target=engine, daemon=True)
    t_eng.start()

    host.run(r_hr, r_hw)
    cleanup(hs, ps, r_hs, r_ps)
    t_eng.join(timeout=5)
    t_p.join(timeout=5)

    assert response[0] == b"ok"


# TEST419: Cartridge HEARTBEAT handled locally (not forwarded to relay)
def test_419_heartbeat_local_handling():
    manifest = '{"name":"Test","version":"1.0","channel":"release","registry_url":null,"description":"Test","cap_groups":[{"name":"default","caps":[' + IDENTITY_CAP_JSON + ',' + complete_cap_json("cap:hb") + ']}]}'
    hr, hw, pr, pw, hs, ps = make_conn()

    cartridge_done = threading.Event()

    def cartridge_thread():
        def handler(r, w):
            hb_id = MessageId.new_uuid()
            w.write(Frame.heartbeat(hb_id))
            resp = r.read()
            assert resp is not None
            assert resp.frame_type == FrameType.HEARTBEAT
            assert resp.id.to_string() == hb_id.to_string()
            log_id = MessageId.new_uuid()
            w.write(Frame.log(log_id, "info", AttributionClass.INTERNAL, "heartbeat was answered"))
            cartridge_done.set()
        simulate_cartridge(pr, pw, manifest, handler)

    t_p = threading.Thread(target=cartridge_thread, daemon=True)
    t_p.start()

    host = _policed_host()
    host.attach_cartridge(hr, hw)

    r_hr, r_hw, r_pr, r_pw, r_hs, r_ps = make_conn()
    received_types = []

    def engine():
        r = FrameReader(r_pr)
        while True:
            frame = r.read()
            if frame is None:
                break
            received_types.append(frame.frame_type)
            if frame.frame_type == FrameType.LOG:
                break  # Got what we expected

    t_eng = threading.Thread(target=engine, daemon=True)
    t_eng.start()

    def close_relay():
        # Wait for cartridge to send LOG, then give host time to forward it
        cartridge_done.wait(timeout=5.0)
        time.sleep(0.1)  # Small delay for host to forward
        close_socks(r_ps)

    t_close = threading.Thread(target=close_relay, daemon=True)
    t_close.start()

    host.run(r_hr, r_hw)
    cleanup(hs, ps, r_hs, r_ps)
    t_eng.join(timeout=5)
    t_p.join(timeout=5)
    t_close.join(timeout=5)

    for ft in received_types:
        assert ft != FrameType.HEARTBEAT, "heartbeat must not be forwarded to relay"
    assert FrameType.LOG in received_types, "LOG must be forwarded to relay"


# TEST420: Cartridge non-HELLO/non-HB frames forwarded to relay (pass-through)
def test_420_cartridge_frames_forwarded_to_relay():
    manifest = '{"name":"Test","version":"1.0","channel":"release","registry_url":null,"description":"Test","cap_groups":[{"name":"default","caps":[' + IDENTITY_CAP_JSON + ',' + complete_cap_json("cap:fwd") + ']}]}'
    hr, hw, pr, pw, hs, ps = make_conn()

    def cartridge_thread():
        def handler(r, w):
            req = r.read()
            if req is None:
                return
            req_id = req.id
            r.read()  # END
            w.write(Frame.log(req_id, "info", AttributionClass.INTERNAL, "processing"))
            w.write(Frame.stream_start(req_id, "output", "media:"))
            w.write(Frame.chunk(req_id, "output", 0, b"data", 0, compute_checksum(b"data")))
            w.write(Frame.stream_end(req_id, "output", 1))
            w.write(Frame.end(req_id))
        simulate_cartridge(pr, pw, manifest, handler)

    t_p = threading.Thread(target=cartridge_thread, daemon=True)
    t_p.start()

    host = _policed_host()
    host.attach_cartridge(hr, hw)

    r_hr, r_hw, r_pr, r_pw, r_hs, r_ps = make_conn()
    received_types = []

    def engine():
        w = FrameWriter(r_pw)
        r = FrameReader(r_pr)
        req_id = MessageId.new_uuid()
        w.write(addressed(host, 0, Frame.req(req_id, "cap:fwd", b"", "text/plain")))
        w.write(Frame.end(req_id))
        while True:
            frame = r.read()
            if frame is None:
                break
            received_types.append(frame.frame_type)
            if frame.frame_type == FrameType.END:
                break
        close_socks(r_ps)

    t_eng = threading.Thread(target=engine, daemon=True)
    t_eng.start()

    host.run(r_hr, r_hw)
    cleanup(hs, ps, r_hs, r_ps)
    t_eng.join(timeout=5)
    t_p.join(timeout=5)

    type_set = set(received_types)
    assert FrameType.LOG in type_set, "LOG must be forwarded"
    assert FrameType.STREAM_START in type_set, "STREAM_START must be forwarded"
    assert FrameType.CHUNK in type_set, "CHUNK must be forwarded"
    assert FrameType.END in type_set, "END must be forwarded"


# TEST421: Cartridge death updates capability list (caps removed)
def test_421_cartridge_death_updates_caps():
    manifest = '{"name":"Test","version":"1.0","channel":"release","registry_url":null,"description":"Test","cap_groups":[{"name":"default","caps":[' + IDENTITY_CAP_JSON + ',' + complete_cap_json("cap:die") + ']}]}'
    hr, hw, pr, pw, hs, ps = make_conn()

    def cartridge_thread():
        simulate_cartridge(pr, pw, manifest)
        # Die by closing cartridge-side sockets → host sees EOF
        close_socks(ps)

    t_p = threading.Thread(target=cartridge_thread, daemon=True)
    t_p.start()

    host = _policed_host()
    host.attach_cartridge(hr, hw)

    caps = host.capabilities()
    assert caps is not None
    assert b"cap:die" in caps

    r_hr, r_hw, r_pr, r_pw, r_hs, r_ps = make_conn()

    def close_relay():
        time.sleep(1.0)
        close_socks(r_ps)

    t_close = threading.Thread(target=close_relay, daemon=True)
    t_close.start()

    host.run(r_hr, r_hw)

    caps_after = host.capabilities()
    if caps_after is not None:
        parsed = json.loads(caps_after)
        assert len(parsed.get("caps", [])) == 0, "dead cartridge caps must be removed"

    cleanup(hs, ps, r_hs, r_ps)
    t_p.join(timeout=5)
    t_close.join(timeout=5)


# TEST422: Cartridge death sends ERR for all pending requests via relay
def test_422_cartridge_death_sends_err():
    manifest = '{"name":"Test","version":"1.0","channel":"release","registry_url":null,"description":"Test","cap_groups":[{"name":"default","caps":[' + IDENTITY_CAP_JSON + ',' + complete_cap_json("cap:die") + ']}]}'
    hr, hw, pr, pw, hs, ps = make_conn()

    def cartridge_thread():
        def handler(r, w):
            r.read()  # Read REQ
            # Die by closing cartridge-side sockets
            close_socks(ps)
        simulate_cartridge(pr, pw, manifest, handler)

    t_p = threading.Thread(target=cartridge_thread, daemon=True)
    t_p.start()

    host = _policed_host()
    host.attach_cartridge(hr, hw)

    r_hr, r_hw, r_pr, r_pw, r_hs, r_ps = make_conn()
    err_frame = [None]

    def engine():
        w = FrameWriter(r_pw)
        r = FrameReader(r_pr)
        req_id = MessageId.new_uuid()
        w.write(addressed(host, 0, Frame.req(req_id, "cap:die", b"hello", "text/plain")))
        w.write(Frame.end(req_id))
        while True:
            frame = r.read()
            if frame is None:
                break
            if frame.frame_type == FrameType.ERR:
                err_frame[0] = frame
                break
        close_socks(r_ps)

    t_eng = threading.Thread(target=engine, daemon=True)
    t_eng.start()

    host.run(r_hr, r_hw)
    cleanup(hs, ps, r_hs, r_ps)
    t_eng.join(timeout=5)
    t_p.join(timeout=5)

    assert err_frame[0] is not None, "must receive ERR when cartridge dies with pending request"
    assert err_frame[0].error_code() == "CARTRIDGE_DIED"


def _registered_script(host, tmp_path, name, body, cap_urn):
    """A cartridge process registered on ``host`` whose entry is a shell
    script with ``body``, handling ``cap_urn``."""
    entry = tmp_path / name
    entry.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    entry.chmod(0o755)
    host.register_cartridge(str(entry), name, "1.0", CartridgeChannel.RELEASE, None, [{
        "name": "default",
        "caps": [{"urn": cap_urn, "title": "Test", "aliases": [name], "args": []}],
        "adapter_urns": [],
    }])


def _first_err(host, cap_urn):
    """Send the host one REQ for ``cap_urn`` and return the ERR it answers."""
    hr, hw, pr, pw, hs, ps = make_conn()
    err_frame = [None]

    def engine():
        w = FrameWriter(pw)
        r = FrameReader(pr)
        req_id = MessageId.new_uuid()
        w.write(addressed(host, 0, Frame.req(req_id, cap_urn, b"hello", "text/plain")))
        w.write(Frame.end(req_id))
        while True:
            frame = r.read()
            if frame is None or frame.frame_type == FrameType.ERR:
                err_frame[0] = frame
                break
        close_socks(ps)

    t = threading.Thread(target=engine, daemon=True)
    t.start()
    host.run(hr, hw)
    cleanup(hs, ps)
    t.join(timeout=30)
    return err_frame[0]


# TEST8081: what a cartridge writes on stderr is logged at debug as it comes,
# and a start that fails its handshake quotes it: here a cartridge that says
# why on stderr and exits before its HELLO.
def test_8081_a_failed_handshake_quotes_the_cartridges_stderr(tmp_path, caplog):
    from capdag.bifaci import cartridge_log

    host = _policed_host()
    _registered_script(host, tmp_path, "broken", "echo 'the model file is missing' >&2\nexit 3\n", "cap:broken")
    with caplog.at_level(logging.DEBUG, logger=cartridge_log.HOST_LOGGER):
        err = _first_err(host, "cap:broken")
    assert err is not None and err.error_code() == "CARTRIDGE_UNAVAILABLE", err
    assert "HELLO failed" in err.error_message(), err.error_message()
    assert "stderr:\nthe model file is missing" in err.error_message(), err.error_message()
    assert any(
        r.levelno == logging.DEBUG and "the model file is missing" in r.getMessage() for r in caplog.records
    ), [r.getMessage() for r in caplog.records]


# TEST1714: a cartridge that ends while it starts, before it greets its host,
# is said to have: the request that started it is answered
# CARTRIDGE_UNAVAILABLE with how the process ended and what it wrote on
# stderr, and the failure is recorded against the cartridge and advertised.
def test_1714_a_cartridge_that_ends_while_starting_answers_its_request_with_how(tmp_path):
    host = _policed_host()
    _registered_script(host, tmp_path, "endingcartridge", "echo 'the model file is missing' >&2\nexit 3\n", "cap:ending")
    answer = _first_err(host, "cap:ending")
    assert answer is not None, "the request that started it is answered"
    assert answer.error_code() == "CARTRIDGE_UNAVAILABLE", answer
    message = answer.error_message()
    assert "ended while starting (exit code 3)" in message, message
    assert "stderr:\nthe model file is missing" in message, message
    advertised = host._build_installed_cartridge_identities()
    assert len(advertised) == 1, advertised
    error = advertised[0]["attachment_error"]
    assert error["kind"] == CartridgeAttachmentErrorKind.HANDSHAKE_FAILED.value, error
    assert error["message"] == message, "the inventory says what the request was told"


# TEST25066: a cartridge being started holds nothing else up. While one that
# never greets its host is waited for, a request to another is answered; and when
# the host ends, the one being started ends with it.
def test_25066_a_cartridge_being_started_holds_no_other_request_up(tmp_path):
    host = _policed_host()
    started = tmp_path / "started"
    _registered_script(host, tmp_path, "silentcartridge", f"echo $$ > '{started}'\nexec sleep 300\n", "cap:silent")
    _registered_script(host, tmp_path, "endingcartridge", "exit 3\n", "cap:ending")
    hr, hw, pr, pw, hs, ps = make_conn()
    running = threading.Thread(target=lambda: host.run(hr, hw), daemon=True)
    running.start()
    w, answers = FrameWriter(pw), queue.Queue()

    def engine():
        r = FrameReader(pr)
        while (frame := r.read()) is not None:
            if frame.frame_type == FrameType.ERR:
                answers.put(frame)

    threading.Thread(target=engine, daemon=True).start()
    ids = [MessageId.new_uuid(), MessageId.new_uuid()]
    for idx, cap in enumerate(("cap:silent", "cap:ending")):
        w.write(addressed(host, idx, Frame.req(ids[idx], cap, b"", "text/plain")))
    answer = answers.get(timeout=10)
    assert answer.id == ids[1], "the silent one's own request goes on waiting"
    assert answers.empty()

    process = host._cartridges[0].process
    assert process.pid == int(started.read_text())
    close_socks(ps)
    running.join(timeout=10)
    assert not running.is_alive(), "a host whose relay has closed does not wait for a start"
    process.wait(timeout=5)  # the one being started ended with its host
    cleanup(hs, ps)


# TEST8082: a cartridge that dies while it handles a request is reported with
# what it wrote on stderr as it went: here one that ends its process as a
# native library's abort would.
def test_8082_a_cartridges_death_quotes_its_stderr(tmp_path):
    import sys

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script = tmp_path / "dier.py"
    script.write_text(
        "import os, sys\n"
        f"sys.path.insert(0, {root!r})\n"
        "from tests.test_cartridge_host import simulate_cartridge\n"
        "from tests.definitions import IDENTITY_CAP_JSON, complete_cap_json\n"
        "manifest = ('{\"name\":\"dier\",\"version\":\"1.0\",\"channel\":\"release\",\"registry_url\":null,'\n"
        "            '\"description\":\"Test\",\"cap_groups\":[{\"name\":\"default\",\"caps\":['\n"
        "            + IDENTITY_CAP_JSON + ',' + complete_cap_json('cap:die') + ']}]}')\n"
        "def handler(reader, writer):\n"
        "    reader.read()\n"
        "    sys.stderr.write('the native library aborted\\n')\n"
        "    sys.stderr.flush()\n"
        "    os._exit(101)\n"
        "simulate_cartridge(sys.stdin.buffer, sys.stdout.buffer, manifest, handler)\n",
        encoding="utf-8",
    )
    host = _policed_host()
    _registered_script(host, tmp_path, "dier", f"exec '{sys.executable}' '{script}'\n", "cap:die")
    err = _first_err(host, "cap:die")
    assert err is not None and err.error_code() == "CARTRIDGE_DIED", err and err.error_message()
    assert "the native library aborted" in err.error_message(), err.error_message()


def _die_mid_frame(tmp_path, monkeypatch, how):
    """Run a real cartridge process that dies part way through a frame the way
    ``how`` says (tests/fixtures/dying_cartridge.py), with a request pending on
    it, and return the ERR the host answered that request with."""
    import sys
    from pathlib import Path

    import capdag

    manifest = (
        '{"name":"Dying","version":"1.0","channel":"release","registry_url":null,'
        '"description":"Test","cap_groups":[{"name":"default","caps":['
        + IDENTITY_CAP_JSON + "," + complete_cap_json("cap:die") + "]}]}"
    )
    script = Path(__file__).parent / "fixtures" / "dying_cartridge.py"
    if sys.platform == "win32":
        entry = tmp_path / "dying.cmd"
        entry.write_text(f'@"{sys.executable}" "{script}"\r\n', encoding="utf-8")
    else:
        entry = tmp_path / "dying"
        entry.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}"\n', encoding="utf-8")
        entry.chmod(0o755)
    package_root = str(Path(capdag.__file__).resolve().parent.parent)
    monkeypatch.setenv(
        "PYTHONPATH", os.pathsep.join(filter(None, [package_root, os.environ.get("PYTHONPATH")]))
    )
    monkeypatch.setenv("CAPDAG_TEST_DIE_HOW", how)
    monkeypatch.setenv("CAPDAG_TEST_DIE_MANIFEST", manifest)

    host = _policed_host()
    host.register_cartridge(
        str(entry), "dying", "0.0.0", CartridgeChannel.RELEASE, None,
        json.loads(manifest)["cap_groups"],
    )

    r_hr, r_hw, r_pr, r_pw, r_hs, r_ps = make_conn()
    err_frame = [None]

    def engine():
        w = FrameWriter(r_pw)
        r = FrameReader(r_pr)
        req_id = MessageId.new_uuid()
        w.write(addressed(host, 0, Frame.req(req_id, "cap:die", b"", "text/plain")))
        w.write(Frame.end(req_id))
        while True:
            frame = r.read()
            if frame is None:
                break
            if frame.frame_type == FrameType.ERR:
                err_frame[0] = frame
                break
        close_socks(r_ps)

    t_eng = threading.Thread(target=engine, daemon=True)
    t_eng.start()
    host.run(r_hr, r_hw)
    cleanup(r_hs, r_ps)
    t_eng.join(timeout=10)

    err = err_frame[0]
    assert err is not None, "the request the dead cartridge held must be answered"
    assert err.error_code() == "CARTRIDGE_DIED"
    message = err.error_message()
    assert str(entry) in message, f"the death names the cartridge: {message}"
    assert "reading its output failed: Unexpected end of stream" in message, message
    assert "still running" not in message, f"the process had exited: {message}"
    assert f"stderr:\ndying cartridge is dying: {how}" in message, message
    return message


# TEST13210: a cartridge that writes part of a frame and exits is reported with
# the read error the host saw and the code it exited with — not only as having
# died, and never as still running.
def test_13210_a_cartridge_that_exits_mid_frame_is_reported_with_its_read_error_and_exit_code(
    tmp_path, monkeypatch
):
    message = _die_mid_frame(tmp_path, monkeypatch, "exit:3")
    assert "exited unexpectedly (exit code 3)" in message, message


# TEST13211: a cartridge that aborts mid-frame is reported with the read error
# and how the process ended: on Unix the signal that killed it. A Python
# process that aborts on Windows exits with code 3 (os.abort).
def test_13211_a_cartridge_that_aborts_mid_frame_is_reported_with_its_signal(tmp_path, monkeypatch):
    import sys

    message = _die_mid_frame(tmp_path, monkeypatch, "abort")
    if sys.platform == "win32":
        assert "exited unexpectedly (exit code 3)" in message, message
    else:
        assert "killed by signal 6 (SIGABRT)" in message, message


# TEST13212: a Windows process's exit code is told apart: a crash names the
# exception it ended with, a process the loader could not start names the
# status that stopped it, and any other code is the program's own, shown
# signed and in hex when its high bit is set.
def test_13212_a_windows_exit_code_names_its_exception():
    from capdag.bifaci.host_runtime import describe_windows_exit_code

    assert describe_windows_exit_code(0xC0000409) == "exception 0xC0000409 (STATUS_STACK_BUFFER_OVERRUN)"
    assert describe_windows_exit_code(0xC0000005) == "exception 0xC0000005 (STATUS_ACCESS_VIOLATION)"
    assert describe_windows_exit_code(0xC0000135) == "status 0xC0000135 (STATUS_DLL_NOT_FOUND)"
    assert describe_windows_exit_code(0xFFFFFFFF) == "exit code -1 (0xFFFFFFFF)"
    assert describe_windows_exit_code(3) == "exit code 3"
    assert describe_windows_exit_code(0) == "exit code 0"


# TEST423: Multiple cartridges registered with distinct caps route independently
def test_423_multi_cartridge_distinct_caps():
    manifest_a = '{"name":"A","version":"1.0","channel":"release","registry_url":null,"description":"Test","cap_groups":[{"name":"default","caps":[' + IDENTITY_CAP_JSON + ',' + complete_cap_json("cap:alpha") + ']}]}'
    manifest_b = '{"name":"B","version":"1.0","channel":"release","registry_url":null,"description":"Test","cap_groups":[{"name":"default","caps":[' + IDENTITY_CAP_JSON + ',' + complete_cap_json("cap:beta") + ']}]}'

    hr_a, hw_a, pr_a, pw_a, hs_a, ps_a = make_conn()
    hr_b, hw_b, pr_b, pw_b, hs_b, ps_b = make_conn()

    def cartridge_a():
        def handler(r, w):
            req = r.read()
            if req is None:
                return
            while True:
                f = r.read()
                if f is None or f.frame_type == FrameType.END:
                    break
            w.write(Frame.end(req.id, b"from-A"))
        simulate_cartridge(pr_a, pw_a, manifest_a, handler)

    def cartridge_b():
        def handler(r, w):
            req = r.read()
            if req is None:
                return
            while True:
                f = r.read()
                if f is None or f.frame_type == FrameType.END:
                    break
            w.write(Frame.end(req.id, b"from-B"))
        simulate_cartridge(pr_b, pw_b, manifest_b, handler)

    t_a = threading.Thread(target=cartridge_a, daemon=True)
    t_b = threading.Thread(target=cartridge_b, daemon=True)
    t_a.start()
    t_b.start()

    host = _policed_host()
    host.attach_cartridge(hr_a, hw_a)
    host.attach_cartridge(hr_b, hw_b)

    r_hr, r_hw, r_pr, r_pw, r_hs, r_ps = make_conn()
    responses = {}
    lock = threading.Lock()

    def engine():
        w = FrameWriter(r_pw)
        r = FrameReader(r_pr)
        alpha_id = MessageId.new_uuid()
        w.write(addressed(host, 0, Frame.req(alpha_id, "cap:alpha", b"", "text/plain")))
        w.write(Frame.end(alpha_id))
        beta_id = MessageId.new_uuid()
        w.write(addressed(host, 1, Frame.req(beta_id, "cap:beta", b"", "text/plain")))
        w.write(Frame.end(beta_id))
        for _ in range(2):
            frame = read_skipping_notify(r)
            if frame is None:
                break
            if frame.frame_type == FrameType.END:
                id_str = frame.id.to_string()
                with lock:
                    if id_str == alpha_id.to_string():
                        responses["alpha"] = frame.payload
                    elif id_str == beta_id.to_string():
                        responses["beta"] = frame.payload
        close_socks(r_ps)

    t_eng = threading.Thread(target=engine, daemon=True)
    t_eng.start()

    host.run(r_hr, r_hw)
    cleanup(hs_a, ps_a, hs_b, ps_b, r_hs, r_ps)
    t_eng.join(timeout=5)
    t_a.join(timeout=5)
    t_b.join(timeout=5)

    with lock:
        assert responses.get("alpha") == b"from-A"
        assert responses.get("beta") == b"from-B"


_STAMP_CAP = 'cap:in="media:void";stamp;out="media:void"'


def _stamper_manifest(name: str) -> str:
    """A cartridge named ``name`` serving identity and the stamp cap."""
    return (
        '{"name":"' + name + '","version":"1.0","channel":"release","registry_url":null,'
        '"description":"Test","cap_groups":[{"name":"default","caps":['
        + IDENTITY_CAP_JSON + ',' + complete_cap_json(_STAMP_CAP) + ']}]}'
    )


# TEST7421: a host carrying two cartridges that serve one cap delivers a call
# to the cartridge the switch addressed it to, the second attached here; the
# first, which serves the cap too, is sent nothing.
def test_7421_a_call_is_delivered_to_the_addressed_one_of_two_cartridges_serving_its_cap():
    seen = []
    seen_lock = threading.Lock()

    def stamper(name, read, write):
        def handler(r, w):
            while True:
                frame = r.read()
                if frame is None:
                    return
                if frame.frame_type != FrameType.REQ:
                    continue
                with seen_lock:
                    seen.append(name)
                while True:
                    f = r.read()
                    if f is None or f.frame_type == FrameType.END:
                        break
                w.write(Frame.end(frame.id, name.encode()))
        simulate_cartridge(read, write, _stamper_manifest(name), handler)

    hr_a, hw_a, pr_a, pw_a, hs_a, ps_a = make_conn()
    hr_b, hw_b, pr_b, pw_b, hs_b, ps_b = make_conn()
    t_a = threading.Thread(target=stamper, args=("stamper-a", pr_a, pw_a), daemon=True)
    t_b = threading.Thread(target=stamper, args=("stamper-b", pr_b, pw_b), daemon=True)
    t_a.start()
    t_b.start()

    host = _policed_host()
    host.attach_cartridge(hr_a, hw_a)
    host.attach_cartridge(hr_b, hw_b)

    r_hr, r_hw, r_pr, r_pw, r_hs, r_ps = make_conn()
    answered = [None]

    def engine():
        w = FrameWriter(r_pw)
        r = FrameReader(r_pr)
        req_id = MessageId.new_uuid()
        w.write(addressed(host, 1, Frame.req(req_id, _STAMP_CAP, b"", "text/plain")))
        w.write(Frame.end(req_id))
        frame = read_skipping_notify(r)
        if frame is not None and frame.frame_type == FrameType.END:
            answered[0] = frame.payload
        close_socks(r_ps)

    t_eng = threading.Thread(target=engine, daemon=True)
    t_eng.start()

    host.run(r_hr, r_hw)
    cleanup(hs_a, ps_a, hs_b, ps_b, r_hs, r_ps)
    t_eng.join(timeout=5)
    t_a.join(timeout=5)
    t_b.join(timeout=5)

    assert answered[0] == b"stamper-b", "the addressed cartridge answers"
    with seen_lock:
        assert seen == ["stamper-b"], f"only the addressed cartridge is sent the call: {seen}"


# TEST7423: a host delivers only calls addressed to a cartridge it carries. A
# REQ addressed to one it does not carry is answered CARTRIDGE_NOT_FOUND naming
# it; a REQ naming no cartridge, or naming one in words that are no address,
# did not come from a switch and is answered PROTOCOL_VIOLATION (internal).
# None of them reaches the cartridge, and the host serves on.
def test_7423_a_host_refuses_a_call_addressed_to_no_cartridge_it_carries():
    from dataclasses import replace

    delivered = []

    def cartridge_thread():
        def handler(r, w):
            while True:
                frame = r.read()
                if frame is None:
                    return
                if frame.frame_type == FrameType.REQ:
                    delivered.append(frame)
        simulate_cartridge(pr, pw, _stamper_manifest("stamper"), handler)

    hr, hw, pr, pw, hs, ps = make_conn()
    t_p = threading.Thread(target=cartridge_thread, daemon=True)
    t_p.start()

    host = _policed_host()
    host.attach_cartridge(hr, hw)
    elsewhere = replace(address_of(host, 0), sha256="f" * 64)

    r_hr, r_hw, r_pr, r_pw, r_hs, r_ps = make_conn()
    answers = []

    def engine():
        w = FrameWriter(r_pw)
        r = FrameReader(r_pr)
        misaddressed = Frame.req(MessageId.new_uuid(), _STAMP_CAP, b"", "text/plain")
        elsewhere.stamp(misaddressed)
        unaddressed = Frame.req(MessageId.new_uuid(), _STAMP_CAP, b"", "text/plain")
        malformed = Frame.req(MessageId.new_uuid(), _STAMP_CAP, b"", "text/plain")
        malformed.meta = {TARGET_CARTRIDGE_META: "stamper"}
        for req in (misaddressed, unaddressed, malformed):
            w.write(req)
            answers.append((req.id, read_skipping_notify(r)))
        close_socks(r_ps)

    t_eng = threading.Thread(target=engine, daemon=True)
    t_eng.start()

    host.run(r_hr, r_hw)
    t_eng.join(timeout=5)
    cleanup(hs, ps, r_hs, r_ps)
    t_p.join(timeout=5)

    assert len(answers) == 3, f"the host answers each and serves on: {answers}"
    expected = [
        ("CARTRIDGE_NOT_FOUND", AttributionClass.ENVIRONMENT, "f" * 64),
        ("PROTOCOL_VIOLATION", AttributionClass.INTERNAL, "names no cartridge"),
        ("PROTOCOL_VIOLATION", AttributionClass.INTERNAL, "is not a map"),
    ]
    for (rid, frame), (code, attribution, words) in zip(answers, expected):
        assert frame is not None and frame.frame_type == FrameType.ERR, frame
        assert frame.id == rid
        assert frame.error_code() == code
        assert frame.attribution_class() is attribution
        assert words in frame.error_message(), frame.error_message()
    assert delivered == [], f"no call reaches the cartridge, but {[f.cap for f in delivered]} did"


# TEST7425: two artifacts of one identity on one host cannot be addressed
# apart, so the host attaches neither: each carries the attachment error
# Duplicate, naming the identity and where each is, and neither's caps are
# advertised. A call addressed to that identity is refused CARTRIDGE_REFUSED
# with those words and reaches neither. When one of them leaves, the other is
# attached again.
def test_7425_two_artifacts_of_one_identity_on_a_host_are_both_left_unattached(tmp_path):
    caps = [{"name": "default", "caps": [json.loads(IDENTITY_CAP_JSON)], "adapter_urns": []}]
    first, second, other = tmp_path / "first", tmp_path / "second", tmp_path / "other"
    for directory, name, contents in ((first, "twin", b"one artifact"), (second, "twin", b"one artifact"),
                                      (other, "other", b"another artifact")):
        directory.mkdir()
        (directory / name).write_bytes(contents)

    host = _policed_host()

    def register(directory, name):
        host.register_cartridge_dir(
            str(directory / name), None, str(directory), name, CartridgeChannel.RELEASE, None, "1.0.0", caps, None,
        )

    def inventory():
        with host._lock:
            return host._build_installed_cartridge_identities()

    register(first, "twin")
    register(other, "other")
    assert all(record.get("attachment_error") is None for record in inventory()), (
        "one artifact of an identity is attached"
    )
    register(second, "twin")

    records = inventory()
    twins = [record for record in records if record["id"] == "twin"]
    assert len(twins) == 2, "both artifacts stay in the inventory"
    address = CartridgeAddress(
        registry_url=None, channel=CartridgeChannel.RELEASE, id="twin", version="1.0.0",
        sha256=twins[0]["sha256"],
    )
    for twin in twins:
        error = twin.get("attachment_error")
        assert error is not None, "a twin is not attached"
        assert error["kind"] == CartridgeAttachmentErrorKind.DUPLICATE.value
        assert str(address) in error["message"], error["message"]
        for directory in (first, second):
            assert str(directory) in error["message"], error["message"]
        assert twin.get("cap_groups", []) == [], "a twin advertises no caps"
    assert next(r for r in records if r["id"] == "other").get("attachment_error") is None, (
        "a cartridge of another identity is attached"
    )
    refusal = twins[0]["attachment_error"]["message"]

    r_hr, r_hw, r_pr, r_pw, r_hs, r_ps = make_conn()
    answer = [None]

    def engine():
        w = FrameWriter(r_pw)
        r = FrameReader(r_pr)
        req = Frame.req(MessageId.new_uuid(), CAP_IDENTITY, b"", "text/plain")
        address.stamp(req)
        w.write(req)
        answer[0] = (req.id, read_skipping_notify(r))
        close_socks(r_ps)

    t_eng = threading.Thread(target=engine, daemon=True)
    t_eng.start()
    host.run(r_hr, r_hw)
    t_eng.join(timeout=5)
    cleanup(r_hs, r_ps)

    rid, frame = answer[0]
    assert frame is not None and frame.frame_type == FrameType.ERR, frame
    assert frame.id == rid
    assert frame.error_code() == "CARTRIDGE_REFUSED"
    assert frame.error_message() == refusal

    # One leaves: the other is attached again.
    with host._lock:
        leaving = next(c for c in host._cartridges if c.cartridge_dir == str(second))
        leaving.removed = True
        host._refuse_duplicates_locked()
    twins = [record for record in inventory() if record["id"] == "twin"]
    assert len(twins) == 1
    assert twins[0].get("attachment_error") is None, "the one left is attached"
    assert twins[0].get("cap_groups"), "and advertises its caps"


# TEST424: Concurrent requests to the same cartridge are handled independently
def test_424_concurrent_requests_same_cartridge():
    manifest = '{"name":"Test","version":"1.0","channel":"release","registry_url":null,"description":"Test","cap_groups":[{"name":"default","caps":[' + IDENTITY_CAP_JSON + ',' + complete_cap_json("cap:conc") + ']}]}'
    hr, hw, pr, pw, hs, ps = make_conn()

    def cartridge_thread():
        def handler(r, w):
            req_ids = []
            req0 = r.read()
            if req0 is None:
                return
            req_ids.append(req0.id)
            r.read()  # END 0
            req1 = r.read()
            if req1 is None:
                return
            req_ids.append(req1.id)
            r.read()  # END 1
            w.write(Frame.end(req_ids[0], b"response-0"))
            w.write(Frame.end(req_ids[1], b"response-1"))
        simulate_cartridge(pr, pw, manifest, handler)

    t_p = threading.Thread(target=cartridge_thread, daemon=True)
    t_p.start()

    host = _policed_host()
    host.attach_cartridge(hr, hw)

    r_hr, r_hw, r_pr, r_pw, r_hs, r_ps = make_conn()
    responses = {}
    lock = threading.Lock()

    def engine():
        w = FrameWriter(r_pw)
        r = FrameReader(r_pr)
        id0 = MessageId.new_uuid()
        id1 = MessageId.new_uuid()
        w.write(addressed(host, 0, Frame.req(id0, "cap:conc", b"", "text/plain")))
        w.write(Frame.end(id0))
        w.write(addressed(host, 0, Frame.req(id1, "cap:conc", b"", "text/plain")))
        w.write(Frame.end(id1))
        for _ in range(2):
            frame = read_skipping_notify(r)
            if frame is None:
                break
            if frame.frame_type == FrameType.END:
                id_str = frame.id.to_string()
                with lock:
                    if id_str == id0.to_string():
                        responses["0"] = frame.payload
                    elif id_str == id1.to_string():
                        responses["1"] = frame.payload
        close_socks(r_ps)

    t_eng = threading.Thread(target=engine, daemon=True)
    t_eng.start()

    host.run(r_hr, r_hw)
    cleanup(hs, ps, r_hs, r_ps)
    t_eng.join(timeout=5)
    t_p.join(timeout=5)

    with lock:
        assert responses.get("0") == b"response-0"
        assert responses.get("1") == b"response-1"


def _aggregate_cap_urns(capabilities_json: bytes) -> List[str]:
    """Walk the new wire shape (`installed_cartridges[*].cap_groups[*].caps[*].urn`)
    and return the flat list of cap URN strings the host is advertising."""
    payload = json.loads(capabilities_json)
    out: List[str] = []
    for ic in payload.get("installed_cartridges", []):
        for group in ic.get("cap_groups", []):
            for cap in group.get("caps", []):
                out.append(cap["urn"])
    return out


# TEST6623: Cartridge death keeps caps advertised for on-demand respawn.
def test_6623_cartridge_death_keeps_known_caps_advertised():
    host = _policed_host()
    cap_groups = [{
        "name": "default",
        "caps": [
            {"urn": "cap:effect=none", "title": "Identity", "aliases": ["identity"], "args": []},
            {
                "urn": 'cap:in="media:document;ext=pdf";thumbnail;out="media:ext=png;image"',
                "title": "Thumbnail",
                "aliases": ["thumbnail"],
                "args": [],
            },
        ],
        "adapter_urns": [],
    }]
    register_temp_cartridge(host, "cartridge", cap_groups)

    with host._lock:
        host._cartridges[0].running = True
        host._cartridges[0].generation = 1

    from capdag.bifaci.host_runtime import _StreamEnd

    relay_writer = FrameWriter(io.BytesIO())
    host._handle_cartridge_death(0, 1, _StreamEnd.closed(), relay_writer)

    # Inventory advertised to the engine: same cap_groups, carried under the
    # cartridge's real (binary-hash) identity. Advertisement is identity-gated,
    # so the cartridge appears because it has a resolvable identity.
    caps = _aggregate_cap_urns(host.capabilities())
    assert CAP_IDENTITY in caps
    assert any("thumbnail" in cap for cap in caps)


# TEST8067: a delayed reader death from a retired process generation cannot
# tear down the replacement occupying the same cartridge slot. The current
# generation still performs the real death transition.
def test_8067_stale_reader_death_cannot_kill_replacement_generation():
    host = _policed_host()
    register_temp_cartridge(host, "cartridge", [{
        "name": "default",
        "caps": [{
            "urn": "cap:effect=none",
            "title": "Identity",
            "aliases": ["identity"],
            "args": [],
        }],
        "adapter_urns": [],
    }])
    with host._lock:
        cartridge = host._cartridges[0]
        cartridge.running = True
        cartridge.generation = 7

    from capdag.bifaci.host_runtime import _StreamEnd

    relay_writer = FrameWriter(io.BytesIO())
    host._handle_cartridge_death(0, 6, _StreamEnd.closed(), relay_writer)
    with host._lock:
        assert host._cartridges[0].running
        assert host._cartridges[0].generation == 7

    host._handle_cartridge_death(0, 7, _StreamEnd.closed(), relay_writer)
    with host._lock:
        assert not host._cartridges[0].running
        assert host._cartridges[0].generation == 8


# TEST662: rebuild_capabilities includes non-running cartridges' caps (each cartridge's `cap_groups` is the source of truth, regardless of whether its process has been spawned yet).
def test_662_rebuild_capabilities_includes_non_running_cartridges():
    host = _policed_host()
    register_temp_cartridge(host, "cartridge1", [{
        "name": "default",
        "caps": [
            {"urn": "cap:effect=none", "title": "Identity", "aliases": ["identity"], "args": []},
            {"urn": 'cap:in="media:document;ext=pdf";extract;out="media:text"', "title": "Extract", "aliases": ["extract"], "args": []},
        ],
        "adapter_urns": [],
    }])
    register_temp_cartridge(host, "cartridge2", [{
        "name": "default",
        "caps": [
            {"urn": "cap:effect=none", "title": "Identity", "aliases": ["identity"], "args": []},
            {"urn": 'cap:in="media:image";ocr;out="media:text"', "title": "OCR", "aliases": ["ocr"], "args": []},
        ],
        "adapter_urns": [],
    }])

    with host._lock:
        host._rebuild_capabilities()

    caps = _aggregate_cap_urns(host.capabilities())
    assert CAP_IDENTITY in caps
    assert any("extract" in cap for cap in caps)
    assert any("ocr" in cap for cap in caps)


# TEST663: Cartridge with hello_failed is permanently removed from capabilities
def test_663_hello_failed_cartridge_removed_from_capabilities():
    host = _policed_host()
    register_temp_cartridge(host, "broken", [{
        "name": "default",
        "caps": [
            {"urn": "cap:effect=none", "title": "Identity", "aliases": ["identity"], "args": []},
            {"urn": 'cap:in="media:void";broken;out="media:void"', "title": "Broken", "aliases": ["broken"], "args": []},
        ],
        "adapter_urns": [],
    }])

    with host._lock:
        host._cartridges[0].hello_failed = True
        host._rebuild_capabilities()

    caps_json = host.capabilities()
    if caps_json is not None:
        caps = _aggregate_cap_urns(caps_json)
        assert not any("broken" in cap for cap in caps)


# TEST664: Running cartridge uses manifest caps; the post-HELLO
# cap_groups overwrite the registration-time ones.
def test_664_running_cartridge_uses_manifest_caps():
    host = _policed_host()
    register_temp_cartridge(host, "path", [{
        "name": "default",
        "caps": [
            {"urn": "cap:effect=none", "title": "Identity", "aliases": ["identity"], "args": []},
            {"urn": 'cap:in="media:document;ext=pdf";extract;out="media:text"', "title": "Extract", "aliases": ["extract"], "args": []},
        ],
        "adapter_urns": [],
    }])

    with host._lock:
        cartridge = host._cartridges[0]
        cartridge.running = True
        # Simulate post-HELLO refresh — manifest cap_groups overwrite
        # the registration-time groups.
        cartridge.cap_groups = [{
            "name": "default",
            "caps": [
                {"urn": "cap:effect=none", "title": "Identity", "aliases": ["identity"], "args": []},
                {"urn": 'cap:in="media:text";uppercase;out="media:text"', "title": "Uppercase", "aliases": ["uppercase"], "args": []},
            ],
            "adapter_urns": [],
        }]
        host._rebuild_capabilities()

    caps = _aggregate_cap_urns(host.capabilities())
    assert any("uppercase" in cap for cap in caps)
    assert not any("extract" in cap for cap in caps)


# TEST665: The advertised caps aggregate every healthy cartridge — attached/running cartridges contribute their post-HELLO cap_groups, registered-but-not-yet-spawned cartridges contribute their probe-time cap_groups. Both flow through the same `cap_urns()` view.
def test_665_advertised_caps_mixed_running_and_non_running():
    host = _policed_host()
    register_temp_cartridge(host, "running", [{
        "name": "default",
        "caps": [
            {"urn": "cap:effect=none", "title": "Identity", "aliases": ["identity"], "args": []},
            {"urn": 'cap:in="media:void";stale;out="media:void"', "title": "Stale", "aliases": ["stale"], "args": []},
        ],
        "adapter_urns": [],
    }])
    register_temp_cartridge(host, "stopped", [{
        "name": "default",
        "caps": [
            {"urn": "cap:effect=none", "title": "Identity", "aliases": ["identity"], "args": []},
            {"urn": 'cap:in="media:image";ocr;out="media:text"', "title": "OCR", "aliases": ["ocr"], "args": []},
        ],
        "adapter_urns": [],
    }])

    with host._lock:
        # Simulate post-HELLO: running cartridge replaces its
        # registration-time cap_groups with the manifest's cap_groups.
        host._cartridges[0].running = True
        host._cartridges[0].cap_groups = [{
            "name": "default",
            "caps": [
                {"urn": "cap:effect=none", "title": "Identity", "aliases": ["identity"], "args": []},
                {"urn": 'cap:in="media:text";running-op;out="media:text"', "title": "RunningOp", "aliases": ["running-op"], "args": []},
            ],
            "adapter_urns": [],
        }]
        host._rebuild_capabilities()

    advertised = _aggregate_cap_urns(host.capabilities())
    assert any("running-op" in cap for cap in advertised)
    assert not any("stale" in cap for cap in advertised)
    assert any("ocr" in cap for cap in advertised)


# TEST1871: SyncRoster updates the LIVE host inventory in place — the engine sees an added registered-dir cartridge via a fresh RelayNotify without reconnecting, and a subsequent empty sync removes it. This is the macOS-XPC `syncDiscoveryOutcomes` parity path the daemon uses after a registry verdict flips a held cartridge to Listed.
def test_1871_sync_roster_adds_and_removes_registered_dir_live(tmp_path):
    from capdag.bifaci.host_runtime import RegisteredDirSpec
    from capdag.bifaci.cartridge_repo import CartridgeChannel

    # A valid registered-dir cartridge (hashable dir + cartridge.json).
    (tmp_path / "cartridge.json").write_text(
        '{"name":"latejoiner","version":"1.0.0","channel":"release","registry_url":null,'
        '"entry":"bin","installed_at":"2026-01-01T00:00:00Z","installed_from":"dev"}',
        encoding="utf-8",
    )
    entry = tmp_path / "bin"
    entry.write_text("#!/bin/sh\n", encoding="utf-8")

    host = _policed_host()
    handle = host.process_handle()

    # Relay pipe: the engine side reads RelayNotify frames the host emits.
    relay_host_read, relay_host_write, engine_read, engine_write, relay_host_socks, engine_socks = make_conn()

    def read_notify_ids(reader):
        """Read the next RelayNotify and return the advertised cartridge ids."""
        while True:
            frame = reader.read()
            if frame is None:
                return None
            if frame.frame_type != FrameType.RELAY_NOTIFY:
                continue
            manifest = frame.relay_notify_manifest()
            payload = json.loads(manifest)
            return [c["id"] for c in payload.get("installed_cartridges", [])]

    result = {}

    def engine():
        r = FrameReader(engine_read)

        # Initial RelayNotify (empty roster).
        result["initial"] = read_notify_ids(r)

        # Add the cartridge live.
        handle.sync_roster([
            RegisteredDirSpec(
                entry_point=str(entry),
                interpreter=None,
                version_dir=str(tmp_path),
                id="latejoiner",
                channel=CartridgeChannel.RELEASE,
                registry_url=None,
                version="1.0.0",
                cap_groups=[{
                    "name": "default",
                    "caps": [{
                        "urn": 'cap:in="media:void";late;out="media:void"',
                        "title": "Late",
                        "aliases": ["late"],
                        "args": [],
                    }],
                    "adapter_urns": [],
                }],
                bundle_sha256=None,
            )
        ])
        result["after_add"] = read_notify_ids(r)

        # Remove it again (empty roster).
        handle.sync_roster([])
        result["after_remove"] = read_notify_ids(r)

        close_socks(engine_socks)

    t_eng = threading.Thread(target=engine, daemon=True)
    t_eng.start()

    host.run(relay_host_read, relay_host_write)
    cleanup(relay_host_socks, engine_socks)
    t_eng.join(timeout=5)

    assert result.get("initial") is not None, "must receive the initial RelayNotify"
    assert "latejoiner" not in result["initial"], (
        f"cartridge must be absent before the sync; got {result['initial']}"
    )
    assert "latejoiner" in result["after_add"], (
        f"SyncRoster must add the cartridge to the live inventory; got {result['after_add']}"
    )
    assert "latejoiner" not in result["after_remove"], (
        f"an empty SyncRoster must retire the cartridge; got {result['after_remove']}"
    )


# TEST7089: A cartridge whose HELLO permanently failed stays IN the inventory
# advertisement carrying a handshake_failed attachment error and no cap
# groups — failure is named, never silently absent; a roster-retired
# cartridge disappears entirely.
def test_7089_hello_failed_stays_in_inventory_with_error(tmp_path):
    from capdag.bifaci.relay_switch import (
        CartridgeAttachmentError,
        CartridgeAttachmentErrorKind,
        InstalledCartridgeRecord,
    )

    (tmp_path / "cartridge.json").write_text(
        '{"name":"stalecart","version":"1.0.0","channel":"release","registry_url":null,'
        '"entry":"bin","installed_at":"2026-01-01T00:00:00Z","installed_from":"dev"}',
        encoding="utf-8",
    )
    entry = tmp_path / "bin"
    entry.write_text("#!/bin/sh\n", encoding="utf-8")

    host = _policed_host()
    host.register_cartridge_dir(
        str(entry),
        None,
        str(tmp_path),
        "stalecart",
        CartridgeChannel.RELEASE,
        None,
        "1.0.0",
        [],
        None,
    )

    # Healthy (never spawned): advertised without an attachment error.
    with host._lock:
        records = host._build_installed_cartridge_identities()
    assert len(records) == 1
    assert records[0].get("attachment_error") is None

    # HELLO permanently fails (e.g. a pre-v4 binary rejected by the version
    # check): the record STAYS, carrying the failure — the UI must always be
    # able to name why a cartridge is not serving.
    with host._lock:
        host._cartridges[0].hello_failed = True
        records = host._build_installed_cartridge_identities()
    assert len(records) == 1, (
        "a hello-failed cartridge must remain in the inventory (never silent)"
    )
    record = records[0]
    assert record["id"] == "stalecart"
    assert record.get("cap_groups", []) == [], "failed ⇒ never routable"
    error = record.get("attachment_error")
    assert error is not None, "failure must be named on the record"
    assert error["kind"] == CartridgeAttachmentErrorKind.HANDSHAKE_FAILED.value, (
        "the failure kind identifies the handshake as the cause"
    )

    # Static inventory records (discovery outcomes the host doesn't manage)
    # ride every advertisement too.
    host.set_static_inventory_records([
        InstalledCartridgeRecord(
            registry_url=None,
            channel=CartridgeChannel.RELEASE.value,
            id="rejectedcart",
            version="2.0.0",
            sha256="",
            cap_groups=[],
            attachment_error=CartridgeAttachmentError(
                kind=CartridgeAttachmentErrorKind.INCOMPATIBLE,
                message="version not listed in registry",
                detected_at_unix_seconds=1,
            ),
            runtime_stats=None,
            lifecycle=CartridgeLifecycle.DISCOVERED,
        )
    ])
    with host._lock:
        records = host._build_installed_cartridge_identities()
    assert len(records) == 2, "static inventory merges into every advertisement"
    assert any(r["id"] == "rejectedcart" for r in records)

    # Roster retirement is NOT a failure: a removed cartridge disappears
    # from the inventory entirely (there is nothing to report).
    with host._lock:
        host._cartridges[0].removed = True
        records = host._build_installed_cartridge_identities()
    assert len(records) == 1, "retired installs vanish from the inventory"
    assert records[0]["id"] == "rejectedcart"


# TEST7090: The cartridge's cumulative protocol drop counter (`drops_total`
# heartbeat meta, L8) is ingested by the host and surfaces on the
# cartridge's inventory runtime stats as `protocol_drops_total` — absent
# until the first reading, then tracking the running total as-is.
def test_7090_heartbeat_drops_total_reaches_inventory_stats():
    host = _policed_host()
    bin_path = register_temp_cartridge(host, "dropcart", [{
        "name": "default",
        "caps": [
            {"urn": "cap:effect=none", "title": "Identity", "aliases": ["identity"], "args": []},
        ],
        "adapter_urns": [],
    }])
    assert bin_path  # keeps the temp file referenced for the test's lifetime

    # No heartbeat round-trip yet: the reading must be ABSENT, never a
    # fabricated zero (a zero claims "measured: no drops").
    with host._lock:
        records = host._build_installed_cartridge_identities()
    stats = records[0].get("runtime_stats")
    assert stats is not None, "inventory records always carry runtime stats"
    assert stats.get("protocol_drops_total") is None, (
        "no reading before the first heartbeat round-trip"
    )

    class _NullWriter:
        def write(self, frame):
            pass

    # Heartbeat response to our pending probe, carrying the cartridge's
    # running drop total exactly as cartridge_runtime emits it.
    hb_id = MessageId.new_uuid()
    with host._lock:
        host._cartridges[0].pending_heartbeats[hb_id] = time.monotonic()
    response = Frame.heartbeat(hb_id)
    from capdag.bifaci.pools import META_POOLS, encode_pool_states

    response.meta = {"drops_total": 42, META_POOLS: encode_pool_states({})}
    host._handle_cartridge_frame(0, response, _NullWriter())

    with host._lock:
        records = host._build_installed_cartridge_identities()
    stats = records[0]["runtime_stats"]
    assert stats["protocol_drops_total"] == 42, (
        "the heartbeat's drops_total must reach the inventory stats"
    )

    # A later heartbeat carries a larger running total — stored as-is.
    hb_id = MessageId.new_uuid()
    with host._lock:
        host._cartridges[0].pending_heartbeats[hb_id] = time.monotonic()
    response = Frame.heartbeat(hb_id)
    response.meta = {"drops_total": 45, META_POOLS: encode_pool_states({})}
    host._handle_cartridge_frame(0, response, _NullWriter())

    with host._lock:
        records = host._build_installed_cartridge_identities()
    assert records[0]["runtime_stats"]["protocol_drops_total"] == 45


def _cap_groups_from_urns(urns):
    """Single-group cap_groups from cap URN strings, in the wire shape the
    host stores. Mirrors the reference test helper."""
    return [{
        "name": "default",
        "caps": [
            {"urn": u, "title": "Retiring", "aliases": ["retiring"], "args": []}
            for u in urns
        ],
        "adapter_urns": [],
    }]


def _start_bundled(directory, recorded):
    """Register a bundled cartridge whose entry point cannot be started, held
    to ``recorded(directory)``, send one REQ for its cap, and answer the ERR
    the host sent back and the cartridge's record afterwards. Mirrors the
    reference test helper."""
    from capdag.bifaci.cartridge_repo import CartridgeChannel

    directory.mkdir()
    (directory / "cartridge.json").write_text(
        '{"name":"cart","version":"1.0.0","channel":"release","registry_url":null,'
        '"entry":"bin","installed_at":"2026-01-01T00:00:00Z","installed_from":"bundle"}',
        encoding="utf-8",
    )
    entry = directory / "bin"
    entry.write_bytes(b"not an executable")
    sha256 = recorded(directory)

    cap = 'cap:in="media:void";test;out="media:void"'
    host = _policed_host()
    host.register_cartridge_dir(
        str(entry),
        None,
        str(directory),
        "cart",
        CartridgeChannel.RELEASE,
        None,
        "1.0.0",
        _cap_groups_from_urns([cap]),
        sha256,
    )
    # Registration takes the recorded hash as the cartridge's identity rather
    # than hashing the directory.
    assert host._cartridges[0].installed_cartridge_record().sha256 == sha256

    hr, hw, pr, pw, hs, ps = make_conn()
    answered = [None]

    def engine():
        w = FrameWriter(pw)
        r = FrameReader(pr)
        w.write(addressed(host, 0, Frame.req(MessageId.new_uuid(), cap, b"", "text/plain")))
        answered[0] = read_skipping_notify(r)
        close_socks(ps)

    t = threading.Thread(target=engine, daemon=True)
    t.start()
    host.run(hr, hw)
    cleanup(hs, ps)
    t.join(timeout=5)

    frame = answered[0]
    assert frame is not None and frame.frame_type == FrameType.ERR, (
        f"the cartridge cannot run, one way or the other, so the REQ must be refused: {frame!r}"
    )
    advertised = host._build_installed_cartridge_identities()[0]
    return (
        frame.error_code(),
        frame.error_message(),
        host._cartridges[0].installed_cartridge_record(),
        advertised,
    )


# TEST1962: a host holds a bundled cartridge to its recorded hash when it
# starts it, and refuses a changed one by name, without starting it.
#
# Discovery no longer hashes a bundled cartridge (TEST1931), so this is the
# check that catches a changed bundle. The entry point cannot be started: a
# host that skipped the check would fail at the spawn instead, which is what
# the unchanged case shows.
def test_1962_a_changed_bundled_cartridge_is_refused_when_started(tmp_path):
    from capdag.bifaci.cartridge_json import hash_cartridge_directory
    from capdag.bifaci.relay_switch import CartridgeAttachmentErrorKind

    code, said, record, advertised = _start_bundled(tmp_path / "changed", lambda _directory: "f" * 64)
    assert code == "CARTRIDGE_REFUSED", f"a changed bundled cartridge is refused, not a failed spawn: {code}"
    assert "the bundled cartridge cart 1.0.0 was changed after its build recorded it" in said, (
        f"the refusal must name the cartridge and say its bundle changed: {said}"
    )
    assert str(tmp_path / "changed") in said, f"the refusal must say where: {said}"
    error = record.attachment_error
    assert error is not None, "the refusal is recorded against the cartridge"
    assert error.kind == CartridgeAttachmentErrorKind.MISPLACED
    assert "was changed after its build recorded it" in error.message, error.message
    # What the host advertises carries the same reason, so whatever shows its
    # inventory says why, not that a handshake failed.
    assert advertised["attachment_error"]["kind"] == CartridgeAttachmentErrorKind.MISPLACED.value, advertised
    assert "was changed after its build recorded it" in advertised["attachment_error"]["message"]
    # The wire leaves an empty cap_groups out.
    assert not advertised.get("cap_groups"), "a refused cartridge is not routable"

    # Unchanged: the check passes and the host goes on to start it, which
    # fails here only because the fixture is not a program.
    code, said, record, _ = _start_bundled(tmp_path / "unchanged", hash_cartridge_directory)
    assert code == "CARTRIDGE_UNAVAILABLE", f"an unchanged cartridge must pass the check and be started: {code}"
    assert "was changed" not in said, f"an unchanged cartridge must pass the check: {said}"
    assert "failed to start cartridge" in said, f"an unchanged cartridge must be started: {said}"
    assert record.attachment_error is not None
    assert record.attachment_error.kind == CartridgeAttachmentErrorKind.ENTRY_POINT_MISSING, record.attachment_error


def _retire_fixture(tmp_path):
    """A registered-dir cartridge, marked running, for roster-retire tests.
    Mirrors the reference test helper."""
    from capdag.bifaci.cartridge_repo import CartridgeChannel

    (tmp_path / "cartridge.json").write_text(
        '{"name":"retiring","version":"1.0.0","channel":"release","registry_url":null,'
        '"entry":"bin","installed_at":"2026-01-01T00:00:00Z","installed_from":"dev"}',
        encoding="utf-8",
    )
    entry = tmp_path / "bin"
    entry.write_text("#!/bin/sh\n", encoding="utf-8")

    host = _policed_host()
    host.register_cartridge_dir(
        str(entry),
        None,
        str(tmp_path),
        "retiring",
        CartridgeChannel.RELEASE,
        None,
        "1.0.0",
        _cap_groups_from_urns(['cap:in="media:void";out="media:void";retiring']),
        None,
    )
    # Pretend it started: retirement only has to make a decision about a LIVE
    # process.
    host._cartridges[0].running = True
    return host, entry


# TEST1945: a roster retire DRAINS a busy cartridge instead of killing it. The incident this pins: a transient registry outage shrank the roster and the host killed three cartridges outright, ERRing every request they were serving. Retirement means "no NEW work" — the process must survive until the requests it is already handling terminate.
def test_1945_roster_retire_drains_a_busy_cartridge_before_killing_it(tmp_path):
    from capdag.bifaci.host_runtime import _RoutingEntry

    host, _entry = _retire_fixture(tmp_path)

    # One request in flight on this cartridge.
    host._request_routing["req-1"] = _RoutingEntry(cartridge_idx=0, msg_id=None)

    host._sync_registered_roster([])

    cartridge = host._cartridges[0]
    assert cartridge.removed and cartridge.hello_failed, (
        "a retired cartridge must leave the cap table and inventory immediately"
    )
    assert cartridge.retiring_since is not None, (
        "a busy retired cartridge must be marked draining"
    )
    assert cartridge.running, (
        "a cartridge mid-request must not be killed by a roster change"
    )

    # Still busy → still alive.
    with host._lock:
        host._reap_drained_cartridges_locked()
    assert cartridge.running

    # The request terminates; the next reap collects it.
    host._request_routing.pop("req-1")
    with host._lock:
        host._reap_drained_cartridges_locked()
    assert not cartridge.running, (
        "a drained cartridge must be shut down once its last request ends"
    )
    assert cartridge.retiring_since is None


# TEST1946: an IDLE cartridge is retired immediately (no reason to keep a process nothing routes to).
def test_1946_roster_retire_kills_an_idle_cartridge_as_retired(tmp_path):
    host, _entry = _retire_fixture(tmp_path)

    host._sync_registered_roster([])

    cartridge = host._cartridges[0]
    assert cartridge.retiring_since is None
    assert not cartridge.running
    assert cartridge.removed


# TEST1947: a roster that flaps — retire then restore the same identity — keeps the SAME live process. This is the incident's shape end to end: the registry became unreachable, the roster shrank, and 26 seconds later it came back. Nothing about that sequence should cost a running cartridge, its warm model, or the work queued on it.
def test_1947_roster_flap_cancels_retirement_instead_of_respawning(tmp_path):
    from capdag.bifaci.host_runtime import RegisteredDirSpec, _RoutingEntry
    from capdag.bifaci.cartridge_repo import CartridgeChannel

    host, entry = _retire_fixture(tmp_path)
    spec = RegisteredDirSpec(
        entry_point=str(entry),
        interpreter=None,
        version_dir=str(tmp_path),
        id="retiring",
        channel=CartridgeChannel.RELEASE,
        registry_url=None,
        version="1.0.0",
        cap_groups=_cap_groups_from_urns(['cap:in="media:void";out="media:void";retiring']),
        bundle_sha256=None,
    )

    # Busy, so the outage puts it into a drain rather than killing it.
    host._request_routing["req-1"] = _RoutingEntry(cartridge_idx=0, msg_id=None)
    host._sync_registered_roster([])
    assert host._cartridges[0].retiring_since is not None

    # The registry answers again and the roster is restored.
    host._sync_registered_roster([spec])

    assert len(host._cartridges) == 1, (
        "the restored identity must reuse the draining process, not spawn a second one"
    )
    cartridge = host._cartridges[0]
    assert cartridge.retiring_since is None
    assert not cartridge.removed
    assert not cartridge.hello_failed
    assert cartridge.running, "the process must never have been killed"

    # And it is not reaped afterwards.
    host._request_routing.pop("req-1")
    with host._lock:
        host._reap_drained_cartridges_locked()
    assert cartridge.running
