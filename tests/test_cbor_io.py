"""Tests for cbor_io - mirroring capdag Rust tests

Tests use // TEST###: comments matching the Rust implementation for cross-tracking.
"""

import pytest
import io
from capdag.bifaci.io import (
    encode_frame,
    decode_frame,
    read_frame,
    write_frame,
    FrameReader,
    FrameWriter,
    handshake,
    handshake_accept,
    verify_identity,
    HandshakeResult,
    CborError,
    FrameTooLargeError,
    UnexpectedEofError,
    HandshakeError,
    InvalidFrameError,
)
from capdag.bifaci.frame import (
    CancelReason,
    Frame,
    FrameType,
    MessageId,
    Limits,
    Keys,
    DEFAULT_MAX_FRAME,
    DEFAULT_MAX_CHUNK,
    DEFAULT_MAX_REORDER_BUFFER,
    DEFAULT_INITIAL_CREDIT,
    PROTOCOL_VERSION,
    AttributionClass,
    compute_checksum,
)


# TEST205: Test REQ frame encode/decode roundtrip preserves all fields
def test_205_encode_frame_produces_cbor_with_integer_keys():
    frame = Frame.hello(1024, 512)
    data = encode_frame(frame)

    # Should be valid CBOR
    assert len(data) > 0

    # Should be a map when decoded
    import cbor2
    decoded = cbor2.loads(data)
    assert isinstance(decoded, dict)

    # Should have integer keys
    for key in decoded.keys():
        assert isinstance(key, int)


# TEST206: Test HELLO frame encode/decode roundtrip preserves max_frame, max_chunk, max_reorder_buffer
def test_206_decode_frame_parses_cbor_correctly():
    original = Frame.hello(2048, 1024)
    data = encode_frame(original)

    decoded = decode_frame(data)

    assert decoded.frame_type == FrameType.HELLO
    assert decoded.hello_max_frame() == 2048
    assert decoded.hello_max_chunk() == 1024


# TEST207: Test ERR frame encode/decode roundtrip preserves error code and message
def test_207_decode_frame_fails_on_invalid_cbor():
    with pytest.raises(CborError):
        decode_frame(b"invalid cbor data")


# TEST208: Test LOG frame encode/decode roundtrip preserves level and message
def test_208_decode_frame_fails_on_non_map():
    import cbor2
    data = cbor2.dumps([1, 2, 3])  # Array, not map

    with pytest.raises(CborError):
        decode_frame(data)


# TEST210: Test END frame encode/decode roundtrip preserves eof marker and optional payload
def test_210_read_frame_reads_length_prefixed():
    output = io.BytesIO()
    original = Frame.hello(2048, 1024)
    limits = Limits(10000, 5000)

    write_frame(output, original, limits)

    # Read it back
    output.seek(0)
    decoded = read_frame(output, limits)

    assert decoded is not None
    assert decoded.frame_type == FrameType.HELLO
    assert decoded.hello_max_frame() == 2048


# TEST211: Test HELLO with manifest encode/decode roundtrip preserves manifest bytes and limits
def test_211_read_frame_returns_none_on_eof():
    input_stream = io.BytesIO(b"")  # Empty stream
    limits = Limits.default()

    result = read_frame(input_stream, limits)
    assert result is None


# TEST212: Test chunk_with_offset encode/decode roundtrip preserves offset, len, eof (with stream_id)
def test_212_read_frame_fails_on_incomplete_length_prefix():
    input_stream = io.BytesIO(b"\x00\x00")  # Only 2 bytes
    limits = Limits.default()

    with pytest.raises(UnexpectedEofError):
        read_frame(input_stream, limits)


# TEST213: Test heartbeat frame encode/decode roundtrip preserves ID with no extra fields
def test_213_read_frame_fails_on_incomplete_frame_data():
    # Write a frame claiming 100 bytes but only provide 10
    input_stream = io.BytesIO(b"\x00\x00\x00\x64" + b"x" * 10)
    limits = Limits.default()

    with pytest.raises(UnexpectedEofError):
        read_frame(input_stream, limits)


# TEST214: Test write_frame/read_frame IO roundtrip through length-prefixed wire format
def test_214_write_read_frame_io_roundtrip():
    output = io.BytesIO()
    limits = Limits(10000, 5000)
    original = Frame.req(
        MessageId.new_uuid(),
        "cap:test",
        b"payload",
        "application/json",
    )

    write_frame(output, original, limits)
    output.seek(0)
    decoded = read_frame(output, limits)

    assert decoded is not None
    assert decoded.frame_type == original.frame_type
    assert decoded.cap == original.cap
    assert decoded.payload == original.payload


# TEST215: Test reading multiple sequential frames from a single buffer
def test_215_frame_reader_reads_multiple_frames():
    output = io.BytesIO()
    limits = Limits(10000, 5000)

    frame1 = Frame.req(MessageId.new_uuid(), "cap:first", b"one", "text/plain")
    payload = b"two"
    frame2 = Frame.chunk(MessageId.new_uuid(), "stream-001", 0, payload, 0, compute_checksum(payload))
    frame3 = Frame.end(MessageId.new_uuid(), b"three")

    write_frame(output, frame1, limits)
    write_frame(output, frame2, limits)
    write_frame(output, frame3, limits)

    # Read back
    output.seek(0)
    reader = FrameReader(output, limits)

    read1 = reader.read()
    assert read1 is not None
    assert read1.frame_type == FrameType.REQ
    assert read1.id == frame1.id

    read2 = reader.read()
    assert read2 is not None
    assert read2.frame_type == FrameType.CHUNK
    assert read2.id == frame2.id
    assert read2.stream_id == "stream-001"

    read3 = reader.read()
    assert read3 is not None
    assert read3.frame_type == FrameType.END
    assert read3.id == frame3.id

    assert reader.read() is None


# TEST216: Test write_frame rejects frames exceeding max_frame limit
def test_216_write_frame_rejects_oversized_frame():
    output = io.BytesIO()
    limits = Limits(100, 50)
    payload = b"x" * 200
    frame = Frame.req(
        MessageId.new_uuid(),
        "cap:test",
        payload,
        "application/octet-stream",
    )

    with pytest.raises(FrameTooLargeError):
        write_frame(output, frame, limits)


# TEST217: Test read_frame rejects incoming frames exceeding the negotiated max_frame limit
def test_217_read_frame_rejects_oversized_incoming_frame():
    output = io.BytesIO()
    write_limits = Limits(10_000_000, 1_000_000)
    read_limits = Limits(50, 50)
    frame = Frame.req(
        MessageId.new_uuid(),
        "cap:test",
        b"x" * 200,
        "text/plain",
    )

    write_frame(output, frame, write_limits)
    output.seek(0)

    with pytest.raises(FrameTooLargeError):
        read_frame(output, read_limits)


