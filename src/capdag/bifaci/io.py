"""CBOR I/O - Reading and Writing CBOR Frames

This module provides streaming CBOR frame encoding/decoding over stdio pipes.
Frames are written as length-prefixed CBOR (same framing as before, but CBOR payload).

## Wire Format

```
┌─────────────────────────────────────────────────────────┐
│  4 bytes: u32 big-endian length                         │
├─────────────────────────────────────────────────────────┤
│  N bytes: CBOR-encoded Frame                            │
└─────────────────────────────────────────────────────────┘
```

The CBOR payload is a map with integer keys (see cbor_frame.py).
"""

import asyncio
import io
from typing import BinaryIO, Optional
from dataclasses import dataclass

try:
    import cbor2
    CBOR2_AVAILABLE = True
except ImportError:
    CBOR2_AVAILABLE = False

from capdag.bifaci.frame import (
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
    compute_checksum,
)
from capdag.standard.caps import CAP_IDENTITY
from capdag.bifaci.pools import PoolStates, decode_pool_states


# Maximum frame size (16 MB) - hard limit to prevent memory exhaustion
MAX_FRAME_HARD_LIMIT = 16 * 1024 * 1024


class CborError(Exception):
    """Base CBOR I/O error"""
    pass


class EncodeError(CborError):
    """CBOR encoding error"""
    pass


class DecodeError(CborError):
    """CBOR decoding error"""
    pass


class FrameTooLargeError(CborError):
    """Frame exceeds size limits"""
    def __init__(self, size: int, max_size: int):
        super().__init__(f"Frame too large: {size} bytes (max {max_size})")
        self.size = size
        self.max = max_size


class InvalidFrameError(CborError):
    """Invalid frame structure"""
    pass


class UnexpectedEofError(CborError):
    """Unexpected end of stream: it ended part way through a frame."""
    def __init__(self, message: str = "Unexpected end of stream"):
        super().__init__(message)


class ProtocolError(CborError):
    """Protocol error"""
    pass


class HandshakeError(CborError):
    """Handshake failed"""
    pass


def encode_frame(frame: Frame) -> bytes:
    """Encode a frame to CBOR bytes

    Args:
        frame: Frame to encode

    Returns:
        CBOR-encoded bytes

    Raises:
        EncodeError: If encoding fails
    """
    if not CBOR2_AVAILABLE:
        raise EncodeError("cbor2 not available")

    frame_map = {}

    # Required fields
    frame_map[Keys.VERSION] = frame.version
    frame_map[Keys.FRAME_TYPE] = frame.frame_type.code()

    # Message ID
    if frame.id.is_uuid():
        frame_map[Keys.ID] = frame.id.uuid_bytes  # CBOR bytes
    else:
        frame_map[Keys.ID] = frame.id.uint_value  # CBOR integer

    # Sequence number
    frame_map[Keys.SEQ] = frame.seq

    # Optional fields
    if frame.content_type is not None:
        frame_map[Keys.CONTENT_TYPE] = frame.content_type

    if frame.meta is not None:
        frame_map[Keys.META] = frame.meta

    if frame.payload is not None:
        frame_map[Keys.PAYLOAD] = frame.payload

    if frame.len is not None:
        frame_map[Keys.LEN] = frame.len

    if frame.offset is not None:
        frame_map[Keys.OFFSET] = frame.offset

    if frame.eof is not None:
        frame_map[Keys.EOF] = frame.eof

    if frame.cap is not None:
        frame_map[Keys.CAP] = frame.cap

    if frame.stream_id is not None:
        frame_map[Keys.STREAM_ID] = frame.stream_id

    if frame.media_urn is not None:
        frame_map[Keys.MEDIA_URN] = frame.media_urn

    if frame.routing_id is not None:
        frame_map[Keys.ROUTING_ID] = frame.routing_id.to_cbor()

    if frame.chunk_index is not None:
        frame_map[Keys.INDEX] = frame.chunk_index

    if frame.chunk_count is not None:
        frame_map[Keys.CHUNK_COUNT] = frame.chunk_count

    if frame.checksum is not None:
        frame_map[Keys.CHECKSUM] = frame.checksum

    if frame.is_sequence is not None:
        frame_map[Keys.IS_SEQUENCE] = frame.is_sequence

    if frame.force_kill is not None:
        frame_map[Keys.FORCE_KILL] = frame.force_kill

    if frame.credit is not None:
        frame_map[Keys.CREDIT] = frame.credit

    if frame.unbounded is not None:
        frame_map[Keys.UNBOUNDED] = frame.unbounded

    # A response stream that is not the cap's main output names the output
    # it is.
    if frame.output is not None:
        frame_map[Keys.OUTPUT] = frame.output

    try:
        return cbor2.dumps(frame_map)
    except Exception as e:
        raise EncodeError(f"CBOR encoding failed: {e}")


