"""Tests for cbor_frame - mirroring capdag Rust tests

Tests use // TEST###: comments matching the Rust implementation for cross-tracking.
"""

import time

import pytest
from capdag.bifaci.frame import (
    FrameType,
    MessageId,
    Limits,
    Frame,
    Keys,
    FlowKey,
    SeqAssigner,
    ReorderBuffer,
    reorder_gap_deadline_ns,
    CreditDirection,
    PROTOCOL_VERSION,
    DEFAULT_MAX_FRAME,
    DEFAULT_MAX_CHUNK,
    DEFAULT_MAX_REORDER_BUFFER,
    DEFAULT_INITIAL_CREDIT,
    AttributionClass,
    compute_checksum,
    verify_chunk_checksum,
)
from capdag.bifaci.io import ProtocolError


# TEST171: Every frame type's wire number, by the model, names it again
def test_171_frame_type_roundtrip():
    for t in FrameType.all():
        assert FrameType.from_code(t.code()) == t, f"should recover frame type {t}"


# TEST172: A wire number that names no frame type is no frame type
def test_172_invalid_frame_type():
    assert FrameType.from_code(14) == FrameType.CLOSE_STREAM, "14 is CloseStream (the tap-off)"
    assert FrameType.from_code(15) == FrameType.POLICY, "value 15 is Policy"
    assert FrameType.from_code(2) is None, "2 names no frame type"
    assert FrameType.from_code(16) is None, "value 16 is one past Policy"
    assert FrameType.from_code(255) is None
    assert FrameType.from_code(2**64 - 1) is None


# TEST173: Each frame type's wire number is the one the wire protocol specifies
def test_173_frame_type_discriminant_values():
    expected = {
        FrameType.HELLO: 0, FrameType.REQ: 1, FrameType.CHUNK: 3, FrameType.END: 4,
        FrameType.LOG: 5, FrameType.ERR: 6, FrameType.HEARTBEAT: 7, FrameType.STREAM_START: 8,
        FrameType.STREAM_END: 9, FrameType.RELAY_NOTIFY: 10, FrameType.RELAY_STATE: 11,
        FrameType.CANCEL: 12, FrameType.CREDIT: 13, FrameType.CLOSE_STREAM: 14, FrameType.POLICY: 15,
    }
    assert len(expected) == len(FrameType.all())
    for frame_type, code in expected.items():
        assert frame_type.code() == code, frame_type


# TEST174: Test MessageId::new_uuid generates valid UUID that roundtrips through string conversion
def test_174_message_id_uuid():
    """Test MessageId UUID generation and string roundtrip"""
    id = MessageId.new_uuid()
    s = id.to_uuid_string()
    assert s is not None, "should be uuid"
    recovered = MessageId.from_uuid_str(s)
    assert recovered is not None, "should parse"
    assert id == recovered


# TEST175: Test two MessageId::new_uuid calls produce distinct IDs (no collisions)
def test_175_message_id_uuid_uniqueness():
    """Test UUID uniqueness"""
    id1 = MessageId.new_uuid()
    id2 = MessageId.new_uuid()
    assert id1 != id2, "two UUIDs must be distinct"


# TEST176: Test MessageId::Uint does not produce a UUID string, to_uuid_string returns None
def test_176_message_id_uint_has_no_uuid_string():
    """Test Uint IDs have no UUID string representation"""
    id = MessageId(42)
    assert id.to_uuid_string() is None, "Uint IDs have no UUID representation"


# TEST177: Test MessageId::from_uuid_str rejects invalid UUID strings
def test_177_message_id_from_invalid_uuid_str():
    """Test invalid UUID strings are rejected"""
    assert MessageId.from_uuid_str("not-a-uuid") is None
    assert MessageId.from_uuid_str("") is None
    assert MessageId.from_uuid_str("12345678") is None


# TEST178: Test MessageId::as_bytes produces correct byte representations for Uuid and Uint variants
def test_178_message_id_as_bytes():
    """Test MessageId as_bytes for both variants"""
    uuid_id = MessageId.new_uuid()
    uuid_bytes = uuid_id.as_bytes()
    assert len(uuid_bytes) == 16, "UUID must be 16 bytes"

    uint_id = MessageId(0x0102030405060708)
    uint_bytes = uint_id.as_bytes()
    assert len(uint_bytes) == 8, "Uint ID must be 8 bytes big-endian"
    assert uint_bytes == bytes([0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08])


# TEST179: Test MessageId::default creates a UUID variant (not Uint)
def test_179_message_id_default_is_uuid():
    """Test default MessageId is UUID"""
    id = MessageId.default()
    assert id.to_uuid_string() is not None, "default MessageId must be UUID"


# TEST180: Test Frame::hello without manifest produces correct HELLO frame for host side
def test_180_hello_frame():
    """Test HELLO frame creation (host side)"""
    frame = Frame.hello(1_000_000, 100_000)
    assert frame.frame_type == FrameType.HELLO
    assert frame.version == PROTOCOL_VERSION
    assert frame.hello_max_frame() == 1_000_000
    assert frame.hello_max_chunk() == 100_000
    assert frame.hello_manifest() is None, "Host HELLO must not include manifest"
    assert frame.payload is None, "HELLO has no payload"
    # ID should be Uint(0) for HELLO
    assert frame.id == MessageId(0)


# TEST181: Test Frame::hello_with_manifest produces HELLO with manifest bytes for cartridge side
def test_181_hello_frame_with_manifest():
    """Test HELLO frame with manifest (cartridge side)"""
    manifest_json = b'{"name":"TestCartridge","version":"1.0.0","channel":"release","description":"Test","cap_groups":[{"name":"default","caps":[]}]}'
    frame = Frame.hello_with_manifest(1_000_000, 100_000, manifest_json, {})
    assert frame.frame_type == FrameType.HELLO
    assert frame.hello_max_frame() == 1_000_000
    assert frame.hello_max_chunk() == 100_000
    manifest = frame.hello_manifest()
    assert manifest is not None, "Cartridge HELLO must include manifest"
    assert manifest == manifest_json


# TEST182: Test Frame::req stores cap URN, payload, and content_type correctly
def test_182_req_frame():
    """Test REQ frame creation"""
    id = MessageId.new_uuid()
    frame = Frame.req(id, "cap:test", b"payload", "application/json")
    assert frame.frame_type == FrameType.REQ
    assert frame.id == id
    assert frame.cap == "cap:test"
    assert frame.payload == b"payload"
    assert frame.content_type == "application/json"
    assert frame.version == PROTOCOL_VERSION


# TEST183: RES frame removed in Protocol v2 — replaced by STREAM_START/CHUNK/STREAM_END/END


# TEST184: Test Frame::chunk stores seq and payload for streaming (with stream_id)
def test_184_chunk_frame():
    """Test CHUNK frame creation with stream_id (Protocol v2)"""
    id = MessageId.new_uuid()
    payload = b"data"
    frame = Frame.chunk(id, "stream-1", 3, payload, 0, compute_checksum(payload))
    assert frame.frame_type == FrameType.CHUNK
    assert frame.id == id
    assert frame.stream_id == "stream-1"
    assert frame.seq == 3
    assert frame.payload == payload
    assert frame.chunk_index == 0
    assert frame.checksum == compute_checksum(payload)
    assert not frame.is_eof(), "plain chunk should not be EOF"


# TEST185: Test Frame::err stores error code and message in metadata
def test_185_err_frame():
    """Test ERR frame creation"""
    id = MessageId.new_uuid()
    frame = Frame.err(id, "NOT_FOUND", AttributionClass.INTERNAL, "Cap not found")
    assert frame.frame_type == FrameType.ERR
    assert frame.error_code() == "NOT_FOUND"
    assert frame.error_message() == "Cap not found"


# TEST186: Test Frame::log stores level and message in metadata
def test_186_log_frame():
    """Test LOG frame creation"""
    id = MessageId.new_uuid()
    frame = Frame.log(id, "info", AttributionClass.INTERNAL, "Processing started")
    assert frame.frame_type == FrameType.LOG
    assert frame.id == id
    assert frame.log_level() == "info"
    assert frame.log_message() == "Processing started"


# TEST187: Test Frame::end with payload sets eof and optional final payload
def test_187_end_frame_with_payload():
    """Test END frame with payload"""
    id = MessageId.new_uuid()
    frame = Frame.end(id, b"final")
    assert frame.frame_type == FrameType.END
    assert frame.is_eof()
    assert frame.payload == b"final"


# TEST188: Test Frame::end without payload still sets eof marker
def test_188_end_frame_without_payload():
    """Test END frame without payload"""
    id = MessageId.new_uuid()
    frame = Frame.end(id, None)
    assert frame.frame_type == FrameType.END
    assert frame.is_eof()
    assert frame.payload is None


# TEST189: Test chunk_with_offset sets offset on all chunks but len only on seq=0 (with stream_id)
def test_189_chunk_with_offset():
    """Test CHUNK frame with offset information"""
    id = MessageId.new_uuid()

    # First chunk (chunk_index=0) carries total len (Protocol v2: stream_id required)
    first = Frame.chunk_with_offset(id, "stream-1", 0, b"data", 0, 1000, False,
                                     chunk_index=0, checksum=compute_checksum(b"data"))
    assert first.seq == 0
    assert first.offset == 0
    assert first.stream_id == "stream-1"
    assert first.len == 1000, "chunk_index=0 must carry total len"
    assert not first.is_eof()
    assert first.chunk_index == 0
    assert first.checksum == compute_checksum(b"data")

    # Middle chunk (chunk_index > 0) doesn't carry len
    mid = Frame.chunk_with_offset(id, "stream-1", 3, b"mid", 500, 9999, False,
                                   chunk_index=3, checksum=compute_checksum(b"mid"))
    assert mid.len is None, "chunk_index > 0 must not carry len"
    assert mid.offset == 500

    # Last chunk sets EOF
    last = Frame.chunk_with_offset(id, "stream-1", 5, b"last", 900, None, True,
                                    chunk_index=5, checksum=compute_checksum(b"last"))
    assert last.is_eof()
    assert last.len is None


# TEST190: Test Frame::heartbeat creates minimal frame with no payload or metadata
def test_190_heartbeat_frame():
    """Test HEARTBEAT frame creation"""
    id = MessageId.new_uuid()
    frame = Frame.heartbeat(id)
    assert frame.frame_type == FrameType.HEARTBEAT
    assert frame.id == id
    assert frame.payload is None
    assert frame.meta is None
    assert frame.seq == 0