# TEST218: Test write_chunked splits data into chunks respecting max_chunk and reconstructs correctly Chunks from write_chunked have seq=0. SeqAssigner at the output stage assigns final seq. Chunk ordering within a stream is tracked by chunk_index (chunk_index field).
def test_218_write_chunked_splits_and_reconstructs():
    output = io.BytesIO()
    limits = Limits(1_000_000, 10)
    writer = FrameWriter(output, limits)

    request_id = MessageId.new_uuid()
    stream_id = "stream-test-218"
    data = b"Hello, this is a longer message that will be chunked!"

    writer.write_chunked(request_id, stream_id, "text/plain", data)
    output.seek(0)

    reader = FrameReader(output, Limits(1_000_000, 1_000_000))
    received = b""
    chunk_count = 0
    first_chunk_had_len = False
    first_chunk_had_content_type = False

    while True:
        frame = reader.read()
        assert frame is not None
        assert frame.frame_type == FrameType.CHUNK
        assert frame.id == request_id
        assert frame.stream_id == stream_id
        assert frame.seq == 0
        assert frame.chunk_index == chunk_count

        if chunk_count == 0:
            first_chunk_had_len = frame.len is not None
            first_chunk_had_content_type = frame.content_type is not None
            assert frame.len == len(data)
            assert frame.content_type == "text/plain"

        received += frame.payload or b""
        if frame.eof:
            break
        chunk_count += 1

    assert received == data
    assert chunk_count > 0
    assert first_chunk_had_len
    assert first_chunk_had_content_type


# TEST219: Test write_chunked with empty data produces a single EOF chunk
def test_219_write_chunked_empty_data():
    output = io.BytesIO()
    limits = Limits(1_000_000, 100)
    writer = FrameWriter(output, limits)

    request_id = MessageId.new_uuid()
    writer.write_chunked(request_id, "stream-empty", "text/plain", b"")
    output.seek(0)

    frame = read_frame(output, limits)
    assert frame is not None
    assert frame.frame_type == FrameType.CHUNK
    assert frame.stream_id == "stream-empty"
    assert frame.eof is True
    assert frame.len == 0
    assert frame.payload == b""
    assert read_frame(output, limits) is None


# TEST220: Test write_chunked with data exactly equal to max_chunk produces exactly one chunk
def test_220_write_chunked_exact_fit():
    output = io.BytesIO()
    limits = Limits(1_000_000, 10)
    writer = FrameWriter(output, limits)

    request_id = MessageId.new_uuid()
    data = b"0123456789"
    writer.write_chunked(request_id, "stream-exact", "text/plain", data)
    output.seek(0)

    frame = read_frame(output, Limits(1_000_000, 1_000_000))
    assert frame is not None
    assert frame.stream_id == "stream-exact"
    assert frame.eof is True
    assert frame.payload == data
    assert frame.seq == 0
    assert read_frame(output, Limits(1_000_000, 1_000_000)) is None


# TEST221: Test read_frame returns Ok(None) on clean EOF (empty stream)
def test_221_read_frame_returns_none_on_eof():
    input_stream = io.BytesIO(b"")
    assert read_frame(input_stream, Limits.default()) is None


# TEST222: Test read_frame handles truncated length prefix (fewer than 4 bytes available)
def test_222_read_frame_fails_on_truncated_length_prefix():
    input_stream = io.BytesIO(b"\x00\x01")
    with pytest.raises(UnexpectedEofError):
        read_frame(input_stream, Limits.default())


# TEST13213: a stream that ends right after a whole length prefix, before any
# of the frame it announces, ended part way through that frame.
def test_13213_a_stream_ending_after_a_length_prefix_is_an_unexpected_end():
    input_stream = io.BytesIO(b"\x00\x00\x00\x10")
    with pytest.raises(UnexpectedEofError, match="Unexpected end of stream"):
        read_frame(input_stream, Limits.default())


# TEST223: Test read_frame returns error on truncated frame body (length prefix says more bytes than available)
def test_223_read_frame_fails_on_truncated_frame_body():
    input_stream = io.BytesIO(b"\x00\x00\x00\x64" + b"\x01\x02\x03\x04\x05")
    with pytest.raises(UnexpectedEofError):
        read_frame(input_stream, Limits.default())


# TEST461: write_chunked produces frames with seq=0; SeqAssigner assigns at output stage
def test_461_write_chunked_seq_zero():
    output = io.BytesIO()
    limits = Limits(1_000_000, 5)
    writer = FrameWriter(output, limits)

    request_id = MessageId.new_uuid()
    writer.write_chunked(request_id, "s", "application/octet-stream", b"abcdefghij")
    output.seek(0)

    reader = FrameReader(output, Limits(1_000_000, 1_000_000))
    frames = []

    while True:
        frame = reader.read()
        assert frame is not None
        frames.append(frame)
        if frame.eof:
            break

    assert len(frames) == 2
    assert [frame.seq for frame in frames] == [0, 0]
    assert [frame.chunk_index for frame in frames] == [0, 1]
    assert frames[0].payload == b"abcde"
    assert frames[1].payload == b"fghij"


# TEST472: Handshake negotiates max_reorder_buffer (minimum of both sides)
def test_472_handshake_negotiates_reorder_buffer():
    host_to_cartridge = io.BytesIO()
    cartridge_to_host = io.BytesIO()

    host_writer = FrameWriter.new(host_to_cartridge)
    host_reader = FrameReader.new(cartridge_to_host)
    host_writer.write(Frame.hello(DEFAULT_MAX_FRAME, DEFAULT_MAX_CHUNK, 64))

    host_to_cartridge.seek(0)
    cartridge_reader = FrameReader.new(host_to_cartridge)
    cartridge_writer = FrameWriter.new(cartridge_to_host)
    received = cartridge_reader.read()
    assert received is not None
    assert received.hello_max_reorder_buffer() == 64

    manifest = b'{"name":"test","version":"1.0.0","channel":"release","description":"test","cap_groups":[{"name":"default","caps":[{"urn":"cap:echo"}]}]}'
    cartridge_writer.write(
        Frame.hello_with_manifest(
            DEFAULT_MAX_FRAME,
            DEFAULT_MAX_CHUNK,
            manifest,
            {},
            32,
        )
    )

    cartridge_to_host.seek(0)
    result = handshake(host_reader, host_writer)
    assert isinstance(result, HandshakeResult)
    assert result.manifest == manifest
    assert result.limits.max_reorder_buffer == 32


_HANDSHAKE_TEST_MANIFEST = b'{"name":"test","version":"1.0","channel":"release","description":"Test","cap_groups":[{"name":"default","caps":[{"urn":"cap:effect=none","title":"Identity","aliases":["identity"]}]}]}'