def decode_frame(data: bytes) -> Frame:
    """Decode a frame from CBOR bytes

    Args:
        data: CBOR-encoded bytes

    Returns:
        Decoded Frame

    Raises:
        DecodeError: If decoding fails
        InvalidFrameError: If frame structure is invalid
    """
    if not CBOR2_AVAILABLE:
        raise DecodeError("cbor2 not available")

    try:
        frame_map = cbor2.loads(data)
    except Exception as e:
        raise DecodeError(f"CBOR decoding failed: {e}")

    if not isinstance(frame_map, dict):
        raise InvalidFrameError("expected map")

    # Convert keys to integers if they're not already
    lookup = {}
    for k, v in frame_map.items():
        if isinstance(k, int):
            lookup[k] = v

    # Extract required fields
    # Every frame is of this protocol version: a frame of any other is
    # refused here, not read as one.
    version = lookup.get(Keys.VERSION)
    if version is None:
        raise InvalidFrameError("missing version")
    if not isinstance(version, int) or isinstance(version, bool) or not 0 <= version <= 255:
        raise InvalidFrameError(f"version: {version} is not a protocol version")
    if version != PROTOCOL_VERSION:
        raise InvalidFrameError(
            f"protocol version mismatch: ours {PROTOCOL_VERSION}, theirs {version}"
        )

    # The frame type is read whole and named by the model's numbering.
    frame_type_code = lookup.get(Keys.FRAME_TYPE)
    if frame_type_code is None:
        raise InvalidFrameError("missing frame_type")
    if not isinstance(frame_type_code, int) or isinstance(frame_type_code, bool) or frame_type_code < 0:
        raise InvalidFrameError(f"invalid frame_type: {frame_type_code}")
    frame_type = FrameType.from_code(frame_type_code)
    if frame_type is None:
        raise InvalidFrameError(f"invalid frame_type: {frame_type_code}")

    # Extract ID — strict decode. A malformed or absent id must be a hard
    # DecodeError, never a fabricated MessageId(0)/MessageId.default(): a
    # fabricated id would silently misroute the frame instead of surfacing
    # the corruption.
    if Keys.ID not in lookup:
        raise InvalidFrameError("missing id")
    id_value = lookup[Keys.ID]
    if isinstance(id_value, bytes):
        if len(id_value) != 16:
            raise InvalidFrameError(
                f"malformed id: UUID bytes must be exactly 16 bytes, got {len(id_value)}"
            )
        id_obj = MessageId(id_value)
    elif isinstance(id_value, int) and not isinstance(id_value, bool):
        # bool is an int subclass in Python but CBOR true/false is a distinct
        # major type from an integer — reject it like every other wrong type.
        # The uint variant is unsigned on the wire (matches Go's `case uint64`);
        # a negative CBOR integer is not a valid id and must be a hard decode
        # error, never a wrapped/fabricated value.
        if id_value < 0:
            raise InvalidFrameError(
                f"malformed id: uint must be non-negative, got {id_value}"
            )
        id_obj = MessageId(id_value)
    else:
        raise InvalidFrameError(
            f"malformed id: expected bytes[16] or int, got {type(id_value).__name__}"
        )

    # Extract seq
    seq = lookup.get(Keys.SEQ, 0)

    # Optional fields
    content_type = lookup.get(Keys.CONTENT_TYPE)
    meta = lookup.get(Keys.META)
    payload = lookup.get(Keys.PAYLOAD)
    len_field = lookup.get(Keys.LEN)
    offset = lookup.get(Keys.OFFSET)
    eof = lookup.get(Keys.EOF)
    cap = lookup.get(Keys.CAP)
    stream_id = lookup.get(Keys.STREAM_ID)
    media_urn = lookup.get(Keys.MEDIA_URN)

    # routing_id (optional relay hint) — strict decode. Presence is optional,
    # but a *present* routing_id must be a well-formed MessageId. Silently
    # dropping a malformed one (treating it as absent) would strip the relay
    # hint and misroute the frame; fabricating a MessageId(0) would misroute it
    # the same way. Fail hard instead — never discard, never fabricate.
    if Keys.ROUTING_ID in lookup:
        routing_id_cbor = lookup[Keys.ROUTING_ID]
        if isinstance(routing_id_cbor, bytes):
            if len(routing_id_cbor) != 16:
                raise InvalidFrameError(
                    f"malformed routing_id: UUID bytes must be exactly 16 bytes, "
                    f"got {len(routing_id_cbor)}"
                )
            routing_id = MessageId(routing_id_cbor)
        elif isinstance(routing_id_cbor, int) and not isinstance(routing_id_cbor, bool):
            if routing_id_cbor < 0:
                raise InvalidFrameError(
                    f"malformed routing_id: uint must be non-negative, got {routing_id_cbor}"
                )
            routing_id = MessageId(routing_id_cbor)
        else:
            raise InvalidFrameError(
                f"malformed routing_id: expected bytes[16] or int, "
                f"got {type(routing_id_cbor).__name__}"
            )
    else:
        routing_id = None

    chunk_index = lookup.get(Keys.INDEX)
    chunk_count = lookup.get(Keys.CHUNK_COUNT)
    checksum = lookup.get(Keys.CHECKSUM)

    is_sequence_raw = lookup.get(Keys.IS_SEQUENCE)
    is_sequence = bool(is_sequence_raw) if is_sequence_raw is not None else None

    force_kill_raw = lookup.get(Keys.FORCE_KILL)
    force_kill = bool(force_kill_raw) if force_kill_raw is not None else None

    credit = lookup.get(Keys.CREDIT)
    if credit is not None and not isinstance(credit, int):
        credit = None

    unbounded_raw = lookup.get(Keys.UNBOUNDED)
    unbounded = bool(unbounded_raw) if unbounded_raw is not None else None

    # Which output a response stream is. Present and not a text string is a
    # malformed frame, not an absent name: a stream that says which output it
    # is must be readable.
    output = lookup.get(Keys.OUTPUT) if Keys.OUTPUT in lookup else None
    if Keys.OUTPUT in lookup and not isinstance(output, str):
        raise InvalidFrameError(
            f"output (key {Keys.OUTPUT}) must be a text string, got {type(output).__name__}"
        )
    # Only a STREAM_START says which output it is; the stream's other frames
    # are tied to it by stream_id.
    if output is not None and frame_type != FrameType.STREAM_START:
        raise InvalidFrameError(
            f"{frame_type.name} frame carries output (key {Keys.OUTPUT}), which only STREAM_START may"
        )

    # Validate required fields based on frame type
    if frame_type == FrameType.CHUNK:
        if chunk_index is None:
            raise InvalidFrameError("CHUNK frame missing required field: chunk_index")
        if checksum is None:
            raise InvalidFrameError("CHUNK frame missing required field: checksum")
    # STREAM_END: chunk_count is optional on the wire — unbounded streams make
    # no length promise. Bounded-stream receivers that want to verify
    # completeness check chunk_count when present.
    if frame_type == FrameType.CREDIT:
        if credit is None:
            raise InvalidFrameError("CREDIT frame missing required field: credit")

    frame = Frame(
        frame_type=frame_type,
        id=id_obj,
        version=version,
        seq=seq,
        content_type=content_type,
        meta=meta,
        payload=payload,
        len=len_field,
        offset=offset,
        eof=eof,
        cap=cap,
        stream_id=stream_id,
        media_urn=media_urn,
        routing_id=routing_id,
        chunk_index=chunk_index,
        chunk_count=chunk_count,
        checksum=checksum,
        is_sequence=is_sequence,
        force_kill=force_kill,
        credit=credit,
        unbounded=unbounded,
        output=output,
    )
    # A Policy that does not say a policy is refused here, so every decoded
    # Policy reads (12.2 §Policy).
    if frame_type == FrameType.POLICY:
        try:
            frame.host_policy()
        except ValueError as e:
            raise InvalidFrameError(str(e)) from None
    return frame