# TEST191: Test error_code and error_message return None for non-Err frame types
def test_191_error_accessors_on_non_err_frame():
    """Test error accessors return None for non-ERR frames"""
    req = Frame.req(MessageId.new_uuid(), "cap:test", b"", "text/plain")
    assert req.error_code() is None, "REQ must have no error_code"
    assert req.error_message() is None, "REQ must have no error_message"

    hello = Frame.hello(1000, 500)
    assert hello.error_code() is None


# TEST192: Test log_level and log_message return None for non-Log frame types
def test_192_log_accessors_on_non_log_frame():
    """Test log accessors return None for non-LOG frames"""
    req = Frame.req(MessageId.new_uuid(), "cap:test", b"", "text/plain")
    assert req.log_level() is None, "REQ must have no log_level"
    assert req.log_message() is None, "REQ must have no log_message"


# TEST193: Test hello_max_frame and hello_max_chunk return None for non-Hello frame types
def test_193_hello_accessors_on_non_hello_frame():
    """Test hello accessors return None for non-HELLO frames"""
    err = Frame.err(MessageId.new_uuid(), "E", AttributionClass.INTERNAL, "m")
    assert err.hello_max_frame() is None
    assert err.hello_max_chunk() is None
    assert err.hello_manifest() is None


# TEST194: Test Frame::new sets version and defaults correctly, optional fields are None
def test_194_frame_new_defaults():
    """Test Frame.new sets correct defaults"""
    id = MessageId.new_uuid()
    frame = Frame.new(FrameType.CHUNK, id)
    assert frame.version == PROTOCOL_VERSION
    assert frame.frame_type == FrameType.CHUNK
    assert frame.id == id
    assert frame.seq == 0
    assert frame.content_type is None
    assert frame.meta is None
    assert frame.payload is None
    assert frame.len is None
    assert frame.offset is None
    assert frame.eof is None
    assert frame.cap is None


# TEST195: Test Frame::default creates a Req frame (the documented default)
def test_195_frame_default():
    """Test Frame.default creates REQ frame"""
    frame = Frame.default()
    assert frame.frame_type == FrameType.REQ
    assert frame.version == PROTOCOL_VERSION


# TEST196: Test is_eof returns false when eof field is None (unset)
def test_196_is_eof_when_none():
    """Test is_eof with None"""
    frame = Frame.new(FrameType.CHUNK, MessageId(0))
    assert not frame.is_eof(), "eof=None must mean not EOF"


# TEST197: Test is_eof returns false when eof field is explicitly Some(false)
def test_197_is_eof_when_false():
    """Test is_eof with explicit False"""
    frame = Frame.new(FrameType.CHUNK, MessageId(0))
    frame.eof = False
    assert not frame.is_eof()


# TEST198: Test Limits::default provides the documented default values
def test_198_limits_default():
    """Test Limits.default values"""
    limits = Limits.default()
    assert limits.max_frame == DEFAULT_MAX_FRAME
    assert limits.max_chunk == DEFAULT_MAX_CHUNK
    assert limits.max_frame == 3_670_016, "default max_frame = 3.5 MB"
    assert limits.max_chunk == 262_144, "default max_chunk = 256 KB"
    assert limits.initial_credit == 32, "default initial_credit = 32 chunks"


# TEST199: Test PROTOCOL_VERSION is 5
def test_199_protocol_version_constant():
    """Test PROTOCOL_VERSION constant"""
    assert PROTOCOL_VERSION == 6


# TEST200: Test integer key constants match the protocol specification
def test_200_key_constants():
    """Test Keys constants match specification"""
    assert Keys.VERSION == 0
    assert Keys.FRAME_TYPE == 1
    assert Keys.ID == 2
    assert Keys.SEQ == 3
    assert Keys.CONTENT_TYPE == 4
    assert Keys.META == 5
    assert Keys.PAYLOAD == 6
    assert Keys.LEN == 7
    assert Keys.OFFSET == 8
    assert Keys.EOF == 9
    assert Keys.CAP == 10


# TEST201: Test hello_with_manifest preserves binary manifest data (not just JSON text)
def test_201_hello_manifest_binary_data():
    """Test manifest preserves binary data"""
    binary_manifest = bytes([0x00, 0x01, 0xFF, 0xFE, 0x80])
    frame = Frame.hello_with_manifest(1000, 500, binary_manifest, {})
    assert frame.hello_manifest() == binary_manifest


# TEST202: Test MessageId Eq/Hash semantics: equal UUIDs are equal, different ones are not
def test_202_message_id_equality_and_hash():
    """Test MessageId equality and hashing"""
    id1 = MessageId(bytes([1] * 16))
    id2 = MessageId(bytes([1] * 16))
    id3 = MessageId(bytes([2] * 16))

    assert id1 == id2
    assert id1 != id3

    # Test hashing
    id_set = {id1}
    assert id2 in id_set, "equal IDs must hash the same"
    assert id3 not in id_set

    uint1 = MessageId(42)
    uint2 = MessageId(42)
    uint3 = MessageId(43)

    assert uint1 == uint2
    assert uint1 != uint3


# TEST203: Test Uuid and Uint variants of MessageId are never equal even for coincidental byte values
def test_203_message_id_cross_variant_inequality():
    """Test UUID and Uint variants are never equal"""
    uuid_id = MessageId(bytes([0] * 16))
    uint_id = MessageId(0)
    assert uuid_id != uint_id, "different variants must not be equal"


# TEST204: Test Frame::req with empty payload stores Some(empty vec) not None
def test_204_req_frame_empty_payload():
    """Test REQ frame with empty payload"""
    frame = Frame.req(MessageId.new_uuid(), "cap:test", b"", "text/plain")
    assert frame.payload == b"", "empty payload is still bytes, not None"


# TEST365: Frame::stream_start stores request_id, stream_id, and media_urn
def test_365_stream_start_frame():
    """Test STREAM_START frame stores all fields"""
    req_id = MessageId.new_uuid()
    stream_id = "stream-abc-123"
    media_urn = "media:"

    frame = Frame.stream_start(req_id, stream_id, media_urn)

    assert frame.frame_type == FrameType.STREAM_START
    assert frame.stream_id == stream_id
    assert frame.media_urn == media_urn
    assert frame.id == req_id


# TEST366: Frame::stream_end stores request_id and stream_id
def test_366_stream_end_frame():
    """Test STREAM_END frame stores req_id and stream_id"""
    req_id = MessageId.new_uuid()
    stream_id = "stream-xyz-456"
    chunk_count = 5

    frame = Frame.stream_end(req_id, stream_id, chunk_count)

    assert frame.frame_type == FrameType.STREAM_END
    assert frame.stream_id == stream_id
    assert frame.chunk_count == chunk_count
    assert frame.media_urn is None, "STREAM_END should not have media_urn"
    assert frame.id == req_id


# TEST367: StreamStart frame with empty stream_id still constructs (validation happens elsewhere)
def test_367_stream_start_with_empty_stream_id():
    """Test STREAM_START with empty stream_id"""
    req_id = MessageId.new_uuid()
    frame = Frame.stream_start(req_id, "", "media:json")

    assert frame.frame_type == FrameType.STREAM_START
    assert frame.stream_id == ""
    assert frame.media_urn == "media:json"


# TEST368: StreamStart frame with empty media_urn still constructs (validation happens elsewhere)
def test_368_stream_start_with_empty_media_urn():
    """Test STREAM_START with empty media_urn"""
    req_id = MessageId.new_uuid()
    frame = Frame.stream_start(req_id, "stream-test", "")

    assert frame.frame_type == FrameType.STREAM_START
    assert frame.stream_id == "stream-test"
    assert frame.media_urn == ""


# TEST399: Verify RelayNotify's wire number roundtrips (value 10)
def test_399_relay_notify_discriminant_roundtrip():
    assert FrameType.RELAY_NOTIFY.code() == 10
    assert FrameType.from_code(10) == FrameType.RELAY_NOTIFY


# TEST400: Verify RelayState's wire number roundtrips (value 11)
def test_400_relay_state_discriminant_roundtrip():
    assert FrameType.RELAY_STATE.code() == 11
    assert FrameType.from_code(11) == FrameType.RELAY_STATE


# TEST401: Verify relay_notify factory stores manifest and limits, and accessors extract them
def test_401_relay_notify_factory_and_accessors():
    """Test relay_notify factory and accessor methods"""
    manifest = b'{"cap_groups":[{"name":"default","caps":["cap:test"]}]}'
    max_frame = 2_000_000
    max_chunk = 128_000

    frame = Frame.relay_notify(manifest, max_frame, max_chunk)

    assert frame.frame_type == FrameType.RELAY_NOTIFY

    # Test manifest accessor
    extracted_manifest = frame.relay_notify_manifest()
    assert extracted_manifest is not None, "relay_notify_manifest() must not be None"
    assert extracted_manifest == manifest

    # Test limits accessor
    extracted_limits = frame.relay_notify_limits()
    assert extracted_limits is not None, "relay_notify_limits() must not be None"
    assert extracted_limits.max_frame == max_frame
    assert extracted_limits.max_chunk == max_chunk

    # Reading a RelayNotify field from another frame type is an error
    req = Frame.req(MessageId.new_uuid(), "cap:test", b"", "text/plain")
    with pytest.raises(ProtocolError):
        req.relay_notify_manifest()
    with pytest.raises(ProtocolError):
        req.relay_notify_limits()


# TEST402: Verify relay_state factory stores resource payload in frame payload field
def test_402_relay_state_factory_and_payload():
    """Test relay_state factory stores resources in payload"""
    resources = b'{"gpu_memory":8192}'

    frame = Frame.relay_state(resources)

    assert frame.frame_type == FrameType.RELAY_STATE
    assert frame.payload == resources


# TEST403: Verify from_code returns None for values past the last valid frame type
def test_403_frame_type_one_past_cancel():
    assert FrameType.from_code(13) == FrameType.CREDIT, "13 is Credit"
    assert FrameType.from_code(14) == FrameType.CLOSE_STREAM, "14 is CloseStream"
    assert FrameType.from_code(15) == FrameType.POLICY, "value 15 is Policy"
    assert FrameType.from_code(16) is None, "value 16 is one past Policy"