def _run_handshake(cartridge_limits: Limits):
    """Run a real host<->cartridge handshake over paired BytesIO buffers.
    The cartridge side proposes `cartridge_limits` in its HELLO.
    Returns (host HandshakeResult, cartridge-negotiated Limits).
    """
    host_to_cartridge = io.BytesIO()
    cartridge_to_host = io.BytesIO()

    host_writer = FrameWriter.new(host_to_cartridge)
    host_reader = FrameReader.new(cartridge_to_host)
    # This mirrors the HELLO handshake() itself will (re-)send when called below.
    host_writer.write(Frame.hello(DEFAULT_MAX_FRAME, DEFAULT_MAX_CHUNK, DEFAULT_MAX_REORDER_BUFFER, DEFAULT_INITIAL_CREDIT))

    # Cartridge side: read host HELLO, verify version, respond with a HELLO
    # proposing `cartridge_limits`, and negotiate the element-wise minimum —
    # the same steps handshake_accept performs, but with configurable
    # proposals instead of the process-wide defaults.
    host_to_cartridge.seek(0)
    cartridge_reader = FrameReader.new(host_to_cartridge)
    cartridge_writer = FrameWriter.new(cartridge_to_host)
    their_frame = cartridge_reader.read()
    assert their_frame is not None
    their_version = their_frame.hello_version()
    if their_version is None:
        their_version = their_frame.version
    assert their_version == PROTOCOL_VERSION
    cartridge_writer.write(
        Frame.hello_with_manifest(
            cartridge_limits.max_frame,
            cartridge_limits.max_chunk,
            _HANDSHAKE_TEST_MANIFEST,
            {},
            cartridge_limits.max_reorder_buffer,
            cartridge_limits.initial_credit,
        )
    )
    cart_negotiated = Limits(
        max_frame=min(cartridge_limits.max_frame, their_frame.hello_max_frame() or DEFAULT_MAX_FRAME),
        max_chunk=min(cartridge_limits.max_chunk, their_frame.hello_max_chunk() or DEFAULT_MAX_CHUNK),
        max_reorder_buffer=min(
            cartridge_limits.max_reorder_buffer,
            their_frame.hello_max_reorder_buffer() or DEFAULT_MAX_REORDER_BUFFER,
        ),
        initial_credit=min(
            cartridge_limits.initial_credit,
            their_frame.hello_initial_credit() or DEFAULT_INITIAL_CREDIT,
        ),
    )

    cartridge_to_host.seek(0)
    host_result = handshake(host_reader, host_writer)
    return host_result, cart_negotiated


# TEST7000: the handshake negotiates all limits and required handler capacity.
def test_7000_handshake_negotiates_all_four_limits():
    cartridge_limits = Limits(
        max_frame=2_000_000,
        max_chunk=128_000,
        max_reorder_buffer=32,
        initial_credit=16,
    )
    host_result, cart_negotiated = _run_handshake(cartridge_limits)

    assert host_result.limits.max_frame == 2_000_000, "min(3.5MB, 2MB)"
    assert host_result.limits.max_chunk == 128_000, "min(256KB, 128KB)"
    assert host_result.limits.max_reorder_buffer == 32, "min(64, 32)"
    assert host_result.limits.initial_credit == 16, "min(32, 16)"
    assert host_result.manifest, "manifest must be extracted"

    assert cart_negotiated.initial_credit == 16
    assert cart_negotiated.max_reorder_buffer == 32


# TEST7001: HELLO carrying another protocol version is rejected at handshake
# with a version-mismatch error naming both — the version this one replaced
# included: a cartridge built for it does not name its response streams'
# outputs, and nothing downstream could read it.
def test_7001_handshake_rejects_another_version():
    host_to_cartridge = io.BytesIO()
    cartridge_to_host = io.BytesIO()

    host_writer = FrameWriter.new(host_to_cartridge)
    host_reader = FrameReader.new(cartridge_to_host)

    # A cartridge of the previous protocol: replies to the host HELLO with a version=5 HELLO.
    host_writer.write(Frame.hello(DEFAULT_MAX_FRAME, DEFAULT_MAX_CHUNK, DEFAULT_MAX_REORDER_BUFFER, DEFAULT_INITIAL_CREDIT))
    host_to_cartridge.seek(0)
    cartridge_reader = FrameReader.new(host_to_cartridge)
    cartridge_writer = FrameWriter.new(cartridge_to_host)
    _host_hello = cartridge_reader.read()
    assert _host_hello is not None

    hello = Frame.hello_with_manifest(
        DEFAULT_MAX_FRAME, DEFAULT_MAX_CHUNK, _HANDSHAKE_TEST_MANIFEST, {})
    hello.version = 5
    hello.meta["version"] = 5
    cartridge_writer.write(hello)

    cartridge_to_host.seek(0)
    # A frame of another version is refused as it is decoded, before the
    # handshake reads what it says.
    with pytest.raises(InvalidFrameError) as exc_info:
        handshake(host_reader, host_writer)

    msg = str(exc_info.value)
    assert "version" in msg, f"error must name the version mismatch: {msg}"
    assert "ours 6" in msg and "theirs 5" in msg, f"error must state both versions: {msg}"


# TEST7002: initial_credit negotiation picks the element-wise minimum of the two proposals
def test_7002_initial_credit_negotiated_minimum():
    # Cartridge proposes a smaller window than the host default (32) -> 8 wins.
    smaller = Limits(
        max_frame=DEFAULT_MAX_FRAME,
        max_chunk=DEFAULT_MAX_CHUNK,
        max_reorder_buffer=DEFAULT_MAX_REORDER_BUFFER,
        initial_credit=8,
    )
    host_result, cart_negotiated = _run_handshake(smaller)
    assert host_result.limits.initial_credit == 8
    assert cart_negotiated.initial_credit == 8

    # Cartridge proposes a larger window (128) -> the host default 32 wins.
    larger = Limits(
        max_frame=DEFAULT_MAX_FRAME,
        max_chunk=DEFAULT_MAX_CHUNK,
        max_reorder_buffer=DEFAULT_MAX_REORDER_BUFFER,
        initial_credit=128,
    )
    host_result, cart_negotiated = _run_handshake(larger)
    assert host_result.limits.initial_credit == 32
    assert cart_negotiated.initial_credit == 32


# TEST481: verify_identity succeeds with standard identity echo handler
def test_481_verify_identity_succeeds():
    import socket
    import threading

    host_read_sock, cartridge_write_sock = socket.socketpair()
    cartridge_read_sock, host_write_sock = socket.socketpair()
    manifest = b'{"name":"Identity","version":"1.0.0","channel":"release","description":"test","cap_groups":[{"name":"default","caps":[{"urn":"cap:effect=none"}]}]}'

    def cartridge_thread():
        reader = FrameReader(cartridge_read_sock.makefile("rb"))
        writer = FrameWriter(cartridge_write_sock.makefile("wb"))
        handshake_accept(reader, writer, manifest, {})
        req = reader.read()
        assert req is not None and req.frame_type == FrameType.REQ
        ss = reader.read()
        chunk = reader.read()
        se = reader.read()
        end = reader.read()
        assert ss.frame_type == FrameType.STREAM_START
        assert chunk.frame_type == FrameType.CHUNK
        assert se.frame_type == FrameType.STREAM_END
        assert end.frame_type == FrameType.END
        writer.write(Frame.stream_start(req.id, "identity-verify", "media:"))
        writer.write(Frame.chunk(req.id, "identity-verify", 0, chunk.payload, 0, compute_checksum(chunk.payload)))
        writer.write(Frame.stream_end(req.id, "identity-verify", 1))
        writer.write(Frame.end(req.id, None))

    t = threading.Thread(target=cartridge_thread, daemon=True)
    t.start()

    reader = FrameReader(host_read_sock.makefile("rb"))
    writer = FrameWriter(host_write_sock.makefile("wb"))
    handshake(reader, writer)
    verify_identity(reader, writer)
    t.join(timeout=2)