def write_frame(writer: BinaryIO, frame: Frame, limits: Limits) -> None:
    """Write a length-prefixed CBOR frame

    Args:
        writer: Binary output stream
        frame: Frame to write
        limits: Protocol limits

    Raises:
        FrameTooLargeError: If frame exceeds limits
        CborError: If write fails
    """
    frame_bytes = encode_frame(frame)

    if len(frame_bytes) > limits.max_frame:
        raise FrameTooLargeError(len(frame_bytes), limits.max_frame)

    if len(frame_bytes) > MAX_FRAME_HARD_LIMIT:
        raise FrameTooLargeError(len(frame_bytes), MAX_FRAME_HARD_LIMIT)

    length = len(frame_bytes)
    length_bytes = length.to_bytes(4, byteorder='big')

    try:
        writer.write(length_bytes)
        writer.write(frame_bytes)
        writer.flush()
    except Exception as e:
        raise CborError(f"Write failed: {e}")


def read_frame(reader: BinaryIO, limits: Limits) -> Optional[Frame]:
    """Read a length-prefixed CBOR frame from a reader

    Returns Ok(None) on clean EOF, Err(UnexpectedEof) on partial read.

    Args:
        reader: Binary input stream
        limits: Protocol limits

    Returns:
        Frame or None on EOF

    Raises:
        UnexpectedEofError: On partial read
        FrameTooLargeError: If frame exceeds limits
        CborError: If read fails
    """
    # Read 4-byte length prefix
    try:
        len_buf = reader.read(4)
    except Exception as e:
        raise CborError(f"Read failed: {e}")

    if len(len_buf) == 0:
        # Clean EOF
        return None

    if len(len_buf) < 4:
        raise UnexpectedEofError()

    length = int.from_bytes(len_buf, byteorder='big')

    # Validate length
    if length > limits.max_frame or length > MAX_FRAME_HARD_LIMIT:
        raise FrameTooLargeError(length, min(limits.max_frame, MAX_FRAME_HARD_LIMIT))

    # Read payload
    try:
        payload = reader.read(length)
    except Exception as e:
        raise CborError(f"Read failed: {e}")

    if len(payload) < length:
        raise UnexpectedEofError()

    frame = decode_frame(payload)
    return frame