# TEST667: verify_chunk_checksum detects corrupted payload
def test_667_verify_chunk_checksum_detects_corruption():
    """Test that verify_chunk_checksum detects corrupted payloads"""
    id = MessageId.new_uuid()
    stream_id = "stream-test"
    payload = b"original payload data"
    checksum = compute_checksum(payload)

    # Create valid chunk frame
    frame = Frame.chunk(id, stream_id, 0, payload, 0, checksum)

    # Valid frame should pass verification
    verify_chunk_checksum(frame)  # Should not raise

    # Corrupt the payload (simulate transmission error)
    frame.payload = b"corrupted payload!!"

    # Corrupted frame should fail verification
    with pytest.raises(ValueError) as exc_info:
        verify_chunk_checksum(frame)
    assert "checksum mismatch" in str(exc_info.value)

    # Missing checksum should fail
    frame.checksum = None
    with pytest.raises(ValueError) as exc_info:
        verify_chunk_checksum(frame)
    assert "missing" in str(exc_info.value)


# TEST436: Verify FNV-1a checksum function produces consistent results
def test_436_compute_checksum():
    data_a = b"hello world"
    data_b = b"hello world"
    data_c = b"different data"

    checksum_a = compute_checksum(data_a)
    checksum_b = compute_checksum(data_b)
    checksum_c = compute_checksum(data_c)

    # Same data produces same checksum
    assert checksum_a == checksum_b, "Identical data must produce identical checksum"

    # Different data produces different checksum
    assert checksum_a != checksum_c, "Different data must produce different checksum"

    # Non-empty data has non-zero checksum
    assert checksum_a != 0, "Non-empty data should have non-zero checksum"


# TEST442: SeqAssigner assigns seq 0,1,2,3 for consecutive frames with same RID
def test_442_seq_assigner_monotonic_same_rid():
    assigner = SeqAssigner()
    rid = MessageId.random()

    f0 = Frame.req(rid, "cap:test", b"", "")
    f1 = Frame.stream_start(rid, "s0", "media:text")
    f2 = Frame.chunk(rid, "s0", 0, b"payload", 0, compute_checksum(b"payload"))
    f3 = Frame.end(rid)

    assigner.assign(f0)
    assigner.assign(f1)
    assigner.assign(f2)
    assigner.assign(f3)

    assert f0.seq == 0
    assert f1.seq == 1
    assert f2.seq == 2
    assert f3.seq == 3


# TEST443: SeqAssigner maintains independent counters for different RIDs
def test_443_seq_assigner_independent_rids():
    assigner = SeqAssigner()
    rid_a = MessageId.random()
    rid_b = MessageId.random()

    a0 = Frame.req(rid_a, "cap:a", b"", "")
    a1 = Frame.stream_start(rid_a, "s0", "media:text")
    a2 = Frame.chunk(rid_a, "s0", 0, b"payload", 0, compute_checksum(b"payload"))
    b0 = Frame.req(rid_b, "cap:b", b"", "")
    b1 = Frame.stream_start(rid_b, "s0", "media:text")

    assigner.assign(a0)
    assigner.assign(a1)
    assigner.assign(a2)
    assigner.assign(b0)
    assigner.assign(b1)

    assert a0.seq == 0
    assert a1.seq == 1
    assert a2.seq == 2
    assert b0.seq == 0
    assert b1.seq == 1


# TEST444: SeqAssigner skips non-flow frames (Heartbeat, RelayNotify, RelayState, Hello)
def test_444_seq_assigner_skips_non_flow():
    assigner = SeqAssigner()

    hello = Frame.hello(DEFAULT_MAX_FRAME, DEFAULT_MAX_CHUNK)
    heartbeat = Frame.heartbeat(MessageId(0))

    assigner.assign(hello)
    assigner.assign(heartbeat)

    assert hello.seq == 0, "Hello seq should remain 0"
    assert heartbeat.seq == 0, "Heartbeat seq should remain 0"


# TEST445: SeqAssigner.remove with FlowKey(rid, None) resets that flow; FlowKey(rid, Some(xid)) is unaffected
def test_445_seq_assigner_remove_by_flow_key():
    assigner = SeqAssigner()
    rid = MessageId.random()
    xid = MessageId.random()

    # Flow 1: (rid, no xid) — seq 0, 1
    f0 = Frame.req(rid, "cap:test", b"", "")
    f1 = Frame.stream_start(rid, "s0", "media:text")
    assigner.assign(f0)
    assigner.assign(f1)
    assert f0.seq == 0
    assert f1.seq == 1

    # Flow 2: (rid, xid) — seq 0, 1
    f2 = Frame.req(rid, "cap:test", b"", "")
    f2.routing_id = xid
    f3 = Frame.stream_start(rid, "s0", "media:text")
    f3.routing_id = xid
    assigner.assign(f2)
    assigner.assign(f3)
    assert f2.seq == 0
    assert f3.seq == 1

    # Remove flow 1 only
    key1 = FlowKey(rid.to_string(), "")
    assigner.remove(key1)

    # Flow 1 restarts at 0
    f4 = Frame.chunk(rid, "s0", 0, b"payload", 0, compute_checksum(b"payload"))
    assigner.assign(f4)
    assert f4.seq == 0

    # Flow 2 continues at 2
    f5 = Frame.chunk(rid, "s0", 0, b"payload", 0, compute_checksum(b"payload"))
    f5.routing_id = xid
    assigner.assign(f5)
    assert f5.seq == 2


# TEST860: Same RID with different XIDs get independent seq counters
def test_860_seq_assigner_same_rid_different_xids_independent():
    assigner = SeqAssigner()
    rid = MessageId.random()
    xid_a = MessageId.random()
    xid_b = MessageId.random()

    # Flow (rid, xid_a): 0, 1
    fa0 = Frame.req(rid, "cap:a", b"", "")
    fa0.routing_id = xid_a
    fa1 = Frame.stream_start(rid, "s0", "media:text")
    fa1.routing_id = xid_a
    assigner.assign(fa0)
    assigner.assign(fa1)
    assert fa0.seq == 0
    assert fa1.seq == 1

    # Flow (rid, xid_b): 0
    fb0 = Frame.req(rid, "cap:b", b"", "")
    fb0.routing_id = xid_b
    assigner.assign(fb0)
    assert fb0.seq == 0

    # Flow (rid, None): 0
    fn0 = Frame.req(rid, "cap:n", b"", "")
    assigner.assign(fn0)
    assert fn0.seq == 0


# TEST446: SeqAssigner handles mixed frame types (REQ, CHUNK, LOG, END) for same RID
def test_446_seq_assigner_mixed_types():
    assigner = SeqAssigner()
    rid = MessageId.random()

    f_req = Frame.req(rid, "cap:test", b"", "")
    f_log = Frame.log(rid, "info", AttributionClass.INTERNAL, "log message")
    f_chunk = Frame.chunk(rid, "s0", 0, b"payload", 0, compute_checksum(b"payload"))
    f_end = Frame.end(rid)

    assigner.assign(f_req)
    assigner.assign(f_log)
    assigner.assign(f_chunk)
    assigner.assign(f_end)

    assert f_req.seq == 0
    assert f_log.seq == 1
    assert f_chunk.seq == 2
    assert f_end.seq == 3


# TEST447: FlowKey::from_frame extracts (rid, Some(xid)) when routing_id present
def test_447_flow_key_with_xid():
    rid = MessageId.random()
    xid = MessageId.random()

    frame = Frame.req(rid, "cap:test", b"", "")
    frame.routing_id = xid

    key = FlowKey.from_frame(frame)
    assert key._rid == rid.to_string()
    assert key._xid == xid.to_string()


# TEST448: FlowKey::from_frame extracts (rid, None) when routing_id absent
def test_448_flow_key_without_xid():
    rid = MessageId.random()

    frame = Frame.req(rid, "cap:test", b"", "")
    key = FlowKey.from_frame(frame)
    assert key._rid == rid.to_string()
    assert key._xid == ""


# TEST449: FlowKey equality: same rid+xid equal, different xid different key
def test_449_flow_key_equality():
    rid = MessageId.random()
    xid = MessageId.random()

    key1 = FlowKey(rid.to_string(), xid.to_string())
    key2 = FlowKey(rid.to_string(), xid.to_string())
    key3 = FlowKey(rid.to_string(), "")

    assert key1 == key2, "Same rid+xid should be equal"
    assert key1 != key3, "Different xid should not be equal"


# TEST450: FlowKey hash: same keys hash equal (HashMap lookup)
def test_450_flow_key_hash_lookup():
    rid = MessageId.random()
    xid = MessageId.random()

    key1 = FlowKey(rid.to_string(), xid.to_string())
    key2 = FlowKey(rid.to_string(), xid.to_string())

    d = {key1: "value"}
    assert d[key2] == "value", "Identical keys should hash to same bucket"


# =============================================================================
# REORDER BUFFER TESTS
# =============================================================================


# Helper: create a flow frame with given type, rid, and seq
# The clock every test that does not care about time reads: one fixed moment,
# so nothing such a test does crosses a deadline.
_T0 = time.monotonic_ns()