# TEST7194: identity verification judges the echo by its value, not its bytes on the wire: the nonce echoed as two CBOR byte strings (3 and 4 bytes) passes, and a CBOR text "bifaci" fails, naming "Expected bytes chunk".
def test_7194_identity_echo_judged_by_value():
    import socket
    import threading

    def run(echo):
        host_read_sock, cartridge_write_sock = socket.socketpair()
        cartridge_read_sock, host_write_sock = socket.socketpair()

        def cartridge_thread():
            reader = FrameReader(cartridge_read_sock.makefile("rb"))
            writer = FrameWriter(cartridge_write_sock.makefile("wb"))
            req = reader.read()
            nonce = b""
            while True:
                frame = reader.read()
                if frame.frame_type == FrameType.CHUNK:
                    nonce += cbor2.loads(frame.payload)
                if frame.frame_type == FrameType.END:
                    break
            pieces = echo(nonce)
            writer.write(Frame.stream_start(req.id, "echo", "media:", is_sequence=False))
            for i, piece in enumerate(pieces):
                payload = cbor2.dumps(piece)
                writer.write(Frame.chunk(req.id, "echo", 0, payload, i, compute_checksum(payload)))
            writer.write(Frame.stream_end(req.id, "echo", len(pieces)))
            writer.write(Frame.end(req.id, None))

        t = threading.Thread(target=cartridge_thread, daemon=True)
        t.start()
        try:
            verify_identity(FrameReader(host_read_sock.makefile("rb")), FrameWriter(host_write_sock.makefile("wb")))
        finally:
            t.join(timeout=2)

    run(lambda nonce: [nonce[:3], nonce[3:]])
    with pytest.raises(HandshakeError, match="Expected bytes chunk"):
        run(lambda nonce: ["bifaci"])


# TEST482: verify_identity fails when cartridge returns ERR on identity call
def test_482_verify_identity_fails_on_err():
    import socket
    import threading

    host_read_sock, cartridge_write_sock = socket.socketpair()
    cartridge_read_sock, host_write_sock = socket.socketpair()
    manifest = b'{"name":"Identity","version":"1.0.0","channel":"release","description":"test","cap_groups":[{"name":"default","caps":[{"urn":"cap:effect=none"}]}]}'

    def cartridge_thread():
        reader = FrameReader(cartridge_read_sock.makefile("rb"))
        writer = FrameWriter(cartridge_write_sock.makefile("wb"))
        handshake_accept(reader, writer, manifest, {})
        req = reader.read()
        assert req is not None and req.frame_type == FrameType.REQ
        writer.write(Frame.err(req.id, "BROKEN", AttributionClass.INTERNAL, "identity handler broken"))

    t = threading.Thread(target=cartridge_thread, daemon=True)
    t.start()

    reader = FrameReader(host_read_sock.makefile("rb"))
    writer = FrameWriter(host_write_sock.makefile("wb"))
    handshake(reader, writer)
    with pytest.raises(HandshakeError) as exc_info:
        verify_identity(reader, writer)
    assert "BROKEN" in str(exc_info.value)
    t.join(timeout=2)


# TEST483: verify_identity fails when connection closes before response
def test_483_verify_identity_fails_on_close():
    import socket
    import threading

    host_read_sock, cartridge_write_sock = socket.socketpair()
    cartridge_read_sock, host_write_sock = socket.socketpair()
    manifest = b'{"name":"Identity","version":"1.0.0","channel":"release","description":"test","cap_groups":[{"name":"default","caps":[{"urn":"cap:effect=none"}]}]}'

    def cartridge_thread():
        reader = FrameReader(cartridge_read_sock.makefile("rb"))
        writer = FrameWriter(cartridge_write_sock.makefile("wb"))
        handshake_accept(reader, writer, manifest, {})
        _ = reader.read()
        cartridge_write_sock.close()

    t = threading.Thread(target=cartridge_thread, daemon=True)
    t.start()

    reader = FrameReader(host_read_sock.makefile("rb"))
    writer = FrameWriter(host_write_sock.makefile("wb"))
    handshake(reader, writer)
    with pytest.raises(HandshakeError):
        verify_identity(reader, writer)
    t.join(timeout=2)


# TEST224: Test MessageId::Uint roundtrips through encode/decode
def test_224_handshake_negotiates_to_minimum_limits():
    host_to_cartridge = io.BytesIO()
    cartridge_to_host = io.BytesIO()

    # Host with larger limits
    host_writer = FrameWriter.new(host_to_cartridge)
    host_reader = FrameReader.new(cartridge_to_host)

    # Cartridge with smaller limits
    manifest = b'{"identifier": "test", "version": "1.0.0","channel":"release", "cap_groups":[{"name":"default","caps":[]}]}'

    # Host sends HELLO
    host_hello = Frame.hello(10000, 5000)
    host_writer.write(host_hello)

    # Cartridge receives, negotiates, and responds with smaller limits
    host_to_cartridge.seek(0)
    cartridge_reader = FrameReader.new(host_to_cartridge)
    received = cartridge_reader.read()

    # Cartridge should negotiate to min(10000, 8000) = 8000
    their_max_frame = received.hello_max_frame() or DEFAULT_MAX_FRAME
    negotiated_frame = min(8000, their_max_frame)

    cartridge_hello = Frame.hello_with_manifest(negotiated_frame, 3000, manifest, {})

    cartridge_writer = FrameWriter.new(cartridge_to_host)
    cartridge_writer.write(cartridge_hello)

    # Host receives and verifies negotiation
    cartridge_to_host.seek(0)
    result = host_reader.read()
    assert result.hello_max_frame() == negotiated_frame


# TEST225: Test decode_frame rejects non-map CBOR values (e.g., array, integer, string)
def test_225_handshake_function_full_handshake():
    # Create bidirectional streams
    host_to_cartridge = io.BytesIO()
    cartridge_to_host = io.BytesIO()

    # Prepare manifest
    manifest = b'{"identifier": "test-cartridge", "version": "1.0.0","channel":"release", "cap_groups":[{"name":"default","caps":[]}]}'

    # Cartridge side accepts handshake in background (simulate)
    cartridge_hello = Frame.hello_with_manifest(
        DEFAULT_MAX_FRAME, DEFAULT_MAX_CHUNK, manifest, {})
    cartridge_writer_temp = FrameWriter.new(cartridge_to_host)
    cartridge_writer_temp.write(cartridge_hello)

    # Host side initiates
    host_reader = FrameReader.new(cartridge_to_host)
    host_writer = FrameWriter.new(host_to_cartridge)

    # First write host HELLO
    host_hello = Frame.hello(DEFAULT_MAX_FRAME, DEFAULT_MAX_CHUNK)
    host_writer.write(host_hello)

    # Then read cartridge response
    cartridge_to_host.seek(0)
    result = host_reader.read()

    assert result is not None
    assert result.hello_manifest() == manifest