class FrameReader:
    """CBOR frame reader with buffering"""

    def __init__(self, reader: BinaryIO, limits: Optional[Limits] = None):
        """Create a new frame reader

        Args:
            reader: Binary input stream
            limits: Optional limits (defaults to Limits.default())
        """
        self.reader = reader
        self.limits = limits if limits is not None else Limits.default()

    @classmethod
    def new(cls, reader: BinaryIO) -> "FrameReader":
        """Create a new frame reader with default limits"""
        return cls(reader)

    @classmethod
    def with_limits(cls, reader: BinaryIO, limits: Limits) -> "FrameReader":
        """Create a new frame reader with specified limits"""
        return cls(reader, limits)

    def set_limits(self, limits: Limits) -> None:
        """Update limits (after handshake)"""
        self.limits = limits

    def read(self) -> Optional[Frame]:
        """Read the next frame

        Returns:
            Frame or None on EOF

        Raises:
            CborError: If read fails
        """
        return read_frame(self.reader, self.limits)

    def get_limits(self) -> Limits:
        """Get the current limits"""
        return self.limits

    def inner_mut(self) -> BinaryIO:
        """Get mutable access to the underlying reader"""
        return self.reader


class FrameWriter:
    """CBOR frame writer with buffering"""

    def __init__(self, writer: BinaryIO, limits: Optional[Limits] = None):
        """Create a new frame writer

        Args:
            writer: Binary output stream
            limits: Optional limits (defaults to Limits.default())
        """
        self.writer = writer
        self.limits = limits if limits is not None else Limits.default()

    @classmethod
    def new(cls, writer: BinaryIO) -> "FrameWriter":
        """Create a new frame writer with default limits"""
        return cls(writer)

    @classmethod
    def with_limits(cls, writer: BinaryIO, limits: Limits) -> "FrameWriter":
        """Create a new frame writer with specified limits"""
        return cls(writer, limits)

    def set_limits(self, limits: Limits) -> None:
        """Update limits (after handshake)"""
        self.limits = limits

    def write(self, frame: Frame) -> None:
        """Write a frame

        Args:
            frame: Frame to write

        Raises:
            CborError: If write fails
        """
        write_frame(self.writer, frame, self.limits)

    def write_chunked(self, request_id: MessageId, stream_id: str, content_type: str, data: bytes) -> None:
        """Write CHUNK frames directly, matching the reference chunking semantics.

        Chunks emitted by this helper always have `seq=0`. Ordering is carried by
        `chunk_index`; the final output stage is responsible for assigning wire
        sequence numbers when needed.

        The first chunk carries the total payload length and content type. The
        final chunk carries `eof=true`. Empty payloads still emit a single EOF
        chunk.
        """
        max_chunk = self.limits.max_chunk

        if len(data) == 0:
            empty = Frame.chunk(
                request_id,
                stream_id,
                0,
                b"",
                0,
                compute_checksum(b""),
            )
            empty.len = 0
            empty.content_type = content_type
            empty.eof = True
            self.write(empty)
            return

        offset = 0
        chunk_index = 0
        total_len = len(data)
        while offset < total_len:
            chunk_size = min(total_len - offset, max_chunk)
            chunk_data = data[offset:offset + chunk_size]
            offset += chunk_size

            frame = Frame.chunk(
                request_id,
                stream_id,
                0,
                chunk_data,
                chunk_index,
                compute_checksum(chunk_data),
            )
            if chunk_index == 0:
                frame.len = total_len
                frame.content_type = content_type
            if offset == total_len:
                frame.eof = True
            self.write(frame)
            chunk_index += 1

    def write_stream_chunked(self, request_id: MessageId, stream_id: str, media_urn: str, payload: bytes) -> None:
        """Write a response using Protocol v2 stream multiplexing.

        Sends: STREAM_START → CHUNK(s) → STREAM_END → END

        Args:
            request_id: The request message ID
            stream_id: Unique stream identifier
            media_urn: Media URN for the stream content type
            payload: The full response payload

        Raises:
            CborError: If write fails
        """
        max_chunk = self.limits.max_chunk

        # STREAM_START
        self.write(Frame.stream_start(request_id, stream_id, media_urn))

        # CHUNK(s)
        offset = 0
        chunk_index = 0
        while offset < len(payload):
            chunk_size = min(len(payload) - offset, max_chunk)
            chunk_data = payload[offset:offset + chunk_size]
            offset += chunk_size
            frame = Frame.chunk(
                request_id,
                stream_id,
                0,
                chunk_data,
                chunk_index,
                compute_checksum(chunk_data),
            )
            self.write(frame)
            chunk_index += 1

        # STREAM_END
        self.write(Frame.stream_end(request_id, stream_id, chunk_index))

        # END
        self.write(Frame.end(request_id, None))

    def get_limits(self) -> Limits:
        """Get the current limits"""
        return self.limits

    def inner_mut(self) -> BinaryIO:
        """Get mutable access to the underlying writer"""
        return self.writer