# TEST7471: A gap held past its deadline ends its flow with a protocol error
# naming the flow and the missing seq — when the owner looks with nothing
# arriving, and when the missing frame arrives too late. Frames held behind the
# gap do not put the deadline off, a delivery that leaves frames held starts
# the next gap's clock, and before the deadline the gap still fills.
def test_7471_reorder_gap_past_deadline_is_protocol_error():
    deadline = reorder_gap_deadline_ns()
    assert deadline == 30 * 1_000_000_000, "the model's deadline"
    origin = _T0
    ms = 1_000_000
    rid = MessageId(7)
    xid = MessageId(9)

    def frame(seq):
        f = Frame.new(FrameType.CHUNK, rid)
        f.seq = seq
        f.routing_id = xid
        return f

    def seqs(frames):
        return [f.seq for f in frames]

    # Before the deadline the gap fills, and nothing is due after.
    buf = ReorderBuffer(64, origin)
    assert buf.accept(frame(1), origin) == []
    assert buf.next_due() == origin + deadline
    just_before = origin + deadline - ms
    buf.expire(just_before)
    assert seqs(buf.accept(frame(0), just_before)) == [0, 1]
    assert buf.next_due() is None, "nothing held, nothing due"

    # Nothing arrives: looking at the deadline ends the flow. A frame held
    # later behind the same gap does not put the deadline off.
    buf = ReorderBuffer(64, origin)
    assert buf.accept(frame(1), origin) == []
    assert buf.accept(frame(2), origin + deadline // 2) == []
    assert buf.next_due() == origin + deadline, "the gap's clock runs from its first held frame"
    with pytest.raises(ProtocolError) as ended:
        buf.expire(origin + deadline)
    message = str(ended.value)
    assert "reorder gap past its deadline" in message
    assert "flow rid=7 xid=9" in message, "names the flow"
    assert "missing seq 0" in message, "names the missing seq"

    # The missing frame arriving at the deadline is too late: the flow is over.
    with pytest.raises(ProtocolError, match="missing seq 0"):
        buf.accept(frame(0), origin + deadline)

    # A delivery that leaves frames held starts the clock for the next gap.
    buf = ReorderBuffer(64, origin)
    assert buf.accept(frame(2), origin) == []
    delivered_at = origin + 20_000 * ms
    assert seqs(buf.accept(frame(0), delivered_at)) == [0]
    assert buf.next_due() == delivered_at + deadline
    buf.expire(origin + deadline)
    with pytest.raises(ProtocolError, match="missing seq 1"):
        buf.expire(delivered_at + deadline)


def _flow_frame(frame_type, rid, seq):
    f = Frame.new(frame_type, rid)
    f.seq = seq
    return f


# TEST451: ReorderBuffer in-order delivery: seq 0,1,2 delivered immediately
def test_451_reorder_buffer_in_order():
    rb = ReorderBuffer(max_buffer_per_flow=10, origin_ns=_T0)
    rid = MessageId.random()

    r0 = rb.accept(_flow_frame(FrameType.REQ, rid, 0), _T0)
    assert len(r0) == 1

    r1 = rb.accept(_flow_frame(FrameType.CHUNK, rid, 1), _T0)
    assert len(r1) == 1

    r2 = rb.accept(_flow_frame(FrameType.END, rid, 2), _T0)
    assert len(r2) == 1


# TEST452: ReorderBuffer out-of-order: seq 1 then 0 delivers both in order
def test_452_reorder_buffer_out_of_order():
    rb = ReorderBuffer(max_buffer_per_flow=10, origin_ns=_T0)
    rid = MessageId.random()

    # Submit seq=1 before seq=0
    r1 = rb.accept(_flow_frame(FrameType.CHUNK, rid, 1), _T0)
    assert len(r1) == 0, "seq=1 before seq=0 should be buffered"

    # Submit seq=0 — should release both
    r0 = rb.accept(_flow_frame(FrameType.REQ, rid, 0), _T0)
    assert len(r0) == 2, "seq=0 should release seq=0 and seq=1"
    assert r0[0].seq == 0
    assert r0[1].seq == 1


# TEST453: ReorderBuffer gap fill: seq 0,2,1 delivers 0, buffers 2, then delivers 1+2
def test_453_reorder_buffer_gap_fill():
    rb = ReorderBuffer(max_buffer_per_flow=10, origin_ns=_T0)
    rid = MessageId.random()

    r0 = rb.accept(_flow_frame(FrameType.REQ, rid, 0), _T0)
    assert len(r0) == 1, "seq=0 delivers immediately"

    r2 = rb.accept(_flow_frame(FrameType.END, rid, 2), _T0)
    assert len(r2) == 0, "seq=2 buffered (gap at seq=1)"

    r1 = rb.accept(_flow_frame(FrameType.CHUNK, rid, 1), _T0)
    assert len(r1) == 2, "seq=1 fills gap, releases seq=1 and seq=2"
    assert r1[0].seq == 1
    assert r1[1].seq == 2


# TEST454: ReorderBuffer stale seq is hard error
def test_454_reorder_buffer_stale_seq():
    rb = ReorderBuffer(max_buffer_per_flow=10, origin_ns=_T0)
    rid = MessageId.random()

    rb.accept(_flow_frame(FrameType.REQ, rid, 0), _T0)
    rb.accept(_flow_frame(FrameType.CHUNK, rid, 1), _T0)

    # Submit stale seq=0 again
    with pytest.raises(ProtocolError, match="stale"):
        rb.accept(_flow_frame(FrameType.CHUNK, rid, 0), _T0)


# TEST455: ReorderBuffer overflow triggers protocol error
def test_455_reorder_buffer_overflow():
    rb = ReorderBuffer(max_buffer_per_flow=3, origin_ns=_T0)
    rid = MessageId.random()

    # Submit seq 1,2,3,4 (never seq 0) — 4th should overflow
    for i in range(1, 4):
        rb.accept(_flow_frame(FrameType.CHUNK, rid, i), _T0)

    with pytest.raises(ProtocolError, match="overflow"):
        rb.accept(_flow_frame(FrameType.CHUNK, rid, 4), _T0)


# TEST456: Multiple concurrent flows reorder independently
def test_456_reorder_buffer_independent_flows():
    rb = ReorderBuffer(max_buffer_per_flow=10, origin_ns=_T0)
    rid_a = MessageId.random()
    rid_b = MessageId.random()

    # Flow A: submit seq=1 (out of order)
    ra1 = rb.accept(_flow_frame(FrameType.CHUNK, rid_a, 1), _T0)
    assert len(ra1) == 0, "A seq=1 buffered"

    # Flow B: submit seq=0 (in order) — independent of A
    rb0 = rb.accept(_flow_frame(FrameType.REQ, rid_b, 0), _T0)
    assert len(rb0) == 1, "B seq=0 delivers immediately regardless of A's gap"

    # Flow A: submit seq=0 — releases both A frames
    ra0 = rb.accept(_flow_frame(FrameType.REQ, rid_a, 0), _T0)
    assert len(ra0) == 2, "A seq=0 releases seq=0 and seq=1"


# TEST457: cleanup_flow removes state; new frames start at seq 0
def test_457_reorder_buffer_cleanup():
    rb = ReorderBuffer(max_buffer_per_flow=10, origin_ns=_T0)
    rid = MessageId.random()

    f0 = _flow_frame(FrameType.REQ, rid, 0)
    rb.accept(f0, _T0)
    rb.accept(_flow_frame(FrameType.CHUNK, rid, 1), _T0)

    # Cleanup the flow
    key = FlowKey.from_frame(f0)
    rb.cleanup_flow(key)

    # Same RID can start over at seq=0 without stale error
    r = rb.accept(_flow_frame(FrameType.REQ, rid, 0), _T0)
    assert len(r) == 1


# TEST458: Non-flow frames bypass reorder entirely
def test_458_reorder_buffer_non_flow_bypass():
    rb = ReorderBuffer(max_buffer_per_flow=10, origin_ns=_T0)

    hello = Frame.hello(DEFAULT_MAX_FRAME, DEFAULT_MAX_CHUNK, DEFAULT_MAX_REORDER_BUFFER)
    hb = Frame.heartbeat(MessageId.random())
    rn = Frame.relay_notify(b"", DEFAULT_MAX_FRAME, DEFAULT_MAX_CHUNK, DEFAULT_MAX_REORDER_BUFFER)
    rs = Frame.relay_state(b"")

    for frame in [hello, hb, rn, rs]:
        r = rb.accept(frame, _T0)
        assert len(r) == 1, f"Non-flow frame {frame.frame_type} should bypass reorder buffer"


# TEST459: Terminal END frame flows through correctly
def test_459_reorder_buffer_end_frame():
    rb = ReorderBuffer(max_buffer_per_flow=10, origin_ns=_T0)
    rid = MessageId.random()

    rb.accept(_flow_frame(FrameType.REQ, rid, 0), _T0)

    end = _flow_frame(FrameType.END, rid, 1)
    r = rb.accept(end, _T0)
    assert len(r) == 1
    assert r[0].frame_type == FrameType.END
    assert r[0].seq == 1


# TEST460: Terminal ERR frame flows through correctly
def test_460_reorder_buffer_err_frame():
    rb = ReorderBuffer(max_buffer_per_flow=10, origin_ns=_T0)
    rid = MessageId.random()

    rb.accept(_flow_frame(FrameType.REQ, rid, 0), _T0)

    err = _flow_frame(FrameType.ERR, rid, 1)
    r = rb.accept(err, _T0)
    assert len(r) == 1
    assert r[0].frame_type == FrameType.ERR
    assert r[0].seq == 1
    assert r[0].seq == 1


# =========================================================================
# Tests 491-528, 902-904, 907 — checksum, chunk_index, chunk_count, CBOR roundtrips
# =========================================================================

from capdag.bifaci.io import encode_frame, decode_frame, InvalidFrameError


# TEST491: Frame::chunk constructor requires and sets chunk_index and checksum
def test_491_chunk_requires_chunk_index_and_checksum():
    req_id = MessageId.random()
    payload = b"test data"
    checksum = compute_checksum(payload)

    frame = Frame.chunk(req_id, "stream-1", 0, payload, 5, checksum)

    assert frame.frame_type == FrameType.CHUNK
    assert frame.chunk_index == 5, "chunk_index must be set"
    assert frame.checksum == checksum, "checksum must be set"
    assert frame.payload == payload


# TEST492: Frame::stream_end constructor requires and sets chunk_count
def test_492_stream_end_requires_chunk_count():
    req_id = MessageId.random()
    frame = Frame.stream_end(req_id, "stream-1", 42)

    assert frame.frame_type == FrameType.STREAM_END
    assert frame.chunk_count == 42, "chunk_count must be set"
    assert frame.stream_id == "stream-1"


# TEST493: compute_checksum produces correct FNV-1a hash for known test vectors
def test_493_compute_checksum_fnv1a_test_vectors():
    assert compute_checksum(b"") == 0xcbf29ce484222325, "empty string hash"
    assert compute_checksum(b"a") == 0xaf63dc4c8601ec8c, "single byte 'a'"
    assert compute_checksum(b"foobar") == 0x85944171f73967e8, "foobar string"


# TEST494: compute_checksum is deterministic
def test_494_compute_checksum_deterministic():
    data = b"test data for hashing"
    hash1 = compute_checksum(data)
    hash2 = compute_checksum(data)
    hash3 = compute_checksum(data)
    assert hash1 == hash2
    assert hash2 == hash3


# TEST495: CBOR decode REJECTS CHUNK frame missing chunk_index field
def test_495_cbor_rejects_chunk_without_chunk_index():
    req_id = MessageId.random()
    payload = b"data"
    checksum = compute_checksum(payload)

    # Create frame without chunk_index to simulate corruption
    frame = Frame.new(FrameType.CHUNK, req_id)
    frame.stream_id = "s1"
    frame.payload = payload
    frame.checksum = checksum
    # chunk_index deliberately missing (None)

    encoded = encode_frame(frame)

    with pytest.raises(InvalidFrameError, match="chunk_index"):
        decode_frame(encoded)


# TEST496: CBOR decode REJECTS CHUNK frame missing checksum field
def test_496_cbor_rejects_chunk_without_checksum():
    req_id = MessageId.random()
    payload = b"data"

    frame = Frame.new(FrameType.CHUNK, req_id)
    frame.stream_id = "s1"
    frame.payload = payload
    frame.chunk_index = 0
    # checksum deliberately missing (None)

    encoded = encode_frame(frame)

    with pytest.raises(InvalidFrameError, match="checksum"):
        decode_frame(encoded)


# TEST497: Verify CHUNK frame with corrupted payload is rejected by checksum
def test_497_chunk_corrupted_payload_rejected():
    req_id = MessageId.random()
    payload = b"original data"
    checksum = compute_checksum(payload)

    frame = Frame.chunk(req_id, "s1", 0, payload, 0, checksum)

    # Verify valid frame — should not raise
    verify_chunk_checksum(frame)

    # Corrupt the payload — should raise
    frame.payload = b"corrupted!"
    with pytest.raises(ValueError, match="checksum mismatch"):
        verify_chunk_checksum(frame)


# TEST498: routing_id field roundtrips through CBOR encoding
def test_498_routing_id_cbor_roundtrip():
    req_id = MessageId.random()
    routing_id = MessageId.random()

    frame = Frame.req(req_id, 'cap:in="media:void";test;out="media:void"', b"", "text/plain")
    frame.routing_id = routing_id

    encoded = encode_frame(frame)
    decoded = decode_frame(encoded)

    assert decoded.routing_id == routing_id, "routing_id must roundtrip"
    assert decoded.id == req_id


# TEST499: chunk_index and checksum roundtrip through CBOR encoding
def test_499_chunk_index_checksum_cbor_roundtrip():
    req_id = MessageId.random()
    payload = b"test payload"
    checksum = compute_checksum(payload)

    frame = Frame.chunk(req_id, "s1", 0, payload, 7, checksum)

    encoded = encode_frame(frame)
    decoded = decode_frame(encoded)

    assert decoded.chunk_index == 7, "chunk_index must roundtrip"
    assert decoded.checksum == checksum, "checksum must roundtrip"
    assert decoded.payload == payload


# TEST500: chunk_count roundtrips through CBOR encoding
def test_500_chunk_count_cbor_roundtrip():
    req_id = MessageId.random()

    frame = Frame.stream_end(req_id, "s1", 42)

    encoded = encode_frame(frame)
    decoded = decode_frame(encoded)

    assert decoded.chunk_count == 42, "chunk_count must roundtrip"
    assert decoded.stream_id == "s1"


# TEST501: Frame::new initializes new fields to None
def test_501_frame_new_initializes_optional_fields_none():
    frame = Frame.new(FrameType.REQ, MessageId.random())

    assert frame.routing_id is None
    assert frame.chunk_index is None
    assert frame.chunk_count is None
    assert frame.checksum is None


# TEST502: Keys module has constants for new fields
def test_502_keys_module_new_field_constants():
    assert Keys.ROUTING_ID == 13
    assert Keys.INDEX == 14
    assert Keys.CHUNK_COUNT == 15
    assert Keys.CHECKSUM == 16


# TEST503: compute_checksum handles empty data correctly
def test_503_compute_checksum_empty_data():
    h = compute_checksum(b"")
    assert h == 0xcbf29ce484222325, "empty data should produce FNV offset basis"


# TEST504: compute_checksum handles large payloads without overflow
def test_504_compute_checksum_large_payload():
    large_data = bytes([0xAA] * 1_000_000)
    h = compute_checksum(large_data)
    assert h != 0, "large payload should produce non-zero hash"

    h2 = compute_checksum(large_data)
    assert h == h2, "large payload hash must be deterministic"


# TEST505: chunk_with_offset sets chunk_index correctly
def test_505_chunk_with_offset_sets_chunk_index():
    req_id = MessageId.random()
    payload = b"data"
    checksum = compute_checksum(payload)

    frame = Frame.chunk_with_offset(
        req_id=req_id,
        stream_id="s1",
        seq=0,
        payload=payload,
        offset=1024,
        total_len=10000,
        is_last=False,
        chunk_index=5,
        checksum=checksum,
    )

    assert frame.chunk_index == 5, "chunk_index must be set"
    assert frame.checksum == checksum, "checksum must be set"
    assert frame.offset == 1024


# TEST506: Different data produces different checksums
def test_506_compute_checksum_different_data_different_hash():
    data1 = b"hello"
    data2 = b"world"

    hash1 = compute_checksum(data1)
    hash2 = compute_checksum(data2)

    assert hash1 != hash2, "different data must produce different hashes"


# TEST507: ReorderBuffer isolates flows by XID (routing_id) - same RID different XIDs
def test_507_reorder_buffer_xid_isolation():
    buf = ReorderBuffer(max_buffer_per_flow=64, origin_ns=_T0)
    rid = MessageId.random()
    xid_a = MessageId.random()
    xid_b = MessageId.random()

    def make_xid_frame(rid, xid, seq):
        f = Frame.new(FrameType.CHUNK, rid)
        f.seq = seq
        f.routing_id = xid
        return f

    # Flow A: receive seq 1 first
    ready_a1 = buf.accept(make_xid_frame(rid, xid_a, 1), _T0)
    assert len(ready_a1) == 0, "xid_a seq 1 buffered"

    # Flow B: receive seq 0 (different flow, should deliver immediately)
    ready_b0 = buf.accept(make_xid_frame(rid, xid_b, 0), _T0)
    assert len(ready_b0) == 1, "xid_b seq 0 delivers immediately"

    # Flow A: receive seq 0, should deliver 0+1
    ready_a0 = buf.accept(make_xid_frame(rid, xid_a, 0), _T0)
    assert len(ready_a0) == 2, "xid_a delivers 0 and buffered 1"
    assert ready_a0[0].seq == 0
    assert ready_a0[1].seq == 1


# TEST508: ReorderBuffer rejects duplicate seq already in buffer
def test_508_reorder_buffer_duplicate_buffered_seq():
    buf = ReorderBuffer(max_buffer_per_flow=64, origin_ns=_T0)
    rid = MessageId.random()

    # Buffer seq 1 (waiting for seq 0)
    buf.accept(_flow_frame(FrameType.CHUNK, rid, 1), _T0)

    # Try to buffer seq 1 again - this is a duplicate
    with pytest.raises(Exception, match="stale|duplicate"):
        buf.accept(_flow_frame(FrameType.CHUNK, rid, 1), _T0)


# TEST509: ReorderBuffer handles large seq gaps without DOS
def test_509_reorder_buffer_large_gap_rejected():
    buf = ReorderBuffer(max_buffer_per_flow=64, origin_ns=_T0)
    rid = MessageId.random()

    buf.accept(_flow_frame(FrameType.REQ, rid, 0), _T0)

    # Buffer frames until we hit the limit
    for seq in range(2, 66):
        buf.accept(_flow_frame(FrameType.CHUNK, rid, seq), _T0)

    # This should overflow the buffer
    with pytest.raises(Exception, match="overflow"):
        buf.accept(_flow_frame(FrameType.CHUNK, rid, 66), _T0)


# TEST510: ReorderBuffer with multiple interleaved gaps fills correctly
def test_510_reorder_buffer_multiple_gaps():
    buf = ReorderBuffer(max_buffer_per_flow=64, origin_ns=_T0)
    rid = MessageId.random()

    # Send: 0, 3, 5, then fill the gaps
    ready0 = buf.accept(_flow_frame(FrameType.REQ, rid, 0), _T0)
    assert len(ready0) == 1

    ready3 = buf.accept(_flow_frame(FrameType.CHUNK, rid, 3), _T0)
    assert len(ready3) == 0, "seq 3 buffered"

    ready5 = buf.accept(_flow_frame(FrameType.CHUNK, rid, 5), _T0)
    assert len(ready5) == 0, "seq 5 buffered"

    # Fill gap with seq 1
    ready1 = buf.accept(_flow_frame(FrameType.CHUNK, rid, 1), _T0)
    assert len(ready1) == 1, "only seq 1 delivered, still missing 2"

    # Fill gap with seq 2 - should deliver 2, 3
    ready2 = buf.accept(_flow_frame(FrameType.CHUNK, rid, 2), _T0)
    assert len(ready2) == 2, "delivers 2 and 3"
    assert ready2[0].seq == 2
    assert ready2[1].seq == 3

    # Fill final gap with seq 4 - should deliver 4, 5
    ready4 = buf.accept(_flow_frame(FrameType.CHUNK, rid, 4), _T0)
    assert len(ready4) == 2, "delivers 4 and 5"
    assert ready4[0].seq == 4
    assert ready4[1].seq == 5


# TEST511: ReorderBuffer cleanup with buffered frames discards them
def test_511_reorder_buffer_cleanup_with_buffered_frames():
    buf = ReorderBuffer(max_buffer_per_flow=64, origin_ns=_T0)
    rid = MessageId.random()

    buf.accept(_flow_frame(FrameType.REQ, rid, 0), _T0)
    buf.accept(_flow_frame(FrameType.CHUNK, rid, 2), _T0)  # buffered
    buf.accept(_flow_frame(FrameType.CHUNK, rid, 3), _T0)  # buffered

    key = FlowKey(rid.to_string(), "")
    buf.cleanup_flow(key)

    # After cleanup, seq 0 should work again (flow reset)
    ready = buf.accept(_flow_frame(FrameType.REQ, rid, 0), _T0)
    assert len(ready) == 1
    assert ready[0].seq == 0


# TEST512: ReorderBuffer delivers burst of consecutive buffered frames
def test_512_reorder_buffer_burst_delivery():
    buf = ReorderBuffer(max_buffer_per_flow=64, origin_ns=_T0)
    rid = MessageId.random()

    # Buffer seq 1-10 (all waiting for seq 0)
    for seq in range(1, 11):
        ready = buf.accept(_flow_frame(FrameType.CHUNK, rid, seq), _T0)
        assert len(ready) == 0, f"seq {seq} buffered"

    # Now send seq 0 - should deliver all 11 frames at once
    ready = buf.accept(_flow_frame(FrameType.REQ, rid, 0), _T0)
    assert len(ready) == 11, "delivers seq 0 plus 10 buffered frames"
    for i, frame in enumerate(ready):
        assert frame.seq == i, f"frame {i} has correct seq"


# TEST513: ReorderBuffer different frame types in same flow maintain order
def test_513_reorder_buffer_mixed_types_same_flow():
    buf = ReorderBuffer(max_buffer_per_flow=64, origin_ns=_T0)
    rid = MessageId.random()

    req = Frame.new(FrameType.REQ, rid)
    req.seq = 1
    log = Frame.new(FrameType.LOG, rid)
    log.seq = 2
    chunk = Frame.new(FrameType.CHUNK, rid)
    chunk.seq = 0

    # Send out of order: REQ(1), LOG(2), then CHUNK(0)
    buf.accept(req, _T0)  # buffered
    buf.accept(log, _T0)  # buffered

    ready = buf.accept(chunk, _T0)
    assert len(ready) == 3, "all three frames delivered in order"
    assert ready[0].frame_type == FrameType.CHUNK
    assert ready[1].frame_type == FrameType.REQ
    assert ready[2].frame_type == FrameType.LOG


# TEST514: ReorderBuffer with XID cleanup doesn't affect different XID
def test_514_reorder_buffer_xid_cleanup_isolation():
    buf = ReorderBuffer(max_buffer_per_flow=64, origin_ns=_T0)
    rid = MessageId.random()
    xid_a = MessageId.random()
    xid_b = MessageId.random()

    def make_xid_frame(rid, xid, seq):
        f = Frame.new(FrameType.CHUNK, rid)
        f.seq = seq
        f.routing_id = xid
        return f

    buf.accept(make_xid_frame(rid, xid_a, 0), _T0)
    buf.accept(make_xid_frame(rid, xid_b, 0), _T0)

    # Cleanup flow A
    key_a = FlowKey(rid.to_string(), xid_a.to_string())
    buf.cleanup_flow(key_a)

    # Flow B should still expect seq 1
    ready = buf.accept(make_xid_frame(rid, xid_b, 1), _T0)
    assert len(ready) == 1
    assert ready[0].seq == 1

    # Flow A was reset, seq 0 works again
    ready_a = buf.accept(make_xid_frame(rid, xid_a, 0), _T0)
    assert len(ready_a) == 1


# TEST515: ReorderBuffer overflow error includes diagnostic information
def test_515_reorder_buffer_overflow_error_details():
    max_buffer = 3
    buf = ReorderBuffer(max_buffer_per_flow=max_buffer, origin_ns=_T0)
    rid = MessageId.random()

    # Fill buffer to capacity
    for seq in range(1, 4):
        buf.accept(_flow_frame(FrameType.CHUNK, rid, seq), _T0)

    # Overflow
    with pytest.raises(Exception, match="overflow") as exc_info:
        buf.accept(_flow_frame(FrameType.CHUNK, rid, 4), _T0)

    err = str(exc_info.value)
    assert "overflow" in err.lower()


# TEST516: ReorderBuffer stale error includes diagnostic information
def test_516_reorder_buffer_stale_error_details():
    buf = ReorderBuffer(max_buffer_per_flow=64, origin_ns=_T0)
    rid = MessageId.random()

    buf.accept(_flow_frame(FrameType.REQ, rid, 0), _T0)
    buf.accept(_flow_frame(FrameType.CHUNK, rid, 1), _T0)
    buf.accept(_flow_frame(FrameType.CHUNK, rid, 2), _T0)

    # Send stale seq 1
    with pytest.raises(Exception, match="stale|duplicate"):
        buf.accept(_flow_frame(FrameType.CHUNK, rid, 1), _T0)


# TEST517: FlowKey with None XID differs from Some(xid)
def test_517_flow_key_none_vs_some_xid():
    rid = MessageId.random()
    xid = MessageId.random()

    key_none = FlowKey(rid=rid, xid=None)
    key_some = FlowKey(rid=rid, xid=xid)

    assert key_none != key_some, "None XID must differ from Some(xid)"
    assert hash(key_none) != hash(key_some), "different XID states must hash differently"


# TEST518: ReorderBuffer handles zero-length ready vec correctly
def test_518_reorder_buffer_empty_ready_vec():
    buf = ReorderBuffer(max_buffer_per_flow=64, origin_ns=_T0)
    rid = MessageId.random()

    # Send seq 1 first - should return empty list (buffered)
    ready = buf.accept(_flow_frame(FrameType.CHUNK, rid, 1), _T0)
    assert len(ready) == 0, "buffered frame returns empty list"


# TEST519: ReorderBuffer state persists across accept calls
def test_519_reorder_buffer_state_persistence():
    buf = ReorderBuffer(max_buffer_per_flow=64, origin_ns=_T0)
    rid = MessageId.random()

    # First call: buffer seq 2
    buf.accept(_flow_frame(FrameType.CHUNK, rid, 2), _T0)

    # Second call: send seq 1, should still be buffered (missing 0)
    ready = buf.accept(_flow_frame(FrameType.CHUNK, rid, 1), _T0)
    assert len(ready) == 0, "seq 1 buffered, still waiting for seq 0"

    # Third call: send seq 0, should deliver 0, 1, 2
    ready = buf.accept(_flow_frame(FrameType.REQ, rid, 0), _T0)
    assert len(ready) == 3, "state persisted correctly"


# TEST520: ReorderBuffer max_buffer_per_flow is per-flow not global
def test_520_reorder_buffer_per_flow_limit():
    buf = ReorderBuffer(max_buffer_per_flow=2, origin_ns=_T0)
    rid_a = MessageId.random()
    rid_b = MessageId.random()

    # Flow A: buffer 2 frames (at limit)
    buf.accept(_flow_frame(FrameType.CHUNK, rid_a, 1), _T0)
    buf.accept(_flow_frame(FrameType.CHUNK, rid_a, 2), _T0)

    # Flow B: can still buffer 2 frames (separate limit)
    buf.accept(_flow_frame(FrameType.CHUNK, rid_b, 1), _T0)
    buf.accept(_flow_frame(FrameType.CHUNK, rid_b, 2), _T0)

    # Flow A: overflow
    with pytest.raises(Exception, match="overflow"):
        buf.accept(_flow_frame(FrameType.CHUNK, rid_a, 3), _T0)

    # Flow B: also overflow
    with pytest.raises(Exception, match="overflow"):
        buf.accept(_flow_frame(FrameType.CHUNK, rid_b, 3), _T0)


# TEST7198: relay_notify_limits refuses a RelayNotify whose limits are not all present and positive integers, naming the key: initial_credit missing, max_chunk zero, max_frame text. relay_notify_manifest refuses a RelayNotify with no manifest.
def test_7198_relay_notify_limits_are_read_strictly():
    def with_meta(change):
        limits = Limits.default()
        frame = Frame.relay_notify(
            b"{}", limits.max_frame, limits.max_chunk, limits.max_reorder_buffer, limits.initial_credit
        )
        change(frame.meta)
        return frame

    cases = [
        ("initial_credit", lambda m: m.pop("initial_credit")),
        ("max_chunk", lambda m: m.__setitem__("max_chunk", 0)),
        ("max_frame", lambda m: m.__setitem__("max_frame", "big")),
    ]
    for key, change in cases:
        with pytest.raises(ProtocolError, match=key):
            with_meta(change).relay_notify_limits()
    with pytest.raises(ProtocolError, match="manifest"):
        with_meta(lambda m: m.pop("manifest")).relay_notify_manifest()
    whole = with_meta(lambda m: None).relay_notify_limits()
    assert whole.initial_credit == Limits.default().initial_credit


# TEST521: RelayNotify CBOR roundtrip preserves manifest and limits
def test_521_relay_notify_cbor_roundtrip():
    manifest = b'{"caps":["cap:in=\\"media:void\\";convert;out=\\"media:image\\""}'
    frame = Frame.relay_notify(manifest, 3_000_000, 256_000, 128)

    encoded = encode_frame(frame)
    decoded = decode_frame(encoded)

    assert decoded.frame_type == FrameType.RELAY_NOTIFY
    assert decoded.relay_notify_manifest() == manifest, "manifest must roundtrip"

    decoded_limits = decoded.relay_notify_limits()
    assert decoded_limits is not None, "limits must be present"
    assert decoded_limits.max_frame == 3_000_000, "max_frame must roundtrip"
    assert decoded_limits.max_chunk == 256_000, "max_chunk must roundtrip"
    assert decoded_limits.max_reorder_buffer == 128, "max_reorder_buffer must roundtrip"


# TEST522: RelayState CBOR roundtrip preserves payload
def test_522_relay_state_cbor_roundtrip():
    state_data = b'{"memory_mb":8192,"cpu_cores":16,"active_flows":42}'
    frame = Frame.relay_state(state_data)

    encoded = encode_frame(frame)
    decoded = decode_frame(encoded)

    assert decoded.frame_type == FrameType.RELAY_STATE
    assert decoded.payload == state_data, "state payload must roundtrip exactly"
    assert decoded.id == MessageId(0)


# TEST523: is_flow_frame returns false for RelayNotify
def test_523_relay_notify_not_flow_frame():
    frame = Frame.relay_notify(b"test", DEFAULT_MAX_FRAME, DEFAULT_MAX_CHUNK)
    assert not frame.is_flow_frame(), "RelayNotify must not be a flow frame"


# TEST524: is_flow_frame returns false for RelayState
def test_524_relay_state_not_flow_frame():
    frame = Frame.relay_state(b"test")
    assert not frame.is_flow_frame(), "RelayState must not be a flow frame"


# TEST525: RelayNotify with empty manifest is valid
def test_525_relay_notify_empty_manifest():
    frame = Frame.relay_notify(b"", DEFAULT_MAX_FRAME, DEFAULT_MAX_CHUNK)
    assert frame.frame_type == FrameType.RELAY_NOTIFY
    assert frame.relay_notify_manifest() == b""


# TEST526: RelayState with empty payload is valid
def test_526_relay_state_empty_payload():
    frame = Frame.relay_state(b"")
    assert frame.frame_type == FrameType.RELAY_STATE
    assert frame.payload == b""


# TEST527: RelayNotify with large manifest roundtrips correctly
def test_527_relay_notify_large_manifest():
    parts = [f'"cap:in=\\"media:void\\";op{i};out=\\"media:void\\""' for i in range(100)]
    large_manifest = ('{"cap_groups":[{"name":"default","caps":[' + ",".join(parts) + "]}]}").encode()

    frame = Frame.relay_notify(large_manifest, DEFAULT_MAX_FRAME, DEFAULT_MAX_CHUNK)

    encoded = encode_frame(frame)
    decoded = decode_frame(encoded)

    assert decoded.relay_notify_manifest() == large_manifest


# TEST528: RelayNotify and RelayState use MessageId::Uint(0)
def test_528_relay_frames_use_uint_zero_id():
    notify = Frame.relay_notify(b"test", DEFAULT_MAX_FRAME, DEFAULT_MAX_CHUNK)
    state = Frame.relay_state(b"test")

    assert notify.id == MessageId(0), "RelayNotify must use Uint(0) as sentinel ID"
    assert state.id == MessageId(0), "RelayState must use Uint(0) as sentinel ID"


# TEST902: Verify FNV-1a checksum handles empty data
def test_902_compute_checksum_empty():
    checksum = compute_checksum(b"")
    assert checksum == 0xcbf29ce484222325, "empty data produces FNV offset basis"


# TEST903: Verify CHUNK frame can store chunk_index and checksum fields
def test_903_chunk_with_chunk_index_and_checksum():
    rid = MessageId.random()
    payload = b"chunk data"
    checksum = compute_checksum(payload)

    frame = Frame.chunk(rid, "test-stream", 5, payload, 3, checksum)

    assert frame.frame_type == FrameType.CHUNK
    assert frame.id == rid
    assert frame.stream_id == "test-stream"
    assert frame.seq == 5
    assert frame.chunk_index == 3, "chunk_index should be set"
    assert frame.checksum == checksum, "checksum should be set"


# TEST904: Verify STREAM_END frame can store chunk_count field
def test_904_stream_end_with_chunk_count():
    rid = MessageId.random()
    frame = Frame.stream_end(rid, "test-stream", 42)

    assert frame.frame_type == FrameType.STREAM_END
    assert frame.id == rid
    assert frame.stream_id == "test-stream"
    assert frame.chunk_count == 42, "chunk_count should be set"


# TEST6672: CBOR decode ACCEPTS STREAM_END without chunk_count — unbounded streams make no length promise (v3, L16)
def test_6672_cbor_accepts_stream_end_without_chunk_count():
    req_id = MessageId.random()

    frame = Frame.stream_end_unbounded(req_id, "s1")
    assert frame.chunk_count is None

    encoded = encode_frame(frame)
    decoded = decode_frame(encoded)
    assert decoded.frame_type == FrameType.STREAM_END
    assert decoded.id == req_id
    assert decoded.stream_id == "s1"
    assert decoded.chunk_count is None, "absent chunk_count must decode as None, not a default"


# TEST7010: CREDIT frame round-trips encode/decode with rid, stream_id, and credit count
def test_7010_credit_frame_roundtrip():
    rid = MessageId.random()
    frame = Frame.credit(rid, "s1", 17, CreditDirection.RESPONSE)
    assert frame.credit_count() == 17

    decoded = decode_frame(encode_frame(frame))
    assert decoded.frame_type == FrameType.CREDIT
    assert decoded.id == rid
    assert decoded.stream_id == "s1"
    assert decoded.credit_count() == 17
    assert decoded.credit_direction() == CreditDirection.RESPONSE, \
        "the routing direction must survive the wire (L11)"

    # Stream-less grant (request's sole stream) round-trips too
    frame = Frame.credit(rid, None, 3, CreditDirection.REQUEST)
    decoded = decode_frame(encode_frame(frame))
    assert decoded.stream_id is None
    assert decoded.credit_count() == 3
    assert decoded.credit_direction() == CreditDirection.REQUEST

    # A Credit frame with no direction reports None — hosts drop it as
    # unroutable (counted), since (xid, rid) alone cannot place it.
    dirless = Frame.new(FrameType.CREDIT, MessageId.new_uuid())
    dirless.credit = 1
    assert dirless.credit_direction() is None

    # credit_count is None on non-Credit frames even if the field is set
    chunkish = Frame.new(FrameType.LOG, rid)
    chunkish.credit = 9
    assert chunkish.credit_count() is None


# TEST7011: CREDIT is a non-flow frame — no seq assigned, passes the reorder buffer untouched regardless of flow state
def test_7011_credit_is_non_flow():
    rid = MessageId.random()

    # SeqAssigner leaves Credit at seq 0 while flow frames advance
    assigner = SeqAssigner()
    chunk = Frame.chunk(rid, "s1", 0, b"\x01", 0, 1)
    assigner.assign(chunk)
    assert chunk.seq == 0
    credit = Frame.credit(rid, "s1", 4, CreditDirection.RESPONSE)
    assigner.assign(credit)
    assert credit.seq == 0, "Credit must not consume a flow seq"
    chunk2 = Frame.chunk(rid, "s1", 0, b"\x02", 1, 1)
    assigner.assign(chunk2)
    assert chunk2.seq == 1, "flow seq must be contiguous across a Credit"

    # ReorderBuffer returns Credit immediately even while the flow is gapped
    buffer = ReorderBuffer(8, _T0)
    gapped = Frame.chunk(rid, "s1", 5, b"\x03", 5, 1)
    gapped.seq = 5
    assert buffer.accept(gapped, _T0) == [], "out-of-order flow frame must be buffered"
    credit = Frame.credit(rid, "s1", 4, CreditDirection.RESPONSE)
    delivered = buffer.accept(credit, _T0)
    assert len(delivered) == 1, "Credit must bypass the reorder buffer and deliver immediately"
    assert delivered[0].frame_type == FrameType.CREDIT


# TEST7012: STREAM_START unbounded flag round-trips through CBOR; absent flag means bounded
def test_7012_stream_start_unbounded_roundtrip():
    rid = MessageId.random()
    bounded = Frame.stream_start(rid, "s1", "media:enc=utf8", False)
    assert not bounded.is_unbounded()
    decoded = decode_frame(encode_frame(bounded))
    assert not decoded.is_unbounded(), "absent flag must read as bounded"
    assert decoded.unbounded is None, "bounded frames omit the key"

    unbounded = Frame.stream_start_unbounded(rid, "s2", "media:enc=utf8", True)
    assert unbounded.is_unbounded()
    decoded = decode_frame(encode_frame(unbounded))
    assert decoded.is_unbounded()
    assert decoded.stream_id == "s2"
    assert decoded.is_sequence is True


# TEST7013: CBOR decode REJECTS a CREDIT frame missing its credit count
def test_7013_cbor_rejects_credit_without_count():
    frame = Frame.new(FrameType.CREDIT, MessageId.random())
    frame.stream_id = "s1"
    # credit deliberately missing

    encoded = encode_frame(frame)
    with pytest.raises(InvalidFrameError, match="credit"):
        decode_frame(encoded)


# TEST7026: An out-of-order terminal is buffered until the gap fills; buffered pre-terminal frames flush ahead of it in seq order, and only then may the flow be cleaned up
def test_7026_reorder_flushes_pre_terminal_before_cleanup():
    rid = MessageId.random()
    buffer = ReorderBuffer(8, _T0)

    def mk(seq, ftype):
        f = Frame.new(ftype, rid)
        f.seq = seq
        return f

    # seq 0 delivers immediately.
    delivered = buffer.accept(mk(0, FrameType.CHUNK), _T0)
    assert len(delivered) == 1

    # seq 2 (chunk) and seq 3 (END) arrive out of order — both buffered,
    # nothing delivered, no premature cleanup possible.
    assert buffer.accept(mk(2, FrameType.CHUNK), _T0) == []
    assert buffer.accept(mk(3, FrameType.END), _T0) == []

    # The gap fills: seq 1 arrives -> 1, 2, 3(END) all deliver in order.
    # The terminal is DELIVERED strictly after every pre-terminal frame.
    delivered = buffer.accept(mk(1, FrameType.CHUNK), _T0)
    seqs = [f.seq for f in delivered]
    assert seqs == [1, 2, 3]
    assert delivered[-1].frame_type == FrameType.END

    # Cleanup after delivered terminal (as the relay does, post-drain):
    # the flow state resets and a fresh flow under the same key starts
    # cleanly at seq 0.
    buffer.cleanup_flow(FlowKey.from_frame(delivered[2]))
    fresh = buffer.accept(mk(0, FrameType.CHUNK), _T0)
    assert len(fresh) == 1, "cleaned flow accepts a fresh seq 0"


# TEST7014: END terminal meta (progress, message) round-trips; successful END without progress reads as 1.0; failed END without progress reads as None
def test_7014_end_terminal_meta_roundtrip():
    rid = MessageId.random()

    # Explicit terminal progress + message round-trip
    end = Frame.end_ok_with(rid, None, 0.87, "partial corpus")
    decoded = decode_frame(encode_frame(end))
    assert decoded.final_progress() == 0.87
    assert decoded.final_message() == "partial corpus"
    assert decoded.exit_code() == 0, "end_ok_with implies success"

    # Successful END with no explicit progress reads as 1.0
    end = Frame.end_ok(rid, None)
    decoded = decode_frame(encode_frame(end))
    assert decoded.final_progress() == 1.0
    assert decoded.final_message() is None

    # Non-successful END (no exit_code) with no explicit progress: None —
    # failure must not synthesize a completion value.
    end = Frame.end(rid, None)
    decoded = decode_frame(encode_frame(end))
    assert decoded.final_progress() is None

    # Non-END frames never report a final progress
    log = Frame.progress(rid, 0.5, "halfway")
    assert log.final_progress() is None


# TEST1162: Heartbeat frames preserve self-reported memory values stored in metadata.
def test_1162_heartbeat_frame_with_memory_meta():
    id = MessageId.random()
    frame = Frame.heartbeat(id)

    # Simulate cartridge attaching memory info to heartbeat response
    frame.meta = {
        "footprint_mb": 4096,
        "rss_mb": 5120,
    }

    assert frame.frame_type == FrameType.HEARTBEAT
    assert frame.id == id

    # Verify memory values can be extracted
    assert frame.meta["footprint_mb"] == 4096, \
        f"Expected footprint_mb=4096, got {frame.meta['footprint_mb']}"
    assert frame.meta["rss_mb"] == 5120, \
        f"Expected rss_mb=5120, got {frame.meta['rss_mb']}"


# TEST1900: ERR attribution is mandatory and strict. Missing and unknown tokens
# are protocol violations rather than compatibility defaults.
def test_1900_err_frame_attribution_class_wire_contract():
    id = MessageId.random()
    classified = Frame.err(id, "CONTEXT_OVERFLOW", AttributionClass.INPUT, "prompt too large")
    assert classified.meta["code"] == "CONTEXT_OVERFLOW"
    assert classified.meta["attribution_class"] == "input"
    assert classified.meta["message"] == "prompt too large"
    assert classified.attribution_class() is AttributionClass.INPUT

    missing = Frame.err(id, "BOOM", AttributionClass.INTERNAL, "x")
    del missing.meta["attribution_class"]
    with pytest.raises(ValueError, match="missing required text attribution_class"):
        missing.attribution_class()

    weird = Frame.err(id, "BOOM", AttributionClass.INTERNAL, "x")
    weird.meta["attribution_class"] = "user-error"
    with pytest.raises(ValueError, match="unknown attribution_class"):
        weird.attribution_class()

    assert AttributionClass.from_wire("user-error") is None
    for c in AttributionClass:
        assert AttributionClass.from_wire(c.as_str()) is c
    assert AttributionClass.INPUT.is_permanent()
    assert AttributionClass.USER.is_permanent()
    assert not any(
        c.is_permanent()
        for c in AttributionClass
        if c not in (AttributionClass.INPUT, AttributionClass.USER)
    )

    malformed_arg = Frame.err(id, "BOOM", AttributionClass.INTERNAL, "x")
    malformed_arg.meta["arg_urn"] = 7
    with pytest.raises(ValueError, match="arg_urn must be text"):
        malformed_arg.attribution_arg_urn()

    malformed_arg.meta["arg_urn"] = ""
    with pytest.raises(ValueError, match="arg_urn must not be empty"):
        malformed_arg.attribution_arg_urn()




# TEST7105: an ERR frame built WITH an argument attribution round-trips its
# full declared identity through encode/decode — the meta map carries the
# `arg_urn` key, attribution_arg_urn() returns the URN, and code/class/message stay
# intact (docs/failure-taxonomy.md).
def test_7105_err_frame_arg_urn_roundtrip():
    from capdag.bifaci.frame import AttributionClass

    rid = MessageId.random()
    arg_urn = "media:prompt;str;utf8"

    frame = Frame.err(
        rid, "CONTEXT_OVERFLOW", AttributionClass.INPUT, "prompt exceeds context window",
        arg_urn,
    )
    decoded = decode_frame(encode_frame(frame))

    assert decoded.meta["arg_urn"] == arg_urn, \
        "the encoded ERR meta must carry the arg_urn key verbatim"
    assert decoded.attribution_arg_urn() == arg_urn
    assert decoded.error_code() == "CONTEXT_OVERFLOW"
    assert decoded.attribution_class() is AttributionClass.INPUT
    assert decoded.error_message() == "prompt exceeds context window"


# TEST7203: an ERR frame's hint — what a person does next — crosses the wire
# codec verbatim beside code, class and message; an ERR without one carries no
# `hint` key; a hint that is empty or not text is the emitter's protocol
# violation, never read as no hint. (mirrors Rust TEST7203)
def test_7203_err_frame_hint_roundtrip():
    import pytest
    from capdag.bifaci.frame import AttributionClass

    frame = Frame.err(
        MessageId.random(), "CARTRIDGE_INSTALL_FAILED", AttributionClass.ENVIRONMENT,
        "ggufcartridge is not installed, and installing it failed",
    ).with_hint("capdag cartridge install ggufcartridge")
    decoded = decode_frame(encode_frame(frame))
    assert decoded.meta["hint"] == "capdag cartridge install ggufcartridge", \
        "the wire meta map carries the hint key verbatim"
    assert decoded.error_hint() == "capdag cartridge install ggufcartridge"
    assert decoded.error_code() == "CARTRIDGE_INSTALL_FAILED"
    assert decoded.attribution_class() is AttributionClass.ENVIRONMENT
    assert decoded.error_message() == "ggufcartridge is not installed, and installing it failed"

    plain = decode_frame(encode_frame(Frame.err(MessageId.random(), "X", AttributionClass.INTERNAL, "m")))
    assert "hint" not in plain.meta, "no hint, no key"
    assert plain.error_hint() is None

    plain.meta["hint"] = " "
    with pytest.raises(ValueError):
        plain.error_hint()
    plain.meta["hint"] = 1
    with pytest.raises(ValueError):
        plain.error_hint()
    with pytest.raises(ValueError):
        Frame.log(MessageId.random(), "warn", AttributionClass.INTERNAL, "m").error_hint()


# TEST7117: non-progress LOG carries the same source attribution tuple as ERR,
# including an optional argument URN, through the actual wire codec.
def test_7117_log_frame_arg_urn_roundtrip():
    from capdag.bifaci.frame import AttributionClass

    frame = Frame.log(
        MessageId.random(),
        "warn",
        AttributionClass.RESOURCE,
        "model cache is under memory pressure",
        "media:model-spec",
    )
    decoded = decode_frame(encode_frame(frame))
    assert decoded.frame_type is FrameType.LOG
    assert decoded.log_level() == "warn"
    assert decoded.attribution_class() is AttributionClass.RESOURCE
    assert decoded.attribution_arg_urn() == "media:model-spec"
    assert decoded.log_message() == "model cache is under memory pressure"


# TEST7106: an ERR frame built WITHOUT attribution has NO `arg_urn` key in the
# encoded meta — absent, never an empty string — and attribution_arg_urn() returns
# None (docs/failure-taxonomy.md).
def test_7106_err_frame_without_attribution_has_no_arg_urn():
    from capdag.bifaci.frame import AttributionClass

    rid = MessageId.random()

    frame = Frame.err(rid, "OOM_KILLED", AttributionClass.RESOURCE, "out of memory")
    decoded = decode_frame(encode_frame(frame))

    assert "arg_urn" not in decoded.meta, \
        "an ERR frame without attribution must not carry an arg_urn key at all"
    assert decoded.attribution_arg_urn() is None
    assert decoded.error_code() == "OOM_KILLED"
    assert decoded.attribution_class() is AttributionClass.RESOURCE
    assert decoded.error_message() == "out of memory"


# TEST8111: decode_frame reads narrow-width wire floats into the single
# in-memory float representation, matching the reference decoder (ciborium
# yields f64 for every CBOR float width). The reference ENCODER shrinks
# lossless floats to half-precision on the wire (0.5 travels as 0xf9), so a
# mirror must read a half- or single-precision progress and still expose it
# numerically.
def test_8111_decode_frame_normalizes_narrow_float_widths():
    from capdag.bifaci.io import encode_frame, decode_frame

    encoded = encode_frame(Frame.progress(MessageId.from_cbor(7), 0.5, "halfway"))

    double_half_point = bytes([0xFB, 0x3F, 0xE0, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00])
    half_half_point = bytes([0xF9, 0x38, 0x00])
    single_half_point = bytes([0xFA, 0x3F, 0x00, 0x00, 0x00])
    assert double_half_point in encoded, "fixture must contain double-encoded 0.5"

    from_half = decode_frame(encoded.replace(double_half_point, half_half_point))
    assert from_half.log_progress() == 0.5, "half-precision wire progress must be readable"

    from_single = decode_frame(encoded.replace(double_half_point, single_half_point))
    assert from_single.log_progress() == 0.5, "single-precision wire progress must be readable"


# TEST8112: the relay forwarding hop — decode a cartridge frame whose progress
# rode the wire as half-precision, re-encode it, and decode again: the value
# must survive as a number and the re-encoded bytes must never contain CBOR
# undefined (0xf7). In the Swift mirror this exact hop corrupted progress to
# undefined (read as null by the engine), failing every ForEach body on macOS.
def test_8112_half_precision_progress_survives_decode_encode_relay_hop():
    from capdag.bifaci.io import encode_frame, decode_frame

    encoded = encode_frame(Frame.progress(MessageId.from_cbor(7), 0.5, "halfway"))
    double_half_point = bytes([0xFB, 0x3F, 0xE0, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00])
    half_half_point = bytes([0xF9, 0x38, 0x00])
    assert double_half_point in encoded, "fixture must contain double-encoded 0.5"
    cartridge_wire = encoded.replace(double_half_point, half_half_point)

    received = decode_frame(cartridge_wire)
    forwarded = encode_frame(received)
    assert 0xF7 not in forwarded, "re-encoded frame must not contain CBOR undefined"

    at_engine = decode_frame(forwarded)
    assert at_engine.log_level() == "progress"
    assert at_engine.log_progress() == 0.5, "progress must reach the engine as a number"


# TEST12718: the STREAM_START of a response stream that is not the cap's main
# output names the output it is, beside the type of what it carries; the name
# round-trips through CBOR under key 21, the main output's stream and a
# request stream carry none, and no other frame type may carry one.
def test_12718_stream_start_names_its_output():
    import cbor2
    from capdag.bifaci.io import InvalidFrameError, decode_frame, encode_frame

    rid = MessageId.new_uuid()

    def round_trip(frame: Frame) -> Frame:
        return decode_frame(encode_frame(frame))

    # Two outputs of one cap may carry the same type: the name tells them apart.
    kept = Frame.stream_start(rid, "s1", "media:enc=utf8", False).for_output("media:enc=utf8;kept")
    dropped = Frame.stream_start(rid, "s2", "media:enc=utf8", False).for_output("media:dropped;enc=utf8")
    kept_back, dropped_back = round_trip(kept), round_trip(dropped)
    assert kept_back.output_urn() == "media:enc=utf8;kept"
    assert dropped_back.output_urn() == "media:dropped;enc=utf8"
    assert kept_back.media_urn == dropped_back.media_urn == "media:enc=utf8", \
        "the data's type is its own field"

    # The unbounded form keeps both.
    feed_back = round_trip(
        Frame.stream_start_unbounded(rid, "s3", "media:tick", True).for_output("media:tick")
    )
    assert feed_back.is_unbounded()
    assert feed_back.output_urn() == "media:tick"

    # The main output's stream and a request stream name no output, and the
    # key is not written.
    encoded = encode_frame(Frame.stream_start(rid, "s4", "media:enc=utf8"))
    assert Keys.OUTPUT == 21
    assert 21 not in cbor2.loads(encoded), "a STREAM_START that names no output does not carry key 21"
    assert decode_frame(encoded).output_urn() is None

    # Only a STREAM_START may name an output.
    chunk = Frame.chunk(rid, "s1", 0, b"x", 0, compute_checksum(b"x"))
    chunk.output = kept.output
    with pytest.raises(InvalidFrameError) as refusal:
        decode_frame(encode_frame(chunk))
    assert "output" in str(refusal.value) and "only STREAM_START may" in str(refusal.value)

    # Key 21 that is not text is a malformed frame, not a stream that names
    # no output.
    entries = cbor2.loads(encode_frame(kept))
    assert entries[21] == "media:enc=utf8;kept"
    for malformed in [7, b"media:enc=utf8;kept", None]:
        entries[21] = malformed
        with pytest.raises(InvalidFrameError) as refusal:
            decode_frame(cbor2.dumps(entries))
        assert "text" in str(refusal.value), str(refusal.value)