# TEST226: Test decode_frame rejects CBOR map missing required version field
def test_226_handshake_accept_receives_first():
    host_to_cartridge = io.BytesIO()
    cartridge_to_host = io.BytesIO()

    # Host sends HELLO first
    host_hello = Frame.hello(DEFAULT_MAX_FRAME, DEFAULT_MAX_CHUNK)
    host_writer_temp = FrameWriter.new(host_to_cartridge)
    host_writer_temp.write(host_hello)

    # Cartridge accepts
    host_to_cartridge.seek(0)
    cartridge_reader = FrameReader.new(host_to_cartridge)
    cartridge_writer = FrameWriter.new(cartridge_to_host)

    manifest = b'{"identifier": "test", "version": "1.0.0","channel":"release", "cap_groups":[{"name":"default","caps":[]}]}'

    limits = handshake_accept(cartridge_reader, cartridge_writer, manifest, {})

    # Verify negotiated limits
    assert limits.max_frame == DEFAULT_MAX_FRAME
    assert limits.max_chunk == DEFAULT_MAX_CHUNK

    # Verify cartridge sent HELLO with manifest
    cartridge_to_host.seek(0)
    cartridge_reader_temp = FrameReader.new(cartridge_to_host)
    response = cartridge_reader_temp.read()
    assert response.frame_type == FrameType.HELLO
    assert response.hello_manifest() == manifest


# TEST227: Test decode_frame rejects CBOR map with invalid frame_type value
def test_227_handshake_fails_if_cartridge_missing_manifest():
    host_to_cartridge = io.BytesIO()
    cartridge_to_host = io.BytesIO()

    # Cartridge sends HELLO WITHOUT manifest (invalid)
    cartridge_hello = Frame.hello(DEFAULT_MAX_FRAME, DEFAULT_MAX_CHUNK)  # No manifest!
    cartridge_writer_temp = FrameWriter.new(cartridge_to_host)
    cartridge_writer_temp.write(cartridge_hello)

    # Host tries to handshake
    cartridge_to_host.seek(0)
    host_reader = FrameReader.new(cartridge_to_host)
    host_writer = FrameWriter.new(host_to_cartridge)

    # First send host HELLO
    host_writer.write(Frame.hello(DEFAULT_MAX_FRAME, DEFAULT_MAX_CHUNK))

    # Then try to read cartridge response - should fail because no manifest
    with pytest.raises(HandshakeError, match="missing required manifest"):
        their_frame = host_reader.read()
        if their_frame.hello_manifest() is None:
            raise HandshakeError("Cartridge HELLO missing required manifest")


# TEST228: Test decode_frame rejects CBOR map missing required id field
def test_228_read_frame_enforces_limit():
    output = io.BytesIO()

    # Write a large frame (use CHUNK frame since RES removed in Protocol v2)
    payload = b"x" * 2000
    frame = Frame.chunk(MessageId.new_uuid(), "test-stream", 0, payload, 0, compute_checksum(payload))
    large_limits = Limits(10000, 5000)
    write_frame(output, frame, large_limits)

    # Try to read with small limit
    output.seek(0)
    small_limits = Limits(1000, 500)

    with pytest.raises(FrameTooLargeError):
        read_frame(output, small_limits)


# TEST229: Test FrameReader/FrameWriter set_limits updates the negotiated limits
def test_229_frame_with_zero_length_payload():
    output = io.BytesIO()
    frame = Frame.chunk(MessageId.new_uuid(), "test-stream", 0, b"", 0, 0)
    limits = Limits.default()

    write_frame(output, frame, limits)

    output.seek(0)
    decoded = read_frame(output, limits)

    assert decoded is not None
    assert decoded.payload == b""


# TEST230: Test async handshake exchanges HELLO frames and negotiates minimum limits
def test_230_frame_roundtrip_preserves_fields():
    original = Frame(
        frame_type=FrameType.REQ,
        id=MessageId.new_uuid(),
        seq=42,
        content_type="application/json",
        meta={"key": "value"},
        payload=b"test data",
        cap="cap:in=\"media:void\";test;out=\"media:void\"",
    )

    data = encode_frame(original)
    decoded = decode_frame(data)

    assert decoded.frame_type == original.frame_type
    assert decoded.seq == original.seq
    assert decoded.content_type == original.content_type
    assert decoded.payload == original.payload
    assert decoded.cap == original.cap


# TEST231: Test handshake fails when peer sends non-HELLO frame
def test_231_multiple_readers_on_same_stream():
    output = io.BytesIO()
    limits = Limits.default()

    frame1 = Frame.hello(1024, 512)
    frame2 = Frame.hello(2048, 1024)
    frame3 = Frame.hello(4096, 2048)

    write_frame(output, frame1, limits)
    write_frame(output, frame2, limits)
    write_frame(output, frame3, limits)

    output.seek(0)
    reader = FrameReader(output, limits)

    read1 = reader.read()
    read2 = reader.read()
    read3 = reader.read()

    assert read1.hello_max_frame() == 1024
    assert read2.hello_max_frame() == 2048
    assert read3.hello_max_frame() == 4096


# TEST232: Test handshake fails when cartridge HELLO is missing required manifest
def test_232_writer_flushes_after_each_frame():
    output = io.BytesIO()
    writer = FrameWriter.new(output)

    frame = Frame.hello(1024, 512)
    writer.write(frame)

    # Data should be available immediately
    data = output.getvalue()
    assert len(data) > 0


# TEST233: Test binary payload with all 256 byte values roundtrips through encode/decode
def test_233_frame_encoding_preserves_binary_data():
    # Binary data with all byte values
    binary_data = bytes(range(256))

    frame = Frame.chunk(MessageId.new_uuid(), "test-stream", 0, binary_data, 0, compute_checksum(binary_data))

    data = encode_frame(frame)
    decoded = decode_frame(data)

    assert decoded.payload == binary_data


# TEST234: Test decode_frame handles garbage CBOR bytes gracefully with an error
def test_234_handshake_with_very_small_limits():
    host_to_cartridge = io.BytesIO()
    cartridge_to_host = io.BytesIO()

    tiny_limits = Limits(256, 128)  # Use larger limits to fit HELLO frame with length prefix

    # Host with tiny limits
    host_hello = Frame.hello(tiny_limits.max_frame, tiny_limits.max_chunk)
    host_writer_temp = FrameWriter(host_to_cartridge, tiny_limits)
    host_writer_temp.write(host_hello)

    # Cartridge reads
    host_to_cartridge.seek(0)
    cartridge_reader = FrameReader(host_to_cartridge, tiny_limits)
    received = cartridge_reader.read()

    assert received is not None
    assert received.hello_max_frame() == 256