@dataclass
class HandshakeResult:
    """Result of handshake negotiation"""
    limits: Limits
    manifest: bytes
    pool_states: "PoolStates"


def _required_hello_limit(value: Optional[int], name: str) -> int:
    if value is None:
        raise HandshakeError(f"Protocol violation: HELLO missing positive {name}")
    return value


def _negotiated_initial_credit(ours: int, theirs: int) -> int:
    """The credit window both ends start every stream with (L9): the smaller
    of the two proposals, decided by the proved model. A proposal of zero is a
    handshake failure — under a zero window no chunk could be sent and, with
    nothing consumed, none would ever be granted: every stream would deadlock
    at its first chunk."""
    from capdag.bifaci.credit import negotiate_initial_credit

    if ours < 0 or theirs < 0:
        raise HandshakeError(
            f"Protocol violation: initial_credit is negative (ours {ours}, theirs {theirs})"
        )
    window = negotiate_initial_credit(ours, theirs)
    if window is None:
        raise HandshakeError(
            f"Protocol violation: initial_credit negotiates to zero (ours {ours}, "
            f"theirs {theirs}) — a stream needs a window of at least one chunk"
        )
    return window


def handshake(
    reader: FrameReader,
    writer: FrameWriter,
) -> HandshakeResult:
    """Perform HELLO handshake and extract cartridge manifest (host side - sends first)

    Args:
        reader: Frame reader
        writer: Frame writer

    Returns:
        HandshakeResult with negotiated limits and manifest

    Raises:
        HandshakeError: If handshake fails
    """
    # Send our HELLO
    our_hello = Frame.hello(DEFAULT_MAX_FRAME, DEFAULT_MAX_CHUNK, DEFAULT_MAX_REORDER_BUFFER, DEFAULT_INITIAL_CREDIT)
    writer.write(our_hello)

    # Read their HELLO (should include manifest)
    their_frame = reader.read()
    if their_frame is None:
        raise HandshakeError("connection closed before receiving HELLO")

    if their_frame.frame_type != FrameType.HELLO:
        raise HandshakeError(f"expected HELLO, got {their_frame.frame_type}")

    # Protocol version must match exactly (L1). No cross-version operation.
    their_version = their_frame.hello_version()
    if their_version is None:
        raise HandshakeError("Protocol violation: HELLO missing version")
    if their_version != PROTOCOL_VERSION:
        raise HandshakeError(
            f"protocol version mismatch: ours {PROTOCOL_VERSION}, theirs {their_version}"
        )

    # Extract manifest - REQUIRED for cartridges
    manifest = their_frame.hello_manifest()
    if manifest is None:
        raise HandshakeError("Cartridge HELLO missing required manifest")
    # The pool-state map is MANDATORY on a cartridge HELLO (see
    # ``bifaci.pools``): a missing or malformed map is a protocol
    # violation, never a default.
    pool_bytes = their_frame.pool_state_bytes()
    if pool_bytes is None:
        raise HandshakeError("Cartridge HELLO missing required concurrency-pool state map")
    try:
        pool_states = decode_pool_states(pool_bytes)
    except ValueError as exc:
        raise HandshakeError(f"Cartridge HELLO pool-state map: {exc}") from exc

    # Negotiate minimum of both
    their_max_frame = _required_hello_limit(their_frame.hello_max_frame(), "max_frame")
    their_max_chunk = _required_hello_limit(their_frame.hello_max_chunk(), "max_chunk")
    their_max_reorder_buffer = _required_hello_limit(
        their_frame.hello_max_reorder_buffer(), "max_reorder_buffer"
    )
    their_initial_credit = _required_hello_limit(
        their_frame.hello_initial_credit(), "initial_credit"
    )

    limits = Limits(
        max_frame=min(DEFAULT_MAX_FRAME, their_max_frame),
        max_chunk=min(DEFAULT_MAX_CHUNK, their_max_chunk),
        max_reorder_buffer=min(DEFAULT_MAX_REORDER_BUFFER, their_max_reorder_buffer),
        initial_credit=_negotiated_initial_credit(DEFAULT_INITIAL_CREDIT, their_initial_credit),
    )

    # Update both reader and writer with negotiated limits
    reader.set_limits(limits)
    writer.set_limits(limits)

    return HandshakeResult(
        limits=limits,
        manifest=bytes(manifest),
        pool_states=pool_states,
    )