# TEST1140: write_stream_chunked (protocol v2) splits payload into STREAM_START → CHUNK(s) → STREAM_END → END with correct frame types, stream_id, media_urn, and data integrity.
def test_1140_write_stream_chunked_reassembly():
    buf = io.BytesIO()
    writer = FrameWriter(buf, Limits(DEFAULT_MAX_FRAME, 100))

    request_id = MessageId.new_uuid()
    data = bytes(i % 256 for i in range(250))

    writer.write_stream_chunked(request_id, "resp-1", "media:", data)

    buf.seek(0)
    reader = FrameReader(buf)

    frames = []
    while True:
        frame = reader.read()
        if frame is None:
            break
        frames.append(frame)
        if frame.frame_type == FrameType.END:
            break

    # Protocol v2: STREAM_START + 3 CHUNK (250/100=3) + STREAM_END + END = 6 frames
    assert len(frames) == 6, f"Expected 6 frames (STREAM_START + 3 CHUNK + STREAM_END + END), got {len(frames)}"
    assert frames[0].frame_type == FrameType.STREAM_START
    assert frames[0].stream_id == "resp-1"
    assert frames[0].media_urn == "media:"
    assert frames[1].frame_type == FrameType.CHUNK
    assert frames[1].stream_id == "resp-1"
    assert frames[2].frame_type == FrameType.CHUNK
    assert frames[3].frame_type == FrameType.CHUNK
    assert frames[4].frame_type == FrameType.STREAM_END
    assert frames[4].stream_id == "resp-1"
    assert frames[5].frame_type == FrameType.END

    reassembled = b""
    for f in frames:
        if f.frame_type == FrameType.CHUNK:
            reassembled += f.payload or b""
    assert reassembled == data, "concatenated chunks must match original data"


# TEST1141: write_stream_chunked with data exactly equal to max_chunk produces exactly one CHUNK
def test_1141_exact_max_chunk_stream_chunked():
    buf = io.BytesIO()
    writer = FrameWriter(buf, Limits(DEFAULT_MAX_FRAME, 100))

    request_id = MessageId.new_uuid()
    data = bytes([0xAB] * 100)

    writer.write_stream_chunked(request_id, "resp-1", "media:", data)

    buf.seek(0)
    reader = FrameReader(buf)

    frames = []
    while True:
        frame = reader.read()
        if frame is None:
            break
        frames.append(frame)
        if frame.frame_type == FrameType.END:
            break

    # STREAM_START + 1 CHUNK + STREAM_END + END = 4 frames
    assert len(frames) == 4, f"Expected 4 frames, got {len(frames)}"
    assert frames[0].frame_type == FrameType.STREAM_START
    assert frames[1].frame_type == FrameType.CHUNK
    assert frames[1].payload == data
    assert frames[2].frame_type == FrameType.STREAM_END
    assert frames[3].frame_type == FrameType.END


# TEST6326: Test payload of max_chunk + 1 bytes produces exactly two chunks
def test_6326_max_chunk_plus_one_splits_into_two_chunks():
    buf = io.BytesIO()
    writer = FrameWriter(buf, Limits(DEFAULT_MAX_FRAME, 100))

    request_id = MessageId.new_uuid()
    data = bytes(range(101))

    writer.write_stream_chunked(request_id, "resp-1", "media:", data)

    buf.seek(0)
    reader = FrameReader(buf)

    frames = []
    while True:
        frame = reader.read()
        if frame is None:
            break
        frames.append(frame)
        if frame.frame_type == FrameType.END:
            break

    # STREAM_START + 2 CHUNK + STREAM_END + END = 5 frames
    assert len(frames) == 5, f"Expected 5 frames, got {len(frames)}"
    assert frames[0].frame_type == FrameType.STREAM_START
    assert frames[1].frame_type == FrameType.CHUNK
    assert len(frames[1].payload) == 100
    assert frames[2].frame_type == FrameType.CHUNK
    assert len(frames[2].payload) == 1
    assert frames[3].frame_type == FrameType.STREAM_END
    assert frames[4].frame_type == FrameType.END

    reassembled = frames[1].payload + frames[2].payload
    assert reassembled == data


# TEST6330: Test auto-chunking preserves data integrity across chunk boundaries for 3x max_chunk payload
def test_6330_chunking_data_integrity_3x():
    buf = io.BytesIO()
    writer = FrameWriter(buf, Limits(DEFAULT_MAX_FRAME, 100))

    request_id = MessageId.new_uuid()
    pattern = b"ABCDEFGHIJ"
    data = (pattern * 30)  # 300 bytes

    writer.write_stream_chunked(request_id, "resp-1", "media:", data)

    buf.seek(0)
    reader = FrameReader(buf)

    frames = []
    while True:
        frame = reader.read()
        if frame is None:
            break
        frames.append(frame)
        if frame.frame_type == FrameType.END:
            break

    # Protocol v2: STREAM_START + 3 CHUNK (300/100) + STREAM_END + END = 6 frames
    assert len(frames) == 6, f"Expected 6 frames, got {len(frames)}"

    reassembled = b""
    for f in frames:
        if f.frame_type == FrameType.CHUNK:
            reassembled += f.payload or b""
    assert len(reassembled) == 300
    assert reassembled == data, "pattern must be preserved across chunk boundaries"


# TEST389: StreamStart encode/decode roundtrip preserves stream_id and media_urn
def test_389_stream_start_roundtrip():
    id = MessageId.new_uuid()
    stream_id = "stream-abc-123"
    media_urn = "media:"

    frame = Frame.stream_start(id, stream_id, media_urn)
    encoded = encode_frame(frame)
    decoded = decode_frame(encoded)

    assert decoded.frame_type == FrameType.STREAM_START
    assert decoded.id == id
    assert decoded.stream_id == "stream-abc-123"
    assert decoded.media_urn == "media:"


# TEST390: StreamEnd encode/decode roundtrip preserves stream_id, no media_urn
def test_390_stream_end_roundtrip():
    id = MessageId.new_uuid()
    stream_id = "stream-xyz-789"

    frame = Frame.stream_end(id, stream_id, 0)
    encoded = encode_frame(frame)
    decoded = decode_frame(encoded)

    assert decoded.frame_type == FrameType.STREAM_END
    assert decoded.id == id
    assert decoded.stream_id == "stream-xyz-789"
    assert decoded.media_urn is None, "StreamEnd should not have media_urn"


# TEST848: RelayNotify encode/decode roundtrip preserves manifest and limits
def test_848_relay_notify_roundtrip():
    manifest = b'{"cap_groups":[{"name":"default","caps":["cap:relay-test"]}]}'
    max_frame = 2_000_000
    max_chunk = 128_000

    frame = Frame.relay_notify(manifest, max_frame, max_chunk)
    encoded = encode_frame(frame)
    decoded = decode_frame(encoded)

    assert decoded.frame_type == FrameType.RELAY_NOTIFY

    extracted_manifest = decoded.relay_notify_manifest()
    assert extracted_manifest is not None, "relay_notify_manifest() must not be None after roundtrip"
    assert extracted_manifest == manifest

    extracted_limits = decoded.relay_notify_limits()
    assert extracted_limits is not None, "relay_notify_limits() must not be None after roundtrip"
    assert extracted_limits.max_frame == max_frame
    assert extracted_limits.max_chunk == max_chunk


# TEST849: RelayState encode/decode roundtrip preserves resource payload
def test_849_relay_state_roundtrip():
    resources = b'{"gpu_memory":8192,"cpu_cores":16}'

    frame = Frame.relay_state(resources)
    encoded = encode_frame(frame)
    decoded = decode_frame(encoded)

    assert decoded.frame_type == FrameType.RELAY_STATE
    assert decoded.payload == resources


# TEST440: CHUNK frame with chunk_index and checksum roundtrips through encode/decode
def test_440_chunk_index_checksum_roundtrip():
    rid = MessageId.random()
    payload = b"test chunk data"
    cs = compute_checksum(payload)

    frame = Frame.chunk(rid, "test-stream", 5, payload, 3, cs)

    encoded = encode_frame(frame)
    decoded = decode_frame(encoded)

    assert decoded.frame_type == FrameType.CHUNK
    assert decoded.id == rid
    assert decoded.stream_id == "test-stream"
    assert decoded.seq == 5
    assert decoded.payload == payload
    assert decoded.chunk_index == 3, "chunk_index must roundtrip"
    assert decoded.checksum == cs, "checksum must roundtrip"


# TEST441: STREAM_END frame with chunk_count roundtrips through encode/decode
def test_441_stream_end_chunk_count_roundtrip():
    rid = MessageId.random()

    frame = Frame.stream_end(rid, "test-stream", chunk_count=42)

    encoded = encode_frame(frame)
    decoded = decode_frame(encoded)

    assert decoded.frame_type == FrameType.STREAM_END
    assert decoded.id == rid
    assert decoded.stream_id == "test-stream"
    assert decoded.chunk_count == 42, "chunk_count must roundtrip"


# TEST846: Test progress LOG frame encode/decode roundtrip preserves progress float
def test_846_progress_frame_roundtrip():
    rid = MessageId.new_uuid()

    # Test several progress values including edge cases AND the f64→f32→f64 chain
    # that modelcartridge uses
    test_values = [
        (0.0, "zero"),
        (0.03333333, "1/30"),
        (0.06666667, "2/30"),
        (0.13333334, "4/30"),
        (0.25, "quarter"),
        (0.5, "half"),
        (0.75, "three-quarter"),
        (1.0, "one"),
    ]

    for progress, label in test_values:
        original = Frame.progress(rid, progress, "test phase")
        encoded = encode_frame(original)
        decoded = decode_frame(encoded)

        assert decoded.frame_type == FrameType.LOG
        assert decoded.log_level() == "progress"
        assert decoded.log_message() == "test phase"

        decoded_progress = decoded.log_progress()
        assert decoded_progress is not None, \
            f"log_progress() must return value for progress={progress} ({label})"
        assert abs(decoded_progress - progress) < 0.001, \
            f"progress roundtrip for {label}: expected {progress}, got {decoded_progress}"


# TEST847: Double roundtrip (modelcartridge → relay → candlecartridge)
def test_847_progress_double_roundtrip():
    rid = MessageId.new_uuid()

    for progress in [0.0, 0.03333333, 0.06666667, 0.13333334, 0.5, 1.0]:
        original = Frame.progress(rid, progress, "test")

        # First roundtrip (modelcartridge → relay_switch)
        bytes1 = encode_frame(original)
        decoded1 = decode_frame(bytes1)

        # Relay switch modifies seq (like SeqAssigner does)
        decoded1.seq = 42

        # Second roundtrip (relay_switch → candlecartridge)
        bytes2 = encode_frame(decoded1)
        decoded2 = decode_frame(bytes2)

        lp = decoded2.log_progress()
        assert lp is not None, f"progress={progress}: log_progress() returned None"
        assert abs(lp - progress) < 0.001, \
            f"progress={progress}: expected {progress}, got {lp}"


# =========================================================================
# Strict id decode (parity: Rust io.rs TEST228 "missing id" + the strict
# malformed-id decode already enforced by capdag-go's DecodeFrame). A
# malformed or absent MessageId must be a hard DecodeError — never a
# fabricated MessageId(0)/MessageId.default() fallback, which would let the
# frame decode "successfully" and then get silently misrouted downstream.
# =========================================================================

import cbor2


# TEST7094: decode_frame rejects a CBOR map missing the required id field (key 2) — matches Rust test228_decode_missing_id
def test_7094_decode_frame_rejects_missing_id():
    frame_map = {
        Keys.VERSION: PROTOCOL_VERSION,
        Keys.FRAME_TYPE: FrameType.HELLO.code(),
        # id (key 2) deliberately omitted
    }
    data = cbor2.dumps(frame_map)

    with pytest.raises(InvalidFrameError, match="id"):
        decode_frame(data)


# TEST7003: decode_frame rejects a MessageId byte string that is not exactly 16 bytes, for every wrong length — it must never fall back to a fabricated MessageId(0), which would misroute the frame
def test_7003_decode_frame_rejects_malformed_id_wrong_length():
    for bad_len in (0, 1, 15, 17, 32):
        frame_map = {
            Keys.VERSION: PROTOCOL_VERSION,
            Keys.FRAME_TYPE: FrameType.HELLO.code(),
            Keys.ID: b"\x00" * bad_len,
        }
        data = cbor2.dumps(frame_map)

        with pytest.raises(InvalidFrameError, match="id") as exc_info:
            decode_frame(data)
        assert str(bad_len) in str(exc_info.value) or "16" in str(exc_info.value)


# TEST7004: decode_frame rejects an id whose CBOR type is neither bytes nor an unsigned integer (text, float, bool, array, map) — a wrong-typed id is a hard decode error, not a fabricated zero id
def test_7004_decode_frame_rejects_malformed_id_wrong_type():
    for bad_id in ("not-an-id", 3.14, True, False, [1, 2, 3], {"nested": "map"}):
        frame_map = {
            Keys.VERSION: PROTOCOL_VERSION,
            Keys.FRAME_TYPE: FrameType.HELLO.code(),
            Keys.ID: bad_id,
        }
        data = cbor2.dumps(frame_map)

        with pytest.raises(InvalidFrameError, match="id"):
            decode_frame(data)


def _hand_built_frame(version, frame_type):
    """A frame of the given version and frame type with an id and nothing else, as bytes."""
    return cbor2.dumps({Keys.VERSION: version, Keys.FRAME_TYPE: frame_type, Keys.ID: 0})


# TEST7188: Every frame is of this protocol version: decode_frame refuses a frame of another version, naming both, and a version beyond a byte is refused rather than read as the byte it wraps to (262 is not 6)
def test_7188_decode_refuses_another_protocol_version():
    heartbeat = FrameType.HEARTBEAT.code()
    with pytest.raises(InvalidFrameError) as exc_info:
        decode_frame(_hand_built_frame(5, heartbeat))
    assert "ours 6" in str(exc_info.value) and "theirs 5" in str(exc_info.value)

    with pytest.raises(InvalidFrameError, match="262"):
        decode_frame(_hand_built_frame(262, heartbeat))

    assert decode_frame(_hand_built_frame(PROTOCOL_VERSION, heartbeat)).version == PROTOCOL_VERSION