def handshake_accept(
    reader: FrameReader,
    writer: FrameWriter,
    manifest: bytes,
    pool_states: "PoolStates",
) -> Limits:
    """Accept HELLO handshake with manifest (cartridge side - receives first, sends manifest in response)

    Reads host's HELLO, sends our HELLO with manifest, returns negotiated limits.
    The manifest is REQUIRED - cartridges MUST provide their manifest.

    Args:
        reader: Frame reader
        writer: Frame writer
        manifest: Cartridge manifest bytes (REQUIRED)

    Returns:
        Negotiated limits

    Raises:
        HandshakeError: If handshake fails
    """
    # Read their HELLO first (host initiates)
    their_frame = reader.read()
    if their_frame is None:
        raise HandshakeError("connection closed before receiving HELLO")

    if their_frame.frame_type != FrameType.HELLO:
        raise HandshakeError(f"expected HELLO, got {their_frame.frame_type}")

    # Protocol version must match exactly (L1). No cross-version operation.
    their_version = their_frame.hello_version()
    if their_version is None:
        raise HandshakeError("Protocol violation: HELLO missing version")
    if their_version != PROTOCOL_VERSION:
        raise HandshakeError(
            f"protocol version mismatch: ours {PROTOCOL_VERSION}, theirs {their_version}"
        )

    # Negotiate minimum of both
    their_max_frame = _required_hello_limit(their_frame.hello_max_frame(), "max_frame")
    their_max_chunk = _required_hello_limit(their_frame.hello_max_chunk(), "max_chunk")
    their_max_reorder_buffer = _required_hello_limit(
        their_frame.hello_max_reorder_buffer(), "max_reorder_buffer"
    )
    their_initial_credit = _required_hello_limit(
        their_frame.hello_initial_credit(), "initial_credit"
    )

    limits = Limits(
        max_frame=min(DEFAULT_MAX_FRAME, their_max_frame),
        max_chunk=min(DEFAULT_MAX_CHUNK, their_max_chunk),
        max_reorder_buffer=min(DEFAULT_MAX_REORDER_BUFFER, their_max_reorder_buffer),
        initial_credit=_negotiated_initial_credit(DEFAULT_INITIAL_CREDIT, their_initial_credit),
    )

    # Send our HELLO with manifest
    our_hello = Frame.hello_with_manifest(
        limits.max_frame,
        limits.max_chunk,
        manifest,
        pool_states,
        limits.max_reorder_buffer,
        limits.initial_credit,
    )
    writer.write(our_hello)

    # Update both reader and writer with negotiated limits
    reader.set_limits(limits)
    writer.set_limits(limits)

    return limits


def identity_nonce() -> bytes:
    """CBOR-encoded Text("bifaci") — deterministic 7-byte nonce for identity verification.

    Mirrors Rust ``bifaci::io::identity_nonce``. Used by the in-process
    cartridge host's identity handler, which echoes the raw nonce bytes
    back unchanged (no CBOR decode/encode).
    """
    import cbor2
    return cbor2.dumps("bifaci")


def identity_probe_frames(rid: MessageId, xid: MessageId) -> list:
    """The identity probe for request ``rid`` on routing id ``xid``:
    REQ(CAP_IDENTITY), STREAM_START, one CHUNK carrying the nonce wrapped as one
    CBOR byte string, STREAM_END(1) and END. The handshake's verification and
    every relay-switch probe send exactly these."""
    import cbor2

    stream_id = "identity-verify"
    cbor_nonce = cbor2.dumps(identity_nonce())
    frames = [
        Frame.req(rid, CAP_IDENTITY, b"", "application/cbor"),
        Frame.stream_start(rid, stream_id, "media:", is_sequence=False),
        Frame.chunk(rid, stream_id, 0, cbor_nonce, 0, compute_checksum(cbor_nonce)),
        Frame.stream_end(rid, stream_id, 1),
        Frame.end(rid, None),
    ]
    for frame in frames:
        frame.routing_id = xid
    return frames