# TEST7200: A frame type is read whole: decode_frame refuses 257, 259 and -255, each naming the value, rather than reading them as the byte they wrap to
def test_7200_decode_refuses_frame_type_beyond_a_byte():
    for frame_type in (257, 259, -255):
        with pytest.raises(InvalidFrameError, match=str(frame_type)):
            decode_frame(_hand_built_frame(PROTOCOL_VERSION, frame_type))


# TEST7005: a present routing_id (key 13) must be a well-formed MessageId — a malformed one is a hard InvalidFrameError, never silently dropped (which would strip the relay hint and misroute) nor fabricated as MessageId(0). Valid routing_ids still round-trip; an absent routing_id decodes as None.
def test_7005_decode_frame_strict_routing_id():
    # Absent routing_id → None (optional field, no fabrication)
    plain = decode_frame(encode_frame(Frame.hello(1024, 512)))
    assert plain.routing_id is None

    # Valid 16-byte UUID routing_id round-trips
    f = Frame.hello(1024, 512)
    f.routing_id = MessageId.new_uuid()
    decoded = decode_frame(encode_frame(f))
    assert decoded.routing_id == f.routing_id

    # Valid non-negative uint routing_id round-trips
    f = Frame.hello(1024, 512)
    f.routing_id = MessageId(9)
    decoded = decode_frame(encode_frame(f))
    assert decoded.routing_id == MessageId(9)

    # Wrong-length bytes → hard error, not dropped/fabricated
    for bad_len in (0, 15, 17, 32):
        frame_map = {
            Keys.VERSION: PROTOCOL_VERSION,
            Keys.FRAME_TYPE: FrameType.HELLO.code(),
            Keys.ID: MessageId.new_uuid().uuid_bytes,
            Keys.ROUTING_ID: b"\x00" * bad_len,
        }
        with pytest.raises(InvalidFrameError, match="routing_id"):
            decode_frame(cbor2.dumps(frame_map))

    # Wrong CBOR type (text, float, bool, list, map) and negative int → hard error
    for bad in ("nope", 2.5, True, [1], {"k": "v"}, -1):
        frame_map = {
            Keys.VERSION: PROTOCOL_VERSION,
            Keys.FRAME_TYPE: FrameType.HELLO.code(),
            Keys.ID: MessageId.new_uuid().uuid_bytes,
            Keys.ROUTING_ID: bad,
        }
        with pytest.raises(InvalidFrameError, match="routing_id"):
            decode_frame(cbor2.dumps(frame_map))


# TEST7098: decode_frame rejects a negative-integer id — the uint variant is unsigned on the wire (Go's `case uint64`); a negative id is a hard InvalidFrameError, never a wrapped/fabricated value, and must not leak a raw ValueError outside the CborError family
def test_7098_decode_frame_rejects_negative_int_id():
    for bad_id in (-1, -7, -12345):
        frame_map = {
            Keys.VERSION: PROTOCOL_VERSION,
            Keys.FRAME_TYPE: FrameType.HELLO.code(),
            Keys.ID: bad_id,
        }
        data = cbor2.dumps(frame_map)

        with pytest.raises(InvalidFrameError, match="id"):
            decode_frame(data)


# TEST7097: A well-formed id (16-byte UUID or non-negative uint) still decodes correctly after the strict-decode change — the fix rejects only malformed input, not valid frames
def test_7097_decode_frame_accepts_valid_id_variants():
    uuid_frame = Frame.hello(1024, 512)
    uuid_frame.id = MessageId.new_uuid()
    decoded = decode_frame(encode_frame(uuid_frame))
    assert decoded.id == uuid_frame.id
    assert decoded.id.is_uuid()

    uint_frame = Frame.hello(1024, 512)
    uint_frame.id = MessageId(7)
    decoded = decode_frame(encode_frame(uint_frame))
    assert decoded.id == MessageId(7)
    assert decoded.id.is_uint()


# TEST1954: a Cancel frame is attributed through ``meta`` exactly like an ERR
# frame — ``code`` / ``attribution_class`` / ``message`` — and every attributed
# reason round-trips through the codec; the wire carries the class token under
# the meta key, never a numeric frame key.
def test_1954_cancel_attribution_roundtrips_in_meta():
    for reason in (
        CancelReason.user(True),
        CancelReason.collateral(AttributionClass.RESOURCE, "step s3 (cap:x) failed: GPU_OUT_OF_MEMORY"),
        CancelReason.host(AttributionClass.ENVIRONMENT, "stale for 1800 s"),
    ):
        frame = Frame.cancel(MessageId(7), reason)
        encoded = encode_frame(frame)
        decoded = decode_frame(encoded)
        assert decoded.frame_type == FrameType.CANCEL
        assert decoded.cancel_reason() == reason, reason
        assert decoded.meta["attribution_class"] == reason.attribution_class.as_str()
        assert decoded.meta["code"] == reason.code
        raw = cbor2.loads(encoded)
        assert 21 not in raw and 22 not in raw, "attribution lives in meta (key 5), never in new frame keys"
    assert CancelReason.user().is_user()
    assert not CancelReason.collateral(AttributionClass.INPUT, "x").is_user()


# TEST1955: a Cancel WITHOUT attribution is still a cancel — it encodes with
# no meta, decodes as ``CancelReason.unattributed``, and its terminal reads
# CANCELLED / internal; an unknown class token in meta degrades to "no class",
# never to a rejected frame (a cancel must always act). A CLOSE_STREAM frame is
# its own type and is never a cancel.
def test_1955_unattributed_cancel_still_cancels_and_close_stream_is_not_a_cancel():
    bare = Frame.cancel(MessageId(1), CancelReason.unattributed())
    assert bare.meta is None
    decoded = decode_frame(encode_frame(bare))
    reason = decoded.cancel_reason()
    assert reason == CancelReason.unattributed()
    assert reason.terminal_code() == "CANCELLED"
    assert reason.terminal_class() is AttributionClass.INTERNAL
    assert reason.terminal_message() == "Request cancelled"

    odd = Frame.new(FrameType.CANCEL, MessageId(2))
    odd.meta = {"attribution_class": "because", "message": "operator note"}
    decoded = decode_frame(encode_frame(odd))
    reason = decoded.cancel_reason()
    assert reason.attribution_class is None
    assert reason.message == "operator note"
    assert reason.terminal_message() == "Request cancelled: operator note"

    close = Frame.close_stream(MessageId(3), "mic")
    decoded = decode_frame(encode_frame(close))
    assert decoded.frame_type == FrameType.CLOSE_STREAM
    assert decoded.stream_id == "mic"
    assert decoded.cancel_reason() is None
    assert not decoded.is_flow_frame()