class IdentityEcho:
    """Judges an identity echo frame by frame: each CHUNK must carry a CBOR byte
    string, their concatenation at END must be the nonce, and an ERR is the
    probe failing. The handshake's verification and every relay-switch probe
    judge the echo the same way."""

    def __init__(self) -> None:
        self._bytes = bytearray()

    def accept(self, frame: Frame) -> bool:
        """True when the echo is complete and right; raises HandshakeError
        naming what is wrong otherwise."""
        import cbor2

        if frame.frame_type == FrameType.CHUNK:
            try:
                value = cbor2.loads(frame.payload or b"")
            except Exception as e:
                raise HandshakeError(f"Failed to decode CBOR chunk: {e}") from e
            if not isinstance(value, bytes):
                raise HandshakeError(f"Expected bytes chunk, got {value!r}")
            self._bytes.extend(value)
            return False
        if frame.frame_type == FrameType.END:
            nonce = identity_nonce()
            if bytes(self._bytes) != nonce:
                raise HandshakeError(
                    f"Identity verification failed: payload mismatch "
                    f"(expected {len(nonce)} bytes, got {len(self._bytes)})"
                )
            return True
        if frame.frame_type == FrameType.ERR:
            code = frame.error_code()
            if not code:
                raise HandshakeError("ERR frame missing required text code")
            msg = frame.error_message()
            if not msg:
                raise HandshakeError("ERR frame missing required text message")
            raise HandshakeError(f"Identity verification failed: [{code}] {msg}")
        if frame.frame_type in (
            FrameType.STREAM_START,
            FrameType.STREAM_END,
            FrameType.LOG,
            FrameType.CREDIT,
            FrameType.HEARTBEAT,
        ):
            # Control/side-channel frames are legal ANYWHERE during the probe
            # (12.4: LOG interleaves without affecting data flow; CREDIT and
            # HEARTBEAT are the control plane the writer gate itself exempts,
            # L4). A cartridge crediting its probe input as it consumes (L10)
            # must not fail identity verification.
            return False
        raise HandshakeError(f"Identity verification: unexpected frame type {frame.frame_type}")


def verify_identity(reader: FrameReader, writer: FrameWriter) -> None:
    """Verify a peer's CAP_IDENTITY handler: send the identity probe
    (``identity_probe_frames``) and judge its echo (``IdentityEcho``)."""
    _verify_identity_with(reader, writer, identity_probe_frames(MessageId.new_uuid(), MessageId(0)))


def verify_addressed_identity(reader: FrameReader, writer: FrameWriter, target) -> None:
    """``verify_identity`` through a host carrying several cartridges: the
    probe's REQ names ``target`` (a ``CartridgeAddress``), the cartridge the
    host delivers it to."""
    frames = identity_probe_frames(MessageId.new_uuid(), MessageId(0))
    target.stamp(frames[0])
    _verify_identity_with(reader, writer, frames)


def _verify_identity_with(reader: FrameReader, writer: FrameWriter, frames: list) -> None:
    for frame in frames:
        writer.write(frame)
    echo = IdentityEcho()
    while True:
        frame = reader.read()
        if frame is None:
            raise HandshakeError("Connection closed during identity verification")
        if echo.accept(frame):
            return


# =============================================================================
# Async I/O - for CartridgeHostRuntime
# =============================================================================


class AsyncFrameReader:
    """Async frame reader for reading CBOR frames from an async stream"""

    def __init__(self, stream):
        """Create async frame reader

        Args:
            stream: Async readable stream (asyncio.StreamReader or similar)
        """
        self.stream = stream
        self.limits = Limits(max_frame=DEFAULT_MAX_FRAME, max_chunk=DEFAULT_MAX_CHUNK)

    def set_limits(self, limits: Limits):
        """Update frame size limits"""
        self.limits = limits

    async def read(self) -> Optional[Frame]:
        """Read one frame from the stream

        Returns:
            Frame if read successfully, None on EOF

        Raises:
            CborError: If read fails
        """
        # Read 4-byte length prefix
        try:
            length_bytes = await self.stream.readexactly(4)
        except asyncio.IncompleteReadError:
            return None  # EOF
        except Exception as e:
            raise UnexpectedEofError(f"Failed to read length prefix: {e}")

        frame_len = int.from_bytes(length_bytes, byteorder='big')

        # Check against limits
        if frame_len > self.limits.max_frame:
            raise FrameTooLargeError(frame_len, self.limits.max_frame)

        # Read frame data
        try:
            frame_data = await self.stream.readexactly(frame_len)
        except asyncio.IncompleteReadError:
            raise UnexpectedEofError("Incomplete frame data")
        except Exception as e:
            raise CborError(f"Failed to read frame data: {e}")

        # Decode frame
        return decode_frame(frame_data)


class AsyncFrameWriter:
    """Async frame writer for writing CBOR frames to an async stream"""

    def __init__(self, stream):
        """Create async frame writer

        Args:
            stream: Async writable stream (asyncio.StreamWriter or similar)
        """
        self.stream = stream
        self.limits = Limits(max_frame=DEFAULT_MAX_FRAME, max_chunk=DEFAULT_MAX_CHUNK)

    def set_limits(self, limits: Limits):
        """Update frame size limits"""
        self.limits = limits

    async def write(self, frame: Frame):
        """Write one frame to the stream

        Args:
            frame: Frame to write

        Raises:
            CborError: If write fails
        """
        # Encode frame
        frame_data = encode_frame(frame)
        frame_len = len(frame_data)

        # Check against limits
        if frame_len > self.limits.max_frame:
            raise FrameTooLargeError(frame_len, self.limits.max_frame)

        # Write length prefix + frame data
        length_bytes = frame_len.to_bytes(4, byteorder='big')
        self.stream.write(length_bytes + frame_data)
        await self.stream.drain()


@dataclass
class HandshakeResult:
    """Result of handshake"""
    limits: Limits
    manifest: bytes
    pool_states: "PoolStates"


async def handshake_async(
    reader: AsyncFrameReader,
    writer: AsyncFrameWriter,
) -> HandshakeResult:
    """Perform HELLO handshake (host side - sends first, expects manifest in response)

    Sends host's HELLO, reads cartridge's HELLO with manifest, returns negotiated limits and manifest.

    Args:
        reader: Async frame reader
        writer: Async frame writer

    Returns:
        HandshakeResult with limits and manifest

    Raises:
        HandshakeError: If handshake fails
    """
    # Send our HELLO
    our_hello = Frame.hello(DEFAULT_MAX_FRAME, DEFAULT_MAX_CHUNK, DEFAULT_MAX_REORDER_BUFFER, DEFAULT_INITIAL_CREDIT)
    await writer.write(our_hello)

    # Read their HELLO (should include manifest)
    their_frame = await reader.read()
    if their_frame is None:
        raise HandshakeError("connection closed before receiving HELLO")

    if their_frame.frame_type != FrameType.HELLO:
        raise HandshakeError(f"expected HELLO, got {their_frame.frame_type}")

    # Protocol version must match exactly (L1). No cross-version operation.
    their_version = their_frame.hello_version()
    if their_version is None:
        raise HandshakeError("Protocol violation: HELLO missing version")
    if their_version != PROTOCOL_VERSION:
        raise HandshakeError(
            f"protocol version mismatch: ours {PROTOCOL_VERSION}, theirs {their_version}"
        )

    # Extract manifest - REQUIRED for cartridges
    manifest = their_frame.hello_manifest()
    if manifest is None:
        raise HandshakeError("Cartridge HELLO missing required manifest")
    # The pool-state map is MANDATORY on a cartridge HELLO (see
    # ``bifaci.pools``): a missing or malformed map is a protocol
    # violation, never a default.
    pool_bytes = their_frame.pool_state_bytes()
    if pool_bytes is None:
        raise HandshakeError("Cartridge HELLO missing required concurrency-pool state map")
    try:
        pool_states = decode_pool_states(pool_bytes)
    except ValueError as exc:
        raise HandshakeError(f"Cartridge HELLO pool-state map: {exc}") from exc

    # Negotiate minimum of both
    their_max_frame = _required_hello_limit(their_frame.hello_max_frame(), "max_frame")
    their_max_chunk = _required_hello_limit(their_frame.hello_max_chunk(), "max_chunk")
    their_max_reorder_buffer = _required_hello_limit(
        their_frame.hello_max_reorder_buffer(), "max_reorder_buffer"
    )
    their_initial_credit = _required_hello_limit(
        their_frame.hello_initial_credit(), "initial_credit"
    )

    limits = Limits(
        max_frame=min(DEFAULT_MAX_FRAME, their_max_frame),
        max_chunk=min(DEFAULT_MAX_CHUNK, their_max_chunk),
        max_reorder_buffer=min(DEFAULT_MAX_REORDER_BUFFER, their_max_reorder_buffer),
        initial_credit=_negotiated_initial_credit(DEFAULT_INITIAL_CREDIT, their_initial_credit),
    )

    # Update both reader and writer with negotiated limits
    reader.set_limits(limits)
    writer.set_limits(limits)

    return HandshakeResult(
        limits=limits,
        manifest=bytes(manifest),
        pool_states=pool_states,
    )
