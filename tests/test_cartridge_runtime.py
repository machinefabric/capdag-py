"""Tests for cartridge_runtime module"""

import pytest
import json
import cbor2
import sys
import queue
import io
import threading
import time
from capdag.bifaci.cartridge_runtime import (
    COALESCE_MAX_AGE_SECONDS,
    CartridgeRuntime,
    NoPeerInvoker,
    CliStreamEmitter,
    PeerRequestError,
    DeserializeError,
    CapUrnError,
    extract_effective_payload,
    find_stream,
    require_stream,
    demux_peer_response,
    demux_multi_stream,
    PeerResponseItem,
    PeerResponse,
    ProgressSender,
    ThreadSafeEmitter,
    SyncFrameWriter,
    InputStream,
    InputPackage,
    InputGrantEmitter,
    InputCreditContext,
    StreamError,
    SeqReassembly,
    try_decode_sequence_item,
    OutputStream,
    PeerCall,
    RuntimeError as CartridgeRuntimeError,
    NoHandlerError,
    MissingArgumentError,
    UnknownSubcommandError,
    ManifestError,
    PeerResponseError,
    HandlerError,
    Request,
    ResponseOutputs,
    UnknownOutputError,
    WET_KEY_REQUEST,
    dispatch_op,
    OpFactory,
    GatedWrite,
    write_gated,
    RuntimePools,
    demux_peer_response,
    StreamAbandoned,
    TerminalClaim,
    HeartbeatResponder,
    spawn_frame_reader,
    RemoteError,
    _handler_err_frame,
)
from ops import Op, OpMetadata, DryContext, WetContext, ExecutionFailedError
from capdag.cap.caller import CapArgumentValue
from capdag.bifaci.manifest import CapManifest
from capdag.urn.media_urn import MediaUrn
from capdag.bifaci.frame import (
    DEFAULT_MAX_FRAME, DEFAULT_MAX_CHUNK, DEFAULT_INITIAL_CREDIT,
    Frame, FrameType, MessageId, CreditDirection, DropReason, compute_checksum,
    AttributionClass,
)
from capdag.bifaci.credit import CreditGate, CreditRouter, CreditClosed
from capdag.bifaci.stats import DropCounters, DropSnapshot, StragglerCounters, TerminatedFlows
from capdag.standard.caps import CAP_IDENTITY, CAP_DISCARD, CAP_ADAPTER_SELECTION

# Test manifest JSON with a single cap for basic tests.
# Note: cap URN uses "cap:test" which lacks in/out tags, so CapManifest deserialization
# may fail because Cap requires in/out specs. For tests that only need raw manifest bytes
# (CBOR mode handshake), this is fine. For tests that need parsed CapManifest, use
# VALID_MANIFEST instead.
TEST_MANIFEST = '{"name":"TestCartridge","version":"1.0.0","channel":"release","registry_url":null,"description":"Test cartridge","cap_groups":[{"name":"default","caps":[{"urn":"cap:effect=none","title":"Identity","aliases":["identity"],"args":[{"media_urn":"media:","name":"input","required":true,"sources":[{"stdin":"media:"}]}],"outputs":[{"media_urn":"media:","name":"output","output_description":"The output"}]},{"urn":"cap:test","title":"Test","aliases":["test"],"args":[{"media_urn":"media:","name":"input","required":true,"sources":[{"stdin":"media:"}]}],"outputs":[{"media_urn":"media:","name":"output","output_description":"The output"}]}]}]}'

# Valid manifest with explicit identity and one additional cap for tests that need parsed CapManifest
VALID_MANIFEST = '{"name":"TestCartridge","version":"1.0.0","channel":"release","registry_url":null,"description":"Test cartridge","cap_groups":[{"name":"default","caps":[{"urn":"cap:effect=none","title":"Identity","aliases":["identity"],"args":[{"media_urn":"media:","name":"input","required":true,"sources":[{"stdin":"media:"}]}],"outputs":[{"media_urn":"media:","name":"output","output_description":"The input data, unchanged"}]},{"urn":"cap:in=\\"media:void\\";test;out=\\"media:void\\"","title":"Test","aliases":["test"]}]}]}'


# =============================================================================
# Test helpers
# =============================================================================


def _full_network():
    """A network handle under `full`, for handlers run directly by tests."""
    from capdag.bifaci.cartridge_runtime import NetworkAccess
    from capdag.bifaci.policy import HostPolicy, LivePolicy, NetworkPolicy

    return NetworkAccess(LivePolicy(HostPolicy(NetworkPolicy.FULL)))

def make_test_frames(media_urn: str, data: bytes) -> queue.Queue:
    """Create a queue.Queue of raw wire frames for testing a single-stream
    input — this is the WIRE representation (what `demux_multi_stream`
    consumes), not the handler-facing contract (which is the live
    `InputPackage` from `Request.take_input()`)."""
    from capdag.bifaci.frame import compute_checksum
    request_id = MessageId(0)
    frames = queue.Queue()
    frames.put(Frame.stream_start(request_id, "arg-0", media_urn))
    encoded = cbor2.dumps(data)
    frames.put(Frame.chunk(request_id, "arg-0", 0, encoded, 0, compute_checksum(encoded)))
    frames.put(Frame.stream_end(request_id, "arg-0", 1))
    frames.put(Frame.end(request_id, None))
    return frames


def collect_input_bytes(input_pkg: InputPackage) -> bytes:
    """Test helper: flatten every stream's items into concatenated bytes, in
    arrival order — mirrors what handlers do with `req.take_input()` when
    they don't care about stream boundaries."""
    result = bytearray()
    while True:
        stream = input_pkg.recv()
        if stream is None:
            return bytes(result)
        if isinstance(stream, Exception):
            raise stream
        result.extend(stream.collect_bytes())


def invoke_op(factory: OpFactory, frames: queue.Queue, emitter) -> None:
    """Helper: invoke a factory-produced Op with test input (raw wire frames,
    demuxed live exactly like the real runtime) and output."""
    op = factory()
    peer = NoPeerInvoker()
    input_package = demux_multi_stream(frames)
    dispatch_op(op, input_package, ResponseOutputs.undeclared(emitter), peer, _full_network())


def create_test_cap(urn_str: str, title: str, command: str, args: list):
    """Helper function to create a Cap for tests: a cap that gives something
    declares its main output."""
    from capdag.urn.cap_urn import CapUrn
    from capdag.cap.definition import Cap, CapOutput
    from capdag.urn.media_urn import MediaUrn
    urn = CapUrn.from_string(urn_str)
    cap = Cap(urn, title, [command])
    cap.args = args
    if not MediaUrn.from_string(urn.out_spec()).is_void():
        cap.add_output(CapOutput(urn.out_spec(), "output", "The output"))
    return cap


def cli_extract_value(runtime, cap, cli_args, stdin_data=None):
    """Drive the full CLI flow (build_payload_from_cli → extract_effective_payload)
    and return the first argument's `value` field. Returns the raw value (bytes
    for scalar, list for sequence) so tests can assert on file contents directly.
    """
    from capdag.bifaci.cartridge_runtime import (
        build_cli_foreach_iterations,
        extract_effective_payload,
    )
    # Manually mirror build_payload_from_cli when stdin_data provided so tests
    # don't rely on the runtime's non-blocking stdin probe.
    if stdin_data is not None:
        from capdag.cap.caller import CapArgumentValue
        from capdag.cap.definition import StdinSource as _StdinSource
        arguments = []
        for arg_def in cap.get_args():
            value, came_from_stdin = runtime._extract_arg_value(arg_def, cli_args, stdin_data)
            if value is not None:
                media_urn = arg_def.media_urn
                if came_from_stdin:
                    for s in arg_def.sources:
                        if isinstance(s, _StdinSource):
                            media_urn = s.stdin
                            break
                arguments.append(CapArgumentValue(media_urn=media_urn, value=value))
        cbor_args = [{"media_urn": a.media_urn, "value": a.value} for a in arguments]
        raw_payload = cbor2.dumps(cbor_args)
    else:
        raw_payload = runtime.build_payload_from_cli(cap, cli_args)
    iterations = build_cli_foreach_iterations(raw_payload, cap)
    # For non-foreach (single iteration) tests, return the first arg's value.
    payload = extract_effective_payload(iterations[0], "application/cbor", cap, True)
    arr = cbor2.loads(payload)
    return arr[0]["value"]


def cli_extract_all_iterations(runtime, cap, cli_args):
    """Drive build_payload_from_cli + build_cli_foreach_iterations and return
    a list of effective payloads (one per CLI foreach iteration)."""
    from capdag.bifaci.cartridge_runtime import (
        build_cli_foreach_iterations,
        extract_effective_payload,
    )
    raw_payload = runtime.build_payload_from_cli(cap, cli_args)
    iterations = build_cli_foreach_iterations(raw_payload, cap)
    return [extract_effective_payload(it, "application/cbor", cap, True) for it in iterations]


# TEST7204: a handler that cannot go on without its peer's answer, and raises
# the peer's error as it came, ends its request with the peer's ERR — its
# code, class, message and hint — not a HANDLER_ERROR of its own. A peer
# refused for a cartridge that is not installed thus names the command that
# installs it. (mirrors Rust TEST7204)
def test_7204_a_forwarded_peer_error_ends_the_request_as_the_peers_err():
    from capdag.bifaci.frame import AttributionClass

    refused = RemoteError(
        "CARTRIDGE_INSTALL_FAILED", AttributionClass.ENVIRONMENT,
        "ggufcartridge provides the inference cap and is not installed, and installing it failed",
        None, "capdag cartridge install ggufcartridge",
    )

    class ForwardingOp(Op):
        async def perform(self, dry, wet):
            req = wet.get_required(WET_KEY_REQUEST)
            _ = req.take_input()
            raise refused
        def metadata(self): return OpMetadata.builder("ForwardingOp").build()

    with pytest.raises(RemoteError) as raised:
        invoke_op(ForwardingOp, make_test_frames("media:", b"page"), CliStreamEmitter())
    assert raised.value is refused, "the peer's error crosses the op boundary unchanged"

    frame = _handler_err_frame(MessageId(7), raised.value)
    assert frame.error_code() == "CARTRIDGE_INSTALL_FAILED"
    assert frame.attribution_class() is AttributionClass.ENVIRONMENT
    assert frame.error_message() == refused.message
    assert frame.error_hint() == "capdag cartridge install ggufcartridge"

    class FailingOp(Op):
        async def perform(self, dry, wet):
            raise ValueError("something broke")
        def metadata(self): return OpMetadata.builder("FailingOp").build()

    with pytest.raises(HandlerError) as own:
        invoke_op(FailingOp, make_test_frames("media:", b"page"), CliStreamEmitter())
    plain = _handler_err_frame(MessageId(8), own.value)
    assert plain.error_code() == "HANDLER_ERROR"
    assert plain.error_hint() is None


# TEST248: Test register_op and find_handler by exact cap URN
def test_248_register_and_find_handler():
    class EmitBytesOp(Op):
        async def perform(self, dry, wet):
            req = wet.get_required(WET_KEY_REQUEST)
            _ = req.take_input()
            req.emitter().emit_cbor(b"result")
        def metadata(self): return OpMetadata.builder("EmitBytesOp").build()

    runtime = CartridgeRuntime(TEST_MANIFEST.encode('utf-8'))
    runtime.register_op("cap:in=media:;test;out=media:", EmitBytesOp)
    assert runtime.find_handler("cap:in=media:;test;out=media:") is not None


# TEST249: Test register_op handler echoes bytes directly
def test_249_raw_handler():
    received = []

    class EchoOp(Op):
        async def perform(self, dry, wet):
            req = wet.get_required(WET_KEY_REQUEST)
            data = collect_input_bytes(req.take_input())
            received.append(data)
            req.emitter().emit_cbor(data)
        def metadata(self): return OpMetadata.builder("EchoOp").build()

    runtime = CartridgeRuntime.with_manifest(_defined_caps(["cap:raw"]))
    runtime.register_op("cap:raw", EchoOp)

    factory = runtime.find_handler("cap:raw")
    assert factory is not None

    frames = make_test_frames("media:", b"echo this")
    emitter = CliStreamEmitter()
    invoke_op(factory, frames, emitter)
    assert received[0] == b"echo this", "Op handler must echo payload"


# TEST250: Test Op handler collects input and processes it
def test_250_typed_handler_deserialization():
    received = []

    class JsonKeyOp(Op):
        async def perform(self, dry, wet):
            req = wet.get_required(WET_KEY_REQUEST)
            all_bytes = collect_input_bytes(req.take_input())
            data = json.loads(all_bytes)
            value = data.get("key", "missing").encode('utf-8')
            received.append(value)
            req.emitter().emit_cbor(value)
        def metadata(self): return OpMetadata.builder("JsonKeyOp").build()

    runtime = CartridgeRuntime(TEST_MANIFEST.encode('utf-8'))
    runtime.register_op("cap:test", JsonKeyOp)

    factory = runtime.find_handler("cap:test")
    assert factory is not None

    frames = make_test_frames("media:", b'{"key":"hello"}')
    emitter = CliStreamEmitter()
    invoke_op(factory, frames, emitter)
    assert received[0] == b"hello"


# TEST251: Test Op handler propagates errors through RuntimeError::Handler
def test_251_typed_handler_rejects_invalid_json():
    class JsonParseOp(Op):
        async def perform(self, dry, wet):
            req = wet.get_required(WET_KEY_REQUEST)
            all_bytes = collect_input_bytes(req.take_input())
            data = json.loads(all_bytes)  # raises on bad JSON
            _ = data
        def metadata(self): return OpMetadata.builder("JsonParseOp").build()

    runtime = CartridgeRuntime(TEST_MANIFEST.encode('utf-8'))
    runtime.register_op("cap:test", JsonParseOp)

    factory = runtime.find_handler("cap:test")
    frames = make_test_frames("media:", b"not json {{{{")
    emitter = CliStreamEmitter()

    with pytest.raises(Exception) as exc_info:
        invoke_op(factory, frames, emitter)

    assert exc_info.value is not None, "Invalid input must produce an error"


# TEST252: Test find_handler returns None for unregistered cap URNs
def test_252_find_handler_unknown_cap():
    runtime = CartridgeRuntime(TEST_MANIFEST.encode('utf-8'))
    assert runtime.find_handler("cap:nonexistent") is None


# TEST293: Test CartridgeRuntime Op registration and lookup by exact and non-existent cap URN
def test_293_cartridge_runtime_handler_registration():
    class JsonEchoOp(Op):
        async def perform(self, dry, wet):
            req = wet.get_required(WET_KEY_REQUEST)
            _ = req.take_input()
            req.emitter().emit_cbor(b"echo")
        def metadata(self): return OpMetadata.builder("JsonEchoOp").build()

    class TransformOp(Op):
        async def perform(self, dry, wet):
            req = wet.get_required(WET_KEY_REQUEST)
            _ = req.take_input()
            req.emitter().emit_cbor(b"transformed")
        def metadata(self): return OpMetadata.builder("TransformOp").build()

    runtime = CartridgeRuntime.with_manifest(_defined_caps(["cap:json-echo", "cap:transform"]))
    runtime.register_op("cap:json-echo", JsonEchoOp)
    runtime.register_op("cap:transform", TransformOp)

    assert runtime.find_handler("cap:json-echo") is JsonEchoOp
    assert runtime.find_handler("cap:transform") is TransformOp
    assert runtime.find_handler("cap:nonexistent") is None


# TEST253: Test OpFactory can be cloned via Arc and sent across tasks (Send + Sync)
def test_253_handler_is_send_sync():
    import threading

    received = []

    class EmitAndRecordOp(Op):
        async def perform(self, dry, wet):
            req = wet.get_required(WET_KEY_REQUEST)
            _ = req.take_input()
            req.emitter().emit_cbor(b"done")
            received.append(b"done")
        def metadata(self): return OpMetadata.builder("EmitAndRecordOp").build()

    runtime = CartridgeRuntime.with_manifest(_defined_caps(["cap:threaded"]))
    runtime.register_op("cap:threaded", EmitAndRecordOp)

    factory = runtime.find_handler("cap:threaded")
    assert factory is not None

    def thread_func():
        frames = make_test_frames("media:", b"{}")
        emitter = CliStreamEmitter()
        invoke_op(factory, frames, emitter)

    thread = threading.Thread(target=thread_func)
    thread.start()
    thread.join()
    assert received == [b"done"]


# TEST254: Test NoPeerInvoker always returns PeerRequest error
def test_254_no_peer_invoker():
    no_peer = NoPeerInvoker()

    with pytest.raises(PeerRequestError) as exc_info:
        no_peer.invoke("cap:test", [])

    assert "not supported" in str(exc_info.value).lower()


# TEST255: Test NoPeerInvoker call_with_bytes also returns error
def test_255_no_peer_invoker_with_arguments():
    no_peer = NoPeerInvoker()
    args = [CapArgumentValue.from_str("media:test", "value")]

    with pytest.raises(PeerRequestError):
        no_peer.invoke("cap:test", args)


# TEST256: Test CartridgeRuntime::with_manifest_json stores manifest data and parses when valid
def test_256_with_manifest_json():
    runtime_basic = CartridgeRuntime.with_manifest_json(TEST_MANIFEST)
    assert len(runtime_basic.manifest_data) > 0

    # VALID_MANIFEST has proper in/out specs
    runtime_valid = CartridgeRuntime.with_manifest_json(VALID_MANIFEST)
    assert len(runtime_valid.manifest_data) > 0
    assert runtime_valid.manifest is not None, "VALID_MANIFEST must parse into CapManifest"


# TEST257: A runtime built from a manifest that is not JSON is refused at
# construction, naming the parse fault; no runtime exists to send HELLO
def test_257_new_with_invalid_json():
    with pytest.raises(ValueError) as refusal:
        CartridgeRuntime(b"not json")
    message = str(refusal.value)
    assert message.startswith("the cartridge's manifest is invalid: "), message
    assert "Expecting value" in message, f"the refusal carries the parser's reason: {message}"


# TEST7426: A runtime built from a manifest lacking a required field is
# refused at construction, naming the field; one without the identity cap is
# refused the same way
def test_7426_manifest_missing_required_field_refused():
    without_registry_url = VALID_MANIFEST.replace('"registry_url":null,', "", 1)
    assert without_registry_url != VALID_MANIFEST, "the field was taken out"
    with pytest.raises(ValueError) as refusal:
        CartridgeRuntime.with_manifest_json(without_registry_url)
    message = str(refusal.value)
    assert message.startswith("the cartridge's manifest is invalid: "), message
    assert "registry_url" in message, f"the refusal names the missing field: {message}"

    without_identity = '{"name":"TestCartridge","version":"1.0.0","channel":"release","registry_url":null,"description":"Test cartridge","cap_groups":[{"name":"default","caps":[{"urn":"cap:in=\\"media:void\\";test;out=\\"media:void\\"","title":"Test","aliases":["test"]}]}]}'
    with pytest.raises(ValueError) as refusal:
        CartridgeRuntime.with_manifest_json(without_identity)
    message = str(refusal.value)
    assert message.startswith("the cartridge's manifest is invalid: ") and "CAP_IDENTITY" in message, message


# TEST258: Test CartridgeRuntime::with_manifest creates runtime with valid manifest data
def test_258_with_manifest_struct():
    manifest_dict = json.loads(VALID_MANIFEST)
    manifest = CapManifest.from_dict(manifest_dict)
    runtime = CartridgeRuntime.with_manifest(manifest)
    assert len(runtime.manifest_data) > 0
    assert runtime.manifest is not None


# TEST259: Test extract_effective_payload with non-CBOR content_type returns raw payload unchanged
def test_259_extract_effective_payload_non_cbor():
    cap = create_test_cap('cap:in=media:void;test;out=media:void', "Test", "test", [])
    payload = b"raw data"
    result = extract_effective_payload(payload, "application/json", cap, True)
    assert result == payload


# TEST260: Test extract_effective_payload with None content_type returns raw payload unchanged
def test_260_extract_effective_payload_no_content_type():
    cap = create_test_cap('cap:in=media:void;test;out=media:void', "Test", "test", [])
    payload = b"raw data"
    result = extract_effective_payload(payload, "", cap, True)
    assert result == payload


# TEST261: Test extract_effective_payload with CBOR content extracts matching argument value
def test_261_extract_effective_payload_cbor_match():
    args = [{"media_urn": "media:enc=utf8;string", "value": b"hello"}]
    payload = cbor2.dumps(args)
    cap = create_test_cap('cap:in="media:enc=utf8;string";test;out="media:void"', "Test", "test", [])
    result = extract_effective_payload(payload, "application/cbor", cap, False)
    # NEW REGIME: result is full CBOR array; extract value from matching arg
    result_arr = cbor2.loads(result)
    assert isinstance(result_arr, list) and len(result_arr) == 1
    assert result_arr[0]["value"] == b"hello"


# TEST262: Test extract_effective_payload with CBOR content fails when no argument matches expected input
def test_262_extract_effective_payload_cbor_no_match():
    args = [{"media_urn": "media:other-type", "value": b"data"}]
    payload = cbor2.dumps(args)
    cap = create_test_cap('cap:in="media:enc=utf8;string";test;out="media:void"', "Test", "test", [])
    with pytest.raises(DeserializeError) as exc_info:
        extract_effective_payload(payload, "application/cbor", cap, False)
    assert "No argument found matching" in str(exc_info.value)


# TEST263: Test extract_effective_payload with invalid CBOR bytes returns deserialization error
def test_263_extract_effective_payload_invalid_cbor():
    cap = create_test_cap('cap:in=media:void;test;out=media:void', "Test", "test", [])
    with pytest.raises(DeserializeError):
        extract_effective_payload(b"not cbor", "application/cbor", cap, False)


# TEST264: Test extract_effective_payload with CBOR non-array (e.g. map) returns error
def test_264_extract_effective_payload_cbor_not_array():
    payload = cbor2.dumps({})  # CBOR map, not array
    cap = create_test_cap('cap:in=media:void;test;out=media:void', "Test", "test", [])
    with pytest.raises(DeserializeError):
        extract_effective_payload(payload, "application/cbor", cap, False)


# TEST266: Test CliFrameSender wraps CliStreamEmitter correctly (basic construction)
def test_266_cli_stream_emitter_construction():
    emitter = CliStreamEmitter()
    assert emitter.ndjson, "default CLI emitter must use NDJSON"

    emitter2 = CliStreamEmitter.without_ndjson()
    assert not emitter2.ndjson


# TEST268: Test RuntimeError variants display correct messages
def test_268_runtime_error_display():
    err = NoHandlerError("cap:missing")
    assert "cap:missing" in str(err)

    err2 = MissingArgumentError("model")
    assert "model" in str(err2)

    err3 = UnknownSubcommandError("badcmd")
    assert "badcmd" in str(err3)

    err4 = ManifestError("parse failed")
    assert "parse failed" in str(err4)

    err5 = PeerRequestError("denied")
    assert "denied" in str(err5)

    err6 = PeerResponseError("timeout")
    assert "timeout" in str(err6)


# TEST270: Test registering multiple Op handlers for different caps and finding each independently
def test_270_multiple_handlers():
    class EchoTagOp(Op):
        def __init__(self, tag: bytes):
            self.tag = tag
        async def perform(self, dry, wet):
            req = wet.get_required(WET_KEY_REQUEST)
            _ = req.take_input()
            req.emitter().emit_cbor(self.tag)
        def metadata(self): return OpMetadata.builder("EchoTagOp").build()

    runtime = CartridgeRuntime.with_manifest(_defined_caps(["cap:alpha", "cap:beta", "cap:gamma"]))
    runtime.register_op("cap:alpha", lambda: EchoTagOp(b"a"))
    runtime.register_op("cap:beta", lambda: EchoTagOp(b"b"))
    runtime.register_op("cap:gamma", lambda: EchoTagOp(b"g"))

    emitter = CliStreamEmitter()
    f_alpha = runtime.find_handler("cap:alpha")
    invoke_op(f_alpha, make_test_frames("media:", b""), emitter)

    f_beta = runtime.find_handler("cap:beta")
    invoke_op(f_beta, make_test_frames("media:", b""), emitter)

    f_gamma = runtime.find_handler("cap:gamma")
    invoke_op(f_gamma, make_test_frames("media:", b""), emitter)


# TEST271: Test Op handler replacing an existing registration for the same cap URN
def test_271_handler_replacement():
    result2 = []

    class FirstOp(Op):
        async def perform(self, dry, wet):
            req = wet.get_required(WET_KEY_REQUEST)
            _ = req.take_input()
            req.emitter().emit_cbor(b"first")
        def metadata(self): return OpMetadata.builder("FirstOp").build()

    class SecondOp(Op):
        async def perform(self, dry, wet):
            req = wet.get_required(WET_KEY_REQUEST)
            _ = req.take_input()
            req.emitter().emit_cbor(b"second")
            result2.append(b"second")
        def metadata(self): return OpMetadata.builder("SecondOp").build()

    runtime = CartridgeRuntime(TEST_MANIFEST.encode('utf-8'))
    runtime.register_op_type("cap:test", FirstOp)
    runtime.register_op_type("cap:test", SecondOp)

    factory = runtime.find_handler("cap:test")
    assert factory is not None

    emitter = CliStreamEmitter()
    invoke_op(factory, make_test_frames("media:", b""), emitter)
    assert result2 == [b"second"], "later registration must replace earlier"


# TEST272: Test extract_effective_payload CBOR with multiple arguments selects the correct one
def test_272_extract_effective_payload_multiple_args():
    args = [
        {"media_urn": "media:enc=utf8;other-type", "value": b"wrong"},
        {"media_urn": "media:enc=utf8;model-spec", "value": b"correct"},
    ]
    payload = cbor2.dumps(args)
    cap = create_test_cap('cap:in="media:enc=utf8;model-spec";infer;out="media:void"', "Test", "infer", [])
    result = extract_effective_payload(payload, "application/cbor", cap, False)
    # NEW REGIME: handler receives full CBOR array; matches against in_spec.
    result_arr = cbor2.loads(result)
    assert len(result_arr) == 2
    in_spec = MediaUrn.from_string("media:enc=utf8;model-spec")
    found = None
    for arg in result_arr:
        arg_urn = MediaUrn.from_string(arg["media_urn"])
        if in_spec.is_comparable(arg_urn):
            found = arg["value"]
            break
    assert found == b"correct"


# TEST273: Test extract_effective_payload with binary data in CBOR value (not just text)
def test_273_extract_effective_payload_binary_value():
    binary_data = bytes(range(256))
    args = [{"media_urn": "media:document;ext=pdf", "value": binary_data}]
    payload = cbor2.dumps(args)
    cap = create_test_cap('cap:in="media:document;ext=pdf";process;out=media:void', "Test", "process", [])
    result = extract_effective_payload(payload, "application/cbor", cap, False)
    result_arr = cbor2.loads(result)
    assert result_arr[0]["value"] == binary_data


# =============================================================================
# File-path to bytes conversion tests (TEST336-TEST360)
# =============================================================================

def create_test_manifest(name: str, version: str, description: str, caps: list) -> CapManifest:
    """Helper function to create a CapManifest for tests"""
    from capdag.bifaci.manifest import default_group
    from capdag.cap.definition import Cap
    from capdag.urn.cap_urn import CapUrn

    from capdag.standard.caps import identity_cap

    all_caps = list(caps)
    if not any(cap.urn_string() == CAP_IDENTITY for cap in all_caps):
        all_caps.insert(0, identity_cap())
    return CapManifest(
        name=name,
        version=version, channel="release",
            registry_url=None,
            description=description,
        cap_groups=[default_group(all_caps)],
    )


def _defined_caps(cap_urns: list) -> CapManifest:
    """A manifest whose caps besides identity are `cap_urns`, each taking its
    `in=` and declaring its `out=` as one required value (no output when
    `out=` is void)."""
    from capdag.cap.definition import Cap, CapArg, CapOutput, StdinSource
    from capdag.urn.cap_urn import CapUrn
    from capdag.urn.media_urn import MediaUrn

    void = MediaUrn.from_string("media:void")
    caps = []
    for i, cap_urn in enumerate(cap_urns):
        urn = CapUrn.from_string(cap_urn)
        cap = Cap(urn, f"Defined {i}", [f"defined-{i}"])
        if not MediaUrn.from_string(str(urn.in_spec())).is_equivalent(void):
            cap.add_arg(CapArg(str(urn.in_spec()), "input", True, [StdinSource(str(urn.in_spec()))]))
        if not MediaUrn.from_string(str(urn.out_spec())).is_equivalent(void):
            cap.add_output(CapOutput(str(urn.out_spec()), "output", "What it makes"))
        caps.append(cap)
    return create_test_manifest("Defined", "1.0.0", "Test", caps)


# TEST336: Single file-path arg with stdin source reads file and passes bytes to handler
def test_336_file_path_reads_file_passes_bytes(tmp_path):
    from capdag.cap.definition import CapArg, StdinSource, PositionSource
    from capdag.bifaci.frame import compute_checksum

    test_file = tmp_path / "test336_input.pdf"
    test_file.write_bytes(b"PDF binary content 336")

    cap = create_test_cap(
        'cap:in="media:document;ext=pdf";process;out=media:void',
        "Process PDF",
        "process",
        [CapArg(
            media_urn="media:enc=utf8;file-path", name="input",
            required=True,
            sources=[
                StdinSource("media:document;ext=pdf"),
                PositionSource(0),
            ]
        )]
    )

    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [cap])
    runtime = CartridgeRuntime.with_manifest(manifest)

    received_payload = []

    class CollectBytesOp(Op):
        async def perform(self, dry, wet):
            req = wet.get_required(WET_KEY_REQUEST)
            received_payload.append(collect_input_bytes(req.take_input()))
        def metadata(self): return OpMetadata.builder("CollectBytesOp").build()

    runtime.register_op('cap:in="media:document;ext=pdf";process;out=media:void', CollectBytesOp)

    # Simulate CLI invocation through the full runtime CLI flow.
    cli_args = [str(test_file)]
    cap = runtime.find_cap_by_alias(runtime.manifest, 'process')
    assert cap is not None, "Process cap not found in manifest"
    payloads = cli_extract_all_iterations(runtime, cap, cli_args)
    assert len(payloads) == 1, "scalar file-path must produce a single iteration"

    # Build frame queue like dispatch_cli_payload does.
    request_id = MessageId(0)
    frames = queue.Queue()
    arr = cbor2.loads(payloads[0])
    for i, arg in enumerate(arr):
        stream_id = f"arg-{i}"
        frames.put(Frame.stream_start(request_id, stream_id, arg["media_urn"]))
        encoded = cbor2.dumps(arg["value"])
        frames.put(Frame.chunk(request_id, stream_id, 0, encoded, 0, compute_checksum(encoded)))
        frames.put(Frame.stream_end(request_id, stream_id, 1))
    frames.put(Frame.end(request_id, None))
    frames.put(None)

    factory = runtime.find_handler(cap.urn_string())
    emitter = CliStreamEmitter()
    invoke_op(factory, frames, emitter)

    # Verify handler received file bytes, not file path
    assert received_payload[0] == b"PDF binary content 336", "Handler should receive file bytes"


# TEST337: file-path arg without stdin source passes path as string (no conversion)
def test_337_file_path_without_stdin_passes_string(tmp_path):
    from capdag.cap.definition import CapArg, PositionSource

    test_file = tmp_path / "test337_input.txt"
    test_file.write_bytes(b"content")

    cap = create_test_cap(
        'cap:in=media:void;test;out=media:void',
        "Test",
        "test",
        [CapArg(
            media_urn="media:enc=utf8;file-path", name="arg1",
            required=True,
            sources=[PositionSource(0)]  # NO stdin source!
        )]
    )

    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [cap])
    runtime = CartridgeRuntime.with_manifest(manifest)

    cli_args = [str(test_file)]
    # No stdin source → no file-path conversion → arg value stays as raw path bytes.
    result, _ = runtime._extract_arg_value(cap.args[0], cli_args, None)
    value_str = result.decode('utf-8')
    assert "test337_input.txt" in value_str, "Should receive file path string when no stdin source"


# TEST338: file-path arg reads file via --file CLI flag
def test_338_file_path_via_cli_flag(tmp_path):
    from capdag.cap.definition import CapArg, StdinSource, CliFlagSource

    test_file = tmp_path / "test338.pdf"
    test_file.write_bytes(b"PDF via flag 338")

    cap = create_test_cap(
        'cap:in="media:document;ext=pdf";process;out=media:void',
        "Process",
        "process",
        [CapArg(
            media_urn="media:enc=utf8;file-path", name="input",
            required=True,
            sources=[
                StdinSource("media:document;ext=pdf"),
                CliFlagSource("--file"),
            ]
        )]
    )

    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [cap])
    runtime = CartridgeRuntime.with_manifest(manifest)

    cli_args = ["--file", str(test_file)]
    result = cli_extract_value(runtime, cap, cli_args)
    assert result == b"PDF via flag 338", "Should read file from --file flag"


# TEST339: file-path-array reads multiple files with glob pattern
def test_339_file_path_array_glob_expansion(tmp_path):
    from capdag.cap.definition import CapArg, StdinSource, PositionSource

    test_dir = tmp_path / "test339"
    test_dir.mkdir()

    file1 = test_dir / "doc1.txt"
    file2 = test_dir / "doc2.txt"
    file1.write_bytes(b"content1")
    file2.write_bytes(b"content2")

    cap = create_test_cap(
        'cap:in=media:;batch;out=media:void',
        "Batch",
        "batch",
        [CapArg(
            media_urn="media:enc=utf8;file-path", name="input",
            required=True,
            is_sequence=True,
            sources=[
                StdinSource("media:"),
                PositionSource(0),
            ]
        )]
    )

    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [cap])
    runtime = CartridgeRuntime.with_manifest(manifest)

    # CLI: bare glob pattern for sequence-declared file-path arg.
    pattern = f"{test_dir}/*.txt"
    cli_args = [pattern]
    result = cli_extract_value(runtime, cap, cli_args)
    # Sequence args produce a list of file bytes.
    assert isinstance(result, list)
    assert len(result) == 2
    assert sorted(result) == [b"content1", b"content2"]


# TEST340: File not found error provides clear message
def test_340_file_not_found_clear_error():
    from capdag.cap.definition import CapArg, StdinSource, PositionSource

    cap = create_test_cap(
        'cap:in="media:document;ext=pdf";test;out=media:void',
        "Test",
        "test",
        [CapArg(
            media_urn="media:enc=utf8;file-path", name="input",
            required=True,
            sources=[
                StdinSource("media:document;ext=pdf"),
                PositionSource(0),
            ]
        )]
    )

    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [cap])
    runtime = CartridgeRuntime.with_manifest(manifest)

    cli_args = ["/nonexistent/file.pdf"]
    from capdag.bifaci.cartridge_runtime import RuntimeError as _Rt
    with pytest.raises(_Rt) as exc_info:
        cli_extract_value(runtime, cap, cli_args)
    err_msg = str(exc_info.value)
    assert "/nonexistent/file.pdf" in err_msg, "Error should mention file path"
    assert "File not found" in err_msg, f"Error should be clear; got: {err_msg}"


# TEST341: stdin takes precedence over file-path in source order
def test_341_stdin_precedence_over_file_path(tmp_path):
    from capdag.cap.definition import CapArg, StdinSource, PositionSource

    test_file = tmp_path / "test341_input.txt"
    test_file.write_bytes(b"file content")

    # Stdin source comes BEFORE position source
    cap = create_test_cap(
        'cap:in=media:;test;out=media:void',
        "Test",
        "test",
        [CapArg(
            media_urn="media:enc=utf8;file-path", name="input",
            required=True,
            sources=[
                StdinSource("media:"),  # First
                PositionSource(0),            # Second
            ]
        )]
    )

    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [cap])
    runtime = CartridgeRuntime.with_manifest(manifest)

    cli_args = [str(test_file)]
    stdin_data = b"stdin content 341"
    # Stdin source comes first → its data is selected (no file conversion needed).
    result, came_from_stdin = runtime._extract_arg_value(cap.args[0], cli_args, stdin_data)
    assert came_from_stdin is True
    assert result == b"stdin content 341", "stdin source should take precedence"


# TEST342: file-path with position 0 reads first positional arg as file
def test_342_file_path_position_zero_reads_first_arg(tmp_path):
    from capdag.cap.definition import CapArg, StdinSource, PositionSource

    test_file = tmp_path / "test342.dat"
    test_file.write_bytes(b"binary data 342")

    cap = create_test_cap(
        'cap:in=media:;test;out=media:void',
        "Test",
        "test",
        [CapArg(
            media_urn="media:enc=utf8;file-path", name="input",
            required=True,
            sources=[
                StdinSource("media:"),
                PositionSource(0),
            ]
        )]
    )

    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [cap])
    runtime = CartridgeRuntime.with_manifest(manifest)

    cli_args = [str(test_file)]
    result = cli_extract_value(runtime, cap, cli_args)
    assert result == b"binary data 342", "Should read file at position 0"


# TEST343: Non-file-path args are not affected by file reading
def test_343_non_file_path_args_unaffected():
    from capdag.cap.definition import CapArg, StdinSource, PositionSource

    # Arg with different media type should NOT trigger file reading
    cap = create_test_cap(
        'cap:in="media:enc=utf8;model-spec";test;out=media:void',
        "Test",
        "test",
        [CapArg(
            media_urn="media:enc=utf8;model-spec", name="input",  # NOT file-path
            required=True,
            sources=[
                StdinSource("media:enc=utf8;model-spec"),
                PositionSource(0),
            ]
        )]
    )

    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [cap])
    runtime = CartridgeRuntime.with_manifest(manifest)

    cli_args = ["mlx-community/Llama-3.2-3B-Instruct-4bit"]
    # Non-file-path arg → no conversion; raw cli string returned as bytes.
    result, _ = runtime._extract_arg_value(cap.args[0], cli_args, None)
    assert result.decode('utf-8') == "mlx-community/Llama-3.2-3B-Instruct-4bit"


# TEST6586: A scalar file-path arg receiving a nonexistent path fails hard
# with a clear error that names the path. The runtime refuses to silently
# swallow user mistakes like typos or wrong directories.
def test_6586_file_path_array_invalid_json_fails():
    from capdag.cap.definition import CapArg, StdinSource, PositionSource

    cap = create_test_cap(
        'cap:in=media:;batch;out=media:void',
        "Test",
        "batch",
        [CapArg(
            media_urn="media:enc=utf8;file-path", name="input",
            required=True,
            sources=[
                StdinSource("media:"),
                PositionSource(0),
            ]
        )]
    )

    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [cap])
    runtime = CartridgeRuntime.with_manifest(manifest)

    cli_args = ["/nonexistent/path/to/nothing"]
    from capdag.bifaci.cartridge_runtime import RuntimeError as _Rt
    with pytest.raises(_Rt) as exc_info:
        cli_extract_value(runtime, cap, cli_args)
    err = str(exc_info.value)
    assert "/nonexistent/path/to/nothing" in err, f"Error should mention the path; got: {err}"
    assert "File not found" in err, f"Error should be clear; got: {err}"


# TEST6587: file-path-array with literal nonexistent path fails hard
def test_6587_file_path_array_one_file_missing_fails_hard(tmp_path):
    from capdag.cap.definition import CapArg, StdinSource, PositionSource

    missing_path = tmp_path / "test345_missing.txt"

    cap = create_test_cap(
        'cap:in=media:;batch;out=media:void',
        "Test",
        "batch",
        [CapArg(
            media_urn="media:enc=utf8;file-path", name="input",
            required=True,
            sources=[
                StdinSource("media:"),
                PositionSource(0),
            ]
        )]
    )

    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [cap])
    runtime = CartridgeRuntime.with_manifest(manifest)

    cli_args = [str(missing_path)]
    from capdag.bifaci.cartridge_runtime import RuntimeError as _Rt
    with pytest.raises(_Rt) as exc_info:
        cli_extract_value(runtime, cap, cli_args)
    err = str(exc_info.value)
    assert "test345_missing.txt" in err, "Error should mention the missing file"
    assert "File not found" in err, f"Error should be clear; got: {err}"


# TEST346: Large file (1MB) reads successfully
def test_346_large_file_reads_successfully(tmp_path):
    from capdag.cap.definition import CapArg, StdinSource, PositionSource

    test_file = tmp_path / "test346_large.bin"

    # Create 1MB file
    large_data = bytes([42] * 1_000_000)
    test_file.write_bytes(large_data)

    cap = create_test_cap(
        'cap:in=media:;test;out=media:void',
        "Test",
        "test",
        [CapArg(
            media_urn="media:enc=utf8;file-path", name="input",
            required=True,
            sources=[
                StdinSource("media:"),
                PositionSource(0),
            ]
        )]
    )

    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [cap])
    runtime = CartridgeRuntime.with_manifest(manifest)

    cli_args = [str(test_file)]
    result = cli_extract_value(runtime, cap, cli_args)
    assert len(result) == 1_000_000, "Should read entire 1MB file"
    assert result == large_data, "Content should match exactly"


# TEST347: Empty file reads as empty bytes
def test_347_empty_file_reads_as_empty_bytes(tmp_path):
    from capdag.cap.definition import CapArg, StdinSource, PositionSource

    test_file = tmp_path / "test347_empty.txt"
    test_file.write_bytes(b"")

    cap = create_test_cap(
        'cap:in=media:;test;out=media:void',
        "Test",
        "test",
        [CapArg(
            media_urn="media:enc=utf8;file-path", name="input",
            required=True,
            sources=[
                StdinSource("media:"),
                PositionSource(0),
            ]
        )]
    )

    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [cap])
    runtime = CartridgeRuntime.with_manifest(manifest)

    cli_args = [str(test_file)]
    result = cli_extract_value(runtime, cap, cli_args)
    assert result == b"", "Empty file should produce empty bytes"


# TEST348: file-path conversion respects source order
def test_348_file_path_conversion_respects_source_order(tmp_path):
    from capdag.cap.definition import CapArg, StdinSource, PositionSource

    test_file = tmp_path / "test348.txt"
    test_file.write_bytes(b"file content 348")

    # Position source BEFORE stdin source
    cap = create_test_cap(
        'cap:in=media:;test;out=media:void',
        "Test",
        "test",
        [CapArg(
            media_urn="media:enc=utf8;file-path", name="input",
            required=True,
            sources=[
                PositionSource(0),            # First
                StdinSource("media:"),  # Second
            ]
        )]
    )

    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [cap])
    runtime = CartridgeRuntime.with_manifest(manifest)

    cli_args = [str(test_file)]
    stdin_data = b"stdin content 348"
    # Position source comes first → path is selected and the file is read.
    result = cli_extract_value(runtime, cap, cli_args, stdin_data=stdin_data)
    assert result == b"file content 348", "Position source tried first, file read"


# TEST349: file-path arg with multiple sources tries all in order
def test_349_file_path_multiple_sources_fallback(tmp_path):
    from capdag.cap.definition import CapArg, StdinSource, CliFlagSource

    test_file = tmp_path / "test349.txt"
    test_file.write_bytes(b"content 349")

    # A flag and a position on one argument is refused by RULE7, so the
    # order is shown over the two an argument may hold together.
    cap = create_test_cap(
        'cap:in=media:;test;out=media:void',
        "Test",
        "test",
        [CapArg(
            media_urn="media:enc=utf8;file-path", name="input",
            required=True,
            sources=[
                CliFlagSource("--file"),  # First (not provided)
                StdinSource("media:"),    # Second (provided)
            ]
        )]
    )

    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [cap])
    runtime = CartridgeRuntime.with_manifest(manifest)

    # No --file flag: the first source yields nothing and the second is used.
    value, from_stdin = runtime._extract_arg_value(cap.args[0], [], b"piped 349")
    assert value == b"piped 349"
    assert from_stdin, "the value is reported as coming from stdin"

    # The flag given: the first source wins, stdin is not taken, and the path
    # it names is read as the file's bytes.
    cli_args = ["--file", str(test_file)]
    value, from_stdin = runtime._extract_arg_value(cap.args[0], cli_args, b"piped 349")
    assert value == str(test_file).encode()
    assert not from_stdin
    assert cli_extract_value(runtime, cap, cli_args) == b"content 349", "the flag's path is read as the file"

# TEST350: Integration test - full CLI mode invocation with file-path
def test_350_full_cli_mode_with_file_path_integration(tmp_path):
    from capdag.cap.definition import CapArg, StdinSource, PositionSource
    from capdag.bifaci.frame import compute_checksum

    test_file = tmp_path / "test350_input.pdf"
    test_content = b"PDF file content for integration test"
    test_file.write_bytes(test_content)

    cap = create_test_cap(
        'cap:in="media:document;ext=pdf";process;out="media:enc=utf8;result"',
        "Process PDF",
        "process",
        [CapArg(
            media_urn="media:enc=utf8;file-path", name="input",
            required=True,
            sources=[
                StdinSource("media:document;ext=pdf"),
                PositionSource(0),
            ]
        )]
    )

    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [cap])
    runtime = CartridgeRuntime.with_manifest(manifest)

    received_payload = []

    class CollectBytesOp(Op):
        async def perform(self, dry, wet):
            req = wet.get_required(WET_KEY_REQUEST)
            received_payload.append(collect_input_bytes(req.take_input()))
        def metadata(self): return OpMetadata.builder("CollectBytesOp").build()

    runtime.register_op(
        'cap:in="media:document;ext=pdf";process;out="media:enc=utf8;result"',
        CollectBytesOp,
    )

    # Simulate full CLI invocation through the new flow.
    cli_args = [str(test_file)]
    cap = runtime.find_cap_by_alias(runtime.manifest, 'process')
    assert cap is not None, "Process cap not found in manifest"
    payloads = cli_extract_all_iterations(runtime, cap, cli_args)
    assert len(payloads) == 1

    request_id = MessageId(0)
    frames = queue.Queue()
    arr = cbor2.loads(payloads[0])
    for i, arg in enumerate(arr):
        stream_id = f"arg-{i}"
        frames.put(Frame.stream_start(request_id, stream_id, arg["media_urn"]))
        encoded = cbor2.dumps(arg["value"])
        frames.put(Frame.chunk(request_id, stream_id, 0, encoded, 0, compute_checksum(encoded)))
        frames.put(Frame.stream_end(request_id, stream_id, 1))
    frames.put(Frame.end(request_id, None))
    frames.put(None)

    factory = runtime.find_handler(cap.urn_string())
    emitter = CliStreamEmitter()
    invoke_op(factory, frames, emitter)

    assert received_payload[0] == test_content, "Handler should receive file bytes, not path"


# TEST6588: file-path arg in CBOR mode with empty Array returns empty.
# CBOR Array (not JSON-encoded) is the multi-input wire form for sequence
# args. Mirrors Rust test351_file_path_array_empty_array.
def test_6588_file_path_array_empty_array():
    from capdag.cap.definition import CapArg, StdinSource

    cap = create_test_cap(
        'cap:in=media:;batch;out=media:void',
        "Test",
        "batch",
        [CapArg(
            media_urn="media:enc=utf8;file-path", name="input",
            required=False,
            is_sequence=True,
            sources=[StdinSource("media:")]
        )]
    )

    # CBOR-mode payload: value is an empty Array.
    args = [{"media_urn": "media:enc=utf8;file-path", "value": []}]
    payload = cbor2.dumps(args)
    result = extract_effective_payload(payload, "application/cbor", cap, False)

    result_arr = cbor2.loads(result)
    assert len(result_arr) == 1
    val = result_arr[0]["value"]
    assert isinstance(val, list)
    assert len(val) == 0


# TEST352: file permission denied error is clear (Unix-specific)
@pytest.mark.skipif(sys.platform == "win32", reason="Unix permissions only")
def test_352_file_permission_denied_clear_error(tmp_path):
    from capdag.cap.definition import CapArg, StdinSource, PositionSource
    import os

    test_file = tmp_path / "test352_noperm.txt"
    test_file.write_bytes(b"content")

    # Remove read permissions
    os.chmod(test_file, 0o000)

    cap = create_test_cap(
        'cap:in=media:;test;out=media:void',
        "Test",
        "test",
        [CapArg(
            media_urn="media:enc=utf8;file-path", name="input",
            required=True,
            sources=[
                StdinSource("media:"),
                PositionSource(0),
            ]
        )]
    )

    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [cap])
    runtime = CartridgeRuntime.with_manifest(manifest)

    cli_args = [str(test_file)]
    from capdag.bifaci.cartridge_runtime import RuntimeError as _Rt
    from tests.file_modes import with_file_modes_enforced
    try:
        # Root reads past a file's mode, so the read runs where the mode binds
        # whoever the suite runs as.
        with pytest.raises(_Rt) as exc_info:
            with_file_modes_enforced(
                lambda: cli_extract_value(runtime, cap, cli_args)
            )
        assert isinstance(exc_info.value.__context__, PermissionError), (
            f"Error should be the read's permission denial: "
            f"{exc_info.value!r} from {exc_info.value.__context__!r}"
        )
        err = str(exc_info.value)
        assert "test352_noperm.txt" in err, "Error should mention the file"
    finally:
        os.chmod(test_file, 0o644)


# TEST353: CBOR payload format matches between CLI and CBOR mode
def test_353_cbor_payload_format_consistency():
    from capdag.cap.definition import CapArg, StdinSource, PositionSource

    cap = create_test_cap(
        'cap:in="media:enc=utf8;text";test;out="media:void"',
        "Test",
        "test",
        [CapArg(
            media_urn="media:enc=utf8;text", name="input",
            required=True,
            sources=[
                StdinSource("media:enc=utf8;text"),
                PositionSource(0),
            ]
        )]
    )

    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [cap])
    runtime = CartridgeRuntime.with_manifest(manifest)

    cli_args = ["test value"]
    payload = runtime.build_payload_from_cli(cap, cli_args)
    arr = cbor2.loads(payload)
    assert len(arr) == 1
    assert arr[0]["media_urn"] == "media:enc=utf8;text"
    assert arr[0]["value"] == b"test value"


# TEST354: Glob pattern with no matches fails hard (NO FALLBACK). Silent empty
# results mask real user mistakes (typo'd path, wrong directory), so the runtime
# surfaces them rather than returning an empty array.
def test_354_glob_pattern_no_matches_fails_hard(tmp_path):
    from capdag.cap.definition import CapArg, StdinSource, PositionSource

    cap = create_test_cap(
        'cap:in=media:;batch;out=media:void',
        "Test",
        "batch",
        [CapArg(
            media_urn="media:enc=utf8;file-path", name="input",
            required=True,
            is_sequence=True,
            sources=[
                StdinSource("media:"),
                PositionSource(0),
            ]
        )]
    )

    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [cap])
    runtime = CartridgeRuntime.with_manifest(manifest)

    pattern = f"{tmp_path}/nonexistent_*.xyz"
    cli_args = [pattern]
    from capdag.bifaci.cartridge_runtime import RuntimeError as _Rt
    with pytest.raises(_Rt) as exc_info:
        cli_extract_value(runtime, cap, cli_args)
    err = str(exc_info.value)
    assert "No files matched" in err, f"Error should say no files matched; got: {err}"


# TEST355: Glob pattern skips directories
def test_355_glob_pattern_skips_directories(tmp_path):
    from capdag.cap.definition import CapArg, StdinSource, PositionSource

    test_dir = tmp_path / "test355"
    test_dir.mkdir()

    subdir = test_dir / "subdir"
    subdir.mkdir()

    file1 = test_dir / "file1.txt"
    file1.write_bytes(b"content1")

    cap = create_test_cap(
        'cap:in=media:;batch;out=media:void',
        "Test",
        "batch",
        [CapArg(
            media_urn="media:enc=utf8;file-path", name="input",
            required=True,
            is_sequence=True,
            sources=[
                StdinSource("media:"),
                PositionSource(0),
            ]
        )]
    )

    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [cap])
    runtime = CartridgeRuntime.with_manifest(manifest)

    pattern = f"{test_dir}/*"
    cli_args = [pattern]
    result = cli_extract_value(runtime, cap, cli_args)
    assert isinstance(result, list)
    assert len(result) == 1, "Should only include files, not directories"
    assert result[0] == b"content1"


# TEST356: Multiple glob patterns combined
def test_356_multiple_glob_patterns_combined(tmp_path):
    from capdag.cap.definition import CapArg, StdinSource, PositionSource

    test_dir = tmp_path / "test356"
    test_dir.mkdir()

    file1 = test_dir / "doc.txt"
    file2 = test_dir / "data.json"
    file1.write_bytes(b"text")
    file2.write_bytes(b"json")

    cap = create_test_cap(
        'cap:in=media:;batch;out=media:void',
        "Test",
        "batch",
        [CapArg(
            media_urn="media:enc=utf8;file-path", name="input",
            required=True,
            is_sequence=True,
            sources=[
                StdinSource("media:"),
                PositionSource(0),
            ]
        )]
    )

    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [cap])
    runtime = CartridgeRuntime.with_manifest(manifest)

    # CBOR mode allows arrays of patterns. Mirrors Rust test356.
    pattern1 = f"{test_dir}/*.txt"
    pattern2 = f"{test_dir}/*.json"
    args = [{"media_urn": "media:enc=utf8;file-path", "value": [pattern1, pattern2]}]
    payload = cbor2.dumps(args)
    result = extract_effective_payload(payload, "application/cbor", cap, False)
    result_arr = cbor2.loads(result)
    val = result_arr[0]["value"]
    assert isinstance(val, list)
    assert len(val) == 2
    assert sorted(val) == [b"json", b"text"]


# TEST357: Symlinks are followed when reading files
@pytest.mark.skipif(sys.platform == "win32", reason="Unix symlinks only")
def test_357_symlinks_followed(tmp_path):
    from capdag.cap.definition import CapArg, StdinSource, PositionSource
    import os

    test_dir = tmp_path / "test357"
    test_dir.mkdir()

    real_file = test_dir / "real.txt"
    link_file = test_dir / "link.txt"
    real_file.write_bytes(b"real content")
    os.symlink(real_file, link_file)

    cap = create_test_cap(
        'cap:in=media:;test;out=media:void',
        "Test",
        "test",
        [CapArg(
            media_urn="media:enc=utf8;file-path", name="input",
            required=True,
            sources=[
                StdinSource("media:"),
                PositionSource(0),
            ]
        )]
    )

    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [cap])
    runtime = CartridgeRuntime.with_manifest(manifest)

    cli_args = [str(link_file)]
    result = cli_extract_value(runtime, cap, cli_args)
    assert result == b"real content", "Should follow symlink and read real file"


# TEST358: Binary file with non-UTF8 data reads correctly
def test_358_binary_file_non_utf8(tmp_path):
    from capdag.cap.definition import CapArg, StdinSource, PositionSource

    test_file = tmp_path / "test358.bin"

    # Binary data that's not valid UTF-8
    binary_data = bytes([0xFF, 0xFE, 0x00, 0x01, 0x80, 0x7F, 0xAB, 0xCD])
    test_file.write_bytes(binary_data)

    cap = create_test_cap(
        'cap:in=media:;test;out=media:void',
        "Test",
        "test",
        [CapArg(
            media_urn="media:enc=utf8;file-path", name="input",
            required=True,
            sources=[
                StdinSource("media:"),
                PositionSource(0),
            ]
        )]
    )

    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [cap])
    runtime = CartridgeRuntime.with_manifest(manifest)

    cli_args = [str(test_file)]
    result = cli_extract_value(runtime, cap, cli_args)
    assert result == binary_data, "Binary data should read correctly"


# TEST359: Invalid glob pattern fails with clear error
def test_359_invalid_glob_pattern_fails():
    from capdag.cap.definition import CapArg, StdinSource, PositionSource

    cap = create_test_cap(
        'cap:in=media:;batch;out=media:void',
        "Test",
        "batch",
        [CapArg(
            media_urn="media:enc=utf8;file-path", name="input",
            required=True,
            is_sequence=True,
            sources=[
                StdinSource("media:"),
                PositionSource(0),
            ]
        )]
    )

    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [cap])
    runtime = CartridgeRuntime.with_manifest(manifest)

    # Invalid glob pattern (unclosed bracket) sent in CBOR mode.
    args = [{"media_urn": "media:enc=utf8;file-path", "value": "[invalid"}]
    payload = cbor2.dumps(args)

    from capdag.bifaci.cartridge_runtime import RuntimeError as _Rt
    with pytest.raises(_Rt) as exc_info:
        extract_effective_payload(payload, "application/cbor", cap, False)
    err = str(exc_info.value)
    assert "Invalid glob pattern" in err, "Error should mention invalid glob"


# TEST360: Extract effective payload handles file-path data correctly
def test_360_extract_effective_payload_with_file_data(tmp_path):
    from capdag.cap.definition import CapArg, StdinSource, PositionSource

    test_file = tmp_path / "test360.pdf"
    pdf_content = b"PDF content for extraction test"
    test_file.write_bytes(pdf_content)

    cap = create_test_cap(
        'cap:in="media:document;ext=pdf";process;out=media:void',
        "Process",
        "process",
        [CapArg(
            media_urn="media:enc=utf8;file-path", name="input",
            required=True,
            sources=[
                StdinSource("media:document;ext=pdf"),
                PositionSource(0),
            ]
        )]
    )

    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [cap])
    runtime = CartridgeRuntime.with_manifest(manifest)

    cli_args = [str(test_file)]
    # The full CLI flow (build_payload_from_cli + extract_effective_payload)
    # delivers a CBOR args array with the file bytes inlined into the matching
    # arg's value.
    payload = runtime.build_payload_from_cli(cap, cli_args)
    effective = extract_effective_payload(payload, "application/cbor", cap, True)
    arr = cbor2.loads(effective)
    assert len(arr) == 1
    assert arr[0]["value"] == pdf_content


# TEST361: CLI mode with file path - pass file path as command-line argument
def test_361_cli_mode_file_path(tmp_path):
    from capdag.cap.definition import CapArg, StdinSource, PositionSource

    test_file = tmp_path / "test361.pdf"
    pdf_content = b"PDF content for CLI file path test"
    test_file.write_bytes(pdf_content)

    cap = create_test_cap(
        'cap:in="media:document;ext=pdf";process;out=media:void',
        "Process",
        "process",
        [CapArg(
            media_urn="media:enc=utf8;file-path", name="input",
            required=True,
            sources=[
                StdinSource("media:document;ext=pdf"),
                PositionSource(0),
            ]
        )]
    )

    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [cap])
    runtime = CartridgeRuntime.with_manifest(manifest)

    # CLI mode: pass file path as positional argument; runtime reads the file
    # in extract_effective_payload and relabels media_urn to the stdin source.
    cli_args = [str(test_file)]
    cap = runtime.find_cap_by_alias(runtime.manifest, cap.primary_alias())
    payload = runtime.build_payload_from_cli(cap, cli_args)
    effective = extract_effective_payload(payload, "application/cbor", cap, True)
    arr = cbor2.loads(effective)
    assert len(arr) == 1
    assert arr[0]["media_urn"] == "media:document;ext=pdf"
    assert arr[0]["value"] == pdf_content


# TEST362: CLI mode with binary piped in - pipe binary data via stdin This test simulates real-world conditions: - Pure binary data piped to stdin (NOT CBOR) - CLI mode detected (command arg present) - Cap accepts stdin source - Binary is chunked on-the-fly and accumulated - Handler receives complete CBOR payload
def test_362_cli_mode_piped_binary():
    from capdag.cap.definition import CapArg, StdinSource
    import io

    # Simulate large binary being piped (1MB PDF)
    pdf_content = bytes([0xAB] * 1_000_000)

    # Create cap that accepts stdin
    cap = create_test_cap(
        'cap:in="media:document;ext=pdf";process;out=media:void',
        "Process",
        "process",
        [CapArg(
            media_urn="media:document;ext=pdf", name="input",
            required=True,
            sources=[
                StdinSource("media:document;ext=pdf"),
            ]
        )]
    )

    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [cap])
    runtime = CartridgeRuntime.with_manifest(manifest)

    # Mock stdin with BytesIO (simulates piped binary)
    mock_stdin = io.BytesIO(pdf_content)

    # Build payload from streaming reader (what CLI piped mode does)
    from capdag.bifaci.frame import DEFAULT_MAX_CHUNK
    payload = runtime._build_payload_from_streaming_reader(cap, mock_stdin, DEFAULT_MAX_CHUNK)

    # Verify payload is CBOR array with correct structure
    cbor_val = cbor2.loads(payload)
    assert isinstance(cbor_val, list), "Expected CBOR array"
    assert len(cbor_val) == 1, "CBOR array should have one argument"

    arg_map = cbor_val[0]
    assert isinstance(arg_map, dict), "Expected Map in CBOR array"

    media_urn = arg_map.get("media_urn")
    value = arg_map.get("value")

    assert media_urn == "media:document;ext=pdf", "Media URN should match cap in_spec"
    assert value == pdf_content, "Binary content should be preserved exactly"


# TEST363: CBOR mode with chunked content - send file content streaming as chunks
def test_363_cbor_mode_chunked_content():
    from capdag.cap.definition import CapArg, StdinSource

    pdf_content = bytes([0xAA] * 10000)  # 10KB of data
    received_data = []

    class StreamingOp(Op):
        async def perform(self, dry, wet):
            req = wet.get_required(WET_KEY_REQUEST)
            input_pkg = req.take_input()
            stream = input_pkg.recv()
            cbor_val = stream.recv_data() if stream is not None else None
            if isinstance(cbor_val, list) and len(cbor_val) > 0:
                arg_map = cbor_val[0]
                if isinstance(arg_map, dict) and "value" in arg_map:
                    received_data.append(arg_map["value"])
        def metadata(self): return OpMetadata.builder("StreamingOp").build()

    cap = create_test_cap(
        'cap:in="media:document;ext=pdf";process;out=media:void',
        "Process",
        "process",
        [CapArg(
            media_urn="media:document;ext=pdf", name="input",
            required=True,
            sources=[
                StdinSource("media:document;ext=pdf"),
            ]
        )]
    )

    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [cap])
    runtime = CartridgeRuntime.with_manifest(manifest)
    runtime.register_op(cap.urn_string(), StreamingOp)

    # Build CBOR payload
    from capdag.cap.caller import CapArgumentValue
    args = [CapArgumentValue(media_urn="media:document;ext=pdf", value=pdf_content)]
    payload_bytes = cbor2.dumps([
        {
            "media_urn": arg.media_urn,
            "value": arg.value,
        }
        for arg in args
    ])

    from capdag.bifaci.frame import compute_checksum
    factory = runtime.find_handler(cap.urn_string())
    assert factory is not None, "Handler not found"

    emitter = CliStreamEmitter()
    frames = queue.Queue()
    max_chunk = 262144
    request_id = MessageId(0)
    stream_id = "test-stream"

    # Send STREAM_START
    frames.put(Frame.stream_start(request_id, stream_id, "media:"))

    # Send CHUNK frames (raw payload bytes, not CBOR-re-encoded)
    offset = 0
    seq = 0
    while offset < len(payload_bytes):
        chunk_size = min(len(payload_bytes) - offset, max_chunk)
        chunk = payload_bytes[offset:offset + chunk_size]
        frames.put(Frame.chunk(request_id, stream_id, seq, chunk, seq, compute_checksum(chunk)))
        offset += chunk_size
        seq += 1

    # Send STREAM_END and END
    frames.put(Frame.stream_end(request_id, stream_id, seq))
    frames.put(Frame.end(request_id, None))
    frames.put(None)

    invoke_op(factory, frames, emitter)

    assert len(received_data) == 1, "Should receive data"
    assert received_data[0] == pdf_content, "Handler should receive chunked content"


# TEST364: CBOR mode with file path - send file path in CBOR arguments (auto-conversion)
def test_364_cbor_mode_file_path(tmp_path):
    test_file = tmp_path / "test364.pdf"
    pdf_content = b"PDF content for CBOR file path test"
    test_file.write_bytes(pdf_content)

    # Build CBOR arguments with file-path URN
    from capdag.cap.caller import CapArgumentValue
    args = [CapArgumentValue(
        media_urn="media:enc=utf8;file-path",
        value=str(test_file).encode('utf-8'),
    )]
    payload = cbor2.dumps([
        {
            "media_urn": arg.media_urn,
            "value": arg.value,
        }
        for arg in args
    ])

    # Verify the CBOR structure is correct
    decoded = cbor2.loads(payload)
    assert isinstance(decoded, list), "Expected CBOR array"
    assert len(decoded) == 1, "Expected 1 argument"

    arg_map = decoded[0]
    assert isinstance(arg_map, dict), "Expected map"

    media_urn = arg_map.get("media_urn")
    value = arg_map.get("value")

    assert media_urn == "media:enc=utf8;file-path", "Expected media:file-path URN"
    assert value == str(test_file).encode('utf-8'), "Expected file path as value"


# TEST395: Small payload (< max_chunk) produces correct CBOR arguments
def test_395_build_payload_small():
    cap = create_test_cap(
        'cap:in=media:;process;out=media:void',
        "Process",
        "process",
        [],
    )

    # The cap is given to the payload builder; the runtime is any valid one.
    runtime = CartridgeRuntime.with_manifest_json(VALID_MANIFEST)

    data = b"small payload"
    reader = io.BytesIO(data)

    from capdag.bifaci.frame import DEFAULT_MAX_CHUNK
    payload = runtime._build_payload_from_streaming_reader(cap, reader, DEFAULT_MAX_CHUNK)

    # Verify CBOR structure
    cbor_val = cbor2.loads(payload)
    assert isinstance(cbor_val, list), f"Expected list, got: {type(cbor_val)}"
    assert len(cbor_val) == 1, f"Should have one argument, got: {len(cbor_val)}"

    arg_map = cbor_val[0]
    assert isinstance(arg_map, dict), f"Expected dict, got: {type(arg_map)}"
    assert "value" in arg_map, "Argument should have 'value' field"

    value_bytes = arg_map["value"]
    assert isinstance(value_bytes, bytes), f"Expected bytes, got: {type(value_bytes)}"
    assert value_bytes == data, f"Payload bytes should match, expected: {data}, got: {value_bytes}"


# TEST396: Large payload (> max_chunk) accumulates across chunks correctly
def test_396_build_payload_large():
    cap = create_test_cap(
        'cap:in=media:;process;out=media:void',
        "Process",
        "process",
        [],
    )

    # The cap is given to the payload builder; the runtime is any valid one.
    runtime = CartridgeRuntime.with_manifest_json(VALID_MANIFEST)

    # Use small max_chunk to force multi-chunk
    data = bytes(i % 256 for i in range(1000))
    reader = io.BytesIO(data)

    payload = runtime._build_payload_from_streaming_reader(cap, reader, 100)

    cbor_val = cbor2.loads(payload)
    arr = cbor_val
    arg_map = arr[0]
    value_bytes = arg_map["value"]

    assert len(value_bytes) == 1000, f"All bytes should be accumulated, expected: 1000, got: {len(value_bytes)}"
    assert value_bytes == data, "Data should match exactly"


# TEST397: Empty reader produces valid empty CBOR arguments
def test_397_build_payload_empty():
    cap = create_test_cap(
        'cap:in=media:;process;out=media:void',
        "Process",
        "process",
        [],
    )

    # The cap is given to the payload builder; the runtime is any valid one.
    runtime = CartridgeRuntime.with_manifest_json(VALID_MANIFEST)

    reader = io.BytesIO(b"")

    from capdag.bifaci.frame import DEFAULT_MAX_CHUNK
    payload = runtime._build_payload_from_streaming_reader(cap, reader, DEFAULT_MAX_CHUNK)

    cbor_val = cbor2.loads(payload)
    arr = cbor_val
    arg_map = arr[0]
    value_bytes = arg_map["value"]

    assert len(value_bytes) == 0, f"Empty reader should produce empty bytes, got: {len(value_bytes)} bytes"


# ErrorReader that simulates an IO error
class ErrorReader:
    def read(self, size=-1):
        raise IOError("simulated read error")


# TEST398: IO error from reader propagates as RuntimeError::Io
def test_398_build_payload_io_error():
    cap = create_test_cap(
        'cap:in=media:;process;out=media:void',
        "Process",
        "process",
        [],
    )

    # The cap is given to the payload builder; the runtime is any valid one.
    runtime = CartridgeRuntime.with_manifest_json(VALID_MANIFEST)

    reader = ErrorReader()

    from capdag.bifaci.frame import DEFAULT_MAX_CHUNK
    with pytest.raises(IOError) as exc_info:
        runtime._build_payload_from_streaming_reader(cap, reader, DEFAULT_MAX_CHUNK)

    assert "simulated read error" in str(exc_info.value), f"Expected 'simulated read error', got: {exc_info.value}"


# TEST478: CartridgeRuntime auto-registers identity and discard handlers on construction
def test_478_auto_registers_identity_and_discard_handlers():
    runtime = CartridgeRuntime.with_manifest_json(VALID_MANIFEST)

    assert runtime.find_handler(CAP_IDENTITY) is not None
    assert runtime.find_handler(CAP_DISCARD) is not None
    assert runtime.find_handler('cap:in=media:void;nonexistent;out=media:void') is None


# TEST479: Custom identity Op overrides auto-registered default
def test_479_custom_identity_overrides_default():
    class FailOp(Op):
        async def perform(self, dry, wet):
            raise ExecutionFailedError("custom identity")
        def metadata(self): return OpMetadata.builder("FailOp").build()

    runtime = CartridgeRuntime.with_manifest_json(VALID_MANIFEST)

    # Auto-registered identity handler must exist
    assert runtime.find_handler(CAP_IDENTITY) is not None, "Auto-registered identity must exist"

    # Count handlers before override
    handlers_before = len(runtime.handlers)

    # Override identity with a custom Op
    runtime.register_op_type(CAP_IDENTITY, FailOp)

    # Handler count must not change (an equivalent registration replaces, doesn't add)
    assert len(runtime.handlers) == handlers_before, \
        "Replacing identity must not increase handler count"

    # Custom Op must be invoked (not the default)
    factory = runtime.find_handler(CAP_IDENTITY)
    assert factory is not None
    frames = make_test_frames("media:", b"test")
    emitter = CliStreamEmitter()
    with pytest.raises(Exception) as exc_info:
        invoke_op(factory, frames, emitter)
    assert "custom identity" in str(exc_info.value), \
        f"Custom identity Op must be called: {exc_info.value}"


# TEST6757: Of handlers that rank alike for a request, the first registered serves, in
# every runtime; an equivalent registration replaces, and an unparsable one is refused
def test_6757_handler_ties_go_to_first_registered():
    from capdag.urn.cap_urn import CapUrn, CapUrnError as CapUrnParseError

    class NoopOp(Op):
        async def perform(self, dry, wet):
            return None
        def metadata(self): return OpMetadata.builder("NoopOp").build()

    x = CapUrn.from_string("cap:op;x=a").to_string()
    y = CapUrn.from_string("cap:op;y=b").to_string()

    for first, second in [(x, y), (y, x)]:
        for _ in range(64):
            runtime = CartridgeRuntime.with_manifest(_defined_caps([first, second]))
            runtime.register_op_type(first, NoopOp)
            runtime.register_op_type(second, NoopOp)
            found = runtime.find_handler_with_pattern("cap:op")
            assert found is not None, "both handlers serve cap:op"
            assert found[1] == first, "the first registered of two alike handlers must serve"

    runtime = CartridgeRuntime.with_manifest_json(VALID_MANIFEST)
    before = len(runtime.handlers)
    runtime.register_op_type("cap:op;x=a", NoopOp)
    runtime.register_op_type("cap:x=a;op", NoopOp)
    assert len(runtime.handlers) == before + 1, "two spellings of one cap must be one entry"

    with pytest.raises(CapUrnError):
        runtime.register_op_type("cap:op;x=", NoopOp)

    with pytest.raises(CapUrnParseError):
        runtime.find_handler_with_pattern("op;x=a")


# =============================================================================
# Mock frame writer for OutputStream/emitter tests
# =============================================================================

class MockFrameWriter:
    """Mock FrameWriter that captures frames in a list."""
    def __init__(self):
        self.frames = []
        self.limits = None

    def write(self, frame):
        self.frames.append(frame)

    def set_limits(self, limits):
        self.limits = limits


def make_mock_emitter(media_urn="media:test"):
    """Create a ThreadSafeEmitter backed by a MockFrameWriter for testing."""
    mock_writer = MockFrameWriter()
    sync_writer = SyncFrameWriter(mock_writer)
    request_id = MessageId.new_uuid()
    emitter = ThreadSafeEmitter(
        writer=sync_writer,
        request_id=request_id,
        stream_id="s1",
        media_urn=media_urn,
        routing_id=None,
        max_chunk=DEFAULT_MAX_CHUNK,
    )
    return emitter, mock_writer


def make_input_stream(media_urn: str, items, stream_meta=None, unbounded=False):
    """Build an InputStream directly over a pre-populated queue (bypassing
    the wire demux) for unit-testing InputStream/InputPackage in isolation.
    Each item is either an Exception (propagated as an error) or a raw
    value, auto-wrapped as `(value, None)` to match the live `(value, meta)`
    recv() contract."""
    q = queue.Queue()
    for item in items:
        q.put(item if isinstance(item, Exception) else (item, None))
    q.put(None)
    return InputStream(media_urn, stream_meta, q, unbounded=unbounded)


def make_input_package(streams):
    q = queue.Queue()
    for stream in streams:
        q.put(stream)
    q.put(None)
    return InputPackage(q)


# TEST529: InputStream recv yields chunks in order
def test_529_input_stream_recv_order():
    stream = make_input_stream("media:test", [b"chunk1", b"chunk2", b"chunk3"])

    collected = []
    while True:
        item = stream.recv_data()
        if item is None:
            break
        collected.append(item)

    assert collected == [b"chunk1", b"chunk2", b"chunk3"]


# TEST530: InputStream::collect_bytes concatenates byte chunks
def test_530_input_stream_collect_bytes():
    stream = make_input_stream("media:", [b"hello", b" ", b"world"])
    assert stream.collect_bytes() == b"hello world"


# TEST531: InputStream::collect_bytes handles text chunks
def test_531_input_stream_collect_bytes_text():
    stream = make_input_stream("media:text", ["hello", " world"])
    assert stream.collect_bytes() == b"hello world"


# TEST532: InputStream empty stream produces empty bytes
def test_532_input_stream_empty():
    stream = make_input_stream("media:void", [])
    assert stream.collect_bytes() == b""


# TEST533: InputStream propagates errors
def test_533_input_stream_error_propagation():
    stream = make_input_stream("media:test", [b"data", CartridgeRuntimeError("test error")])
    with pytest.raises(CartridgeRuntimeError) as exc_info:
        stream.collect_bytes()
    assert str(exc_info.value) == "test error"


# TEST534: InputStream::media_urn returns correct URN
def test_534_input_stream_media_urn():
    stream = make_input_stream("media:ext=png;image", [b"data"])
    assert stream.media_urn() == "media:ext=png;image"


# TEST535: InputPackage recv yields streams
def test_535_input_package_iteration():
    package = make_input_package(
        [
            make_input_stream("media:stream0", [b"stream0"]),
            make_input_stream("media:stream1", [b"stream1"]),
            make_input_stream("media:stream2", [b"stream2"]),
        ]
    )

    streams = []
    while True:
        item = package.recv()
        if item is None:
            break
        streams.append(item)

    assert len(streams) == 3
    assert [stream.media_urn() for stream in streams] == [
        "media:stream0",
        "media:stream1",
        "media:stream2",
    ]


# TEST536: InputPackage::collect_all_bytes aggregates all streams
def test_536_input_package_collect_all_bytes():
    package = make_input_package(
        [
            make_input_stream("media:s1", [b"hello"]),
            make_input_stream("media:s2", [b" world"]),
        ]
    )
    assert package.collect_all_bytes() == b"hello world"


# TEST537: InputPackage empty package produces empty bytes
def test_537_input_package_empty():
    package = make_input_package([])
    assert package.collect_all_bytes() == b""


# TEST538: InputPackage propagates stream errors
def test_538_input_package_error_propagation():
    package = make_input_package(
        [
            make_input_stream("media:good", [b"data"]),
            make_input_stream("media:bad", [CartridgeRuntimeError("stream error")]),
        ]
    )
    with pytest.raises(CartridgeRuntimeError) as exc_info:
        package.collect_all_bytes()
    assert str(exc_info.value) == "stream error"


# =============================================================================
# PeerCall / PeerResponse Tests
# =============================================================================

# TEST539: OutputStream sends STREAM_START on first write
# ── Live-feed transport resolution (13.2 §Reference Media, live family) ──

LIVE_FEED_CAP_URN = 'cap:drain;in="media:feed-frames";out="media:enc=utf8;fmt=json;record"'

#: The live family the test cartridge registers: the synthetic clock's frames,
#: opened by the cartridge as its own family. A device family is never a
#: cartridge's: the host opens it (13.2 §Live feeds).
TEST_FRAMES = "media:live;test-frames"


def _test_frames_family():
    from capdag.bifaci.live_feed import LiveFamilies, MEDIA_FEED_FRAMES, synthetic_open

    families = LiveFamilies()
    families.register(TEST_FRAMES, MEDIA_FEED_FRAMES, synthetic_open)
    return families


def _live_feed_manifest(arg_is_sequence: bool, streams: bool = True, reference: str = TEST_FRAMES):
    from capdag.bifaci.manifest import CapManifest

    return CapManifest.from_dict({
        "name": "FeedCartridge",
        "version": "1.0.0",
        "channel": "release",
        "registry_url": None,
        "description": "Live feed test cartridge",
        "cap_groups": [{
            "name": "default",
            "caps": [
                {"urn": "cap:effect=none", "title": "Identity", "aliases": ["identity"]},
                {
                    "urn": LIVE_FEED_CAP_URN,
                    "title": "Drain",
                    "aliases": ["drain"],
                    "args": [{
                        "media_urn": reference, "name": "input",
                        "required": True,
                        "is_sequence": arg_is_sequence,
                        "streaming": streams,
                        "sources": [{"stdin": "media:feed-frames"}],
                    }],
                },
            ],
        }],
    })


def _live_feed_ctx(arg_is_sequence: bool = True, streams: bool = True):
    from capdag.bifaci.cartridge_runtime import LiveFeedContext
    from capdag.bifaci.live_feed import LiveFamilies, _Counter

    overruns = _Counter()
    handles: list = []
    ctx = LiveFeedContext(
        LIVE_FEED_CAP_URN,
        _live_feed_manifest(arg_is_sequence, streams),
        _test_frames_family(),
        overruns,
        handles,
    )
    return ctx, overruns, handles


def _send_live_reference(raw_queue, rid, selector: str, reference: str = TEST_FRAMES):
    payload = cbor2.dumps(selector)
    raw_queue.put(Frame.stream_start(rid, "ref", reference))
    raw_queue.put(Frame.chunk(rid, "ref", 0, payload, 0, compute_checksum(payload)))
    raw_queue.put(Frame.stream_end(rid, "ref", 1))
    raw_queue.put(Frame.end(rid))


# TEST8128: a live-feed reference resolves through the demux exactly like a
# file path — the handler receives an UNBOUNDED SEQUENCE InputStream labeled
# with the arg's stdin CONTENT urn, delivering the captured items with
# seq/pts_us/capture_ts_us metadata, and the op is none the wiser.
def test_8128_live_feed_reference_resolves_to_unbounded_content_stream():
    from capdag.bifaci.cartridge_runtime import demux_multi_stream

    ctx, _providers, handles = _live_feed_ctx()
    raw_queue = queue.Queue()
    rid = MessageId.new_uuid()
    _send_live_reference(raw_queue, rid, '{"params":{"items":5,"interval_ms":1,"item_bytes":4}}')

    package = demux_multi_stream(raw_queue, live_feed_ctx=ctx)
    stream = package.recv()
    assert not isinstance(stream, Exception), f"resolution must succeed: {stream}"
    assert stream.media_urn() == "media:feed-frames", "labeled with the CONTENT urn"
    assert stream.is_unbounded(), "a live feed makes no length promise (L16)"
    assert stream.stream_meta().get("feed") == "synthetic", \
        "STREAM_START meta carries the provider's format actuals"

    seqs = []
    while True:
        item = stream.recv()
        if item is None:
            break
        assert not isinstance(item, Exception), f"items must deliver cleanly: {item}"
        value, meta = item
        assert isinstance(value, bytes) and len(value) == 4
        assert meta is not None, "every live item carries metadata"
        assert "pts_us" in meta and "capture_ts_us" in meta
        seqs.append(meta["seq"])
    assert seqs == [0, 1, 2, 3, 4], "all items, in capture order"
    assert len(handles) == 1, "the open feed registered its handle"


# TEST7447: a request that opened a live feed says what the feed delivered:
# its handle's tally — the reference, the items and bytes its consumer was
# given, the items lost to overrun — is the `live_feed` meta of an `info` LOG
# the runtime sends before the request's terminal, and reads back whole; a
# `live_feed` entry that is not a whole tally is refused, naming what is
# wrong, and a LOG with none carries no tally.
def test_7447_a_request_reports_its_live_feeds_tally_before_its_terminal():
    from capdag.bifaci.cartridge_runtime import demux_multi_stream
    from capdag.bifaci.live_feed import LiveFeedError, LiveFeedTally

    ctx, _providers, handles = _live_feed_ctx()
    raw_queue = queue.Queue()
    _send_live_reference(raw_queue, MessageId.new_uuid(), '{"params":{"items":5,"interval_ms":1,"item_bytes":4}}')
    stream = demux_multi_stream(raw_queue, live_feed_ctx=ctx).recv()
    assert not isinstance(stream, Exception), f"resolution must succeed: {stream}"
    while True:
        item = stream.recv()
        if item is None:
            break
        assert not isinstance(item, Exception), f"items must deliver cleanly: {item}"

    expected = LiveFeedTally(reference_urn=TEST_FRAMES, device=None, items=5, bytes=20, overruns=0)
    assert handles[0].tally() == expected, "the five 4-byte items the consumer was given"
    assert LiveFeedTally.from_meta({LiveFeedTally.META_KEY: expected.meta_value()}) == expected

    partial = {LiveFeedTally.META_KEY: {"reference": TEST_FRAMES, "items": "five", "bytes": 20, "overruns": 0}}
    with pytest.raises(LiveFeedError, match=r"live_feed\.items"):
        LiveFeedTally.from_meta(partial)
    assert LiveFeedTally.from_meta({}) is None, "no entry, no tally"


# TEST8129: overrun under drop-oldest — a flooding feed with a lagging
# consumer loses items ONLY at the capture edge, counts every loss, and
# stamps the next delivered item with a gap marker. delivered + dropped
# always equals captured.
def test_8129_overrun_drop_oldest_counts_and_marks_gaps():
    from capdag.bifaci.cartridge_runtime import demux_multi_stream

    ctx, overruns, _handles = _live_feed_ctx()
    raw_queue = queue.Queue()
    rid = MessageId.new_uuid()
    _send_live_reference(
        raw_queue,
        rid,
        '{"params":{"items":50,"interval_ms":2,"item_bytes":4,"ring":2}}',
    )

    package = demux_multi_stream(raw_queue, live_feed_ctx=ctx)
    stream = package.recv()
    assert not isinstance(stream, Exception), f"resolution must succeed: {stream}"
    # Start, then lag: the producer captures the rest before anything more is
    # consumed.
    _value, meta = stream.recv()
    assert "gap" not in meta, "nothing was lost before the first item"
    time.sleep(0.4)

    delivered = 1
    dropped_via_gaps = 0
    last_seq = None
    while True:
        item = stream.recv()
        if item is None:
            break
        assert not isinstance(item, Exception), "drop-oldest never fails the stream"
        _value, meta = item
        seq = meta["seq"]
        if last_seq is not None:
            assert seq > last_seq, "seq strictly increases across gaps"
        gap = meta.get("gap")
        if gap is not None:
            assert gap["dropped"] > 0, "a gap marker means real loss"
            dropped_via_gaps += gap["dropped"]
        delivered += 1
        last_seq = seq
    assert delivered < 50, "a lagging consumer cannot receive everything"
    assert dropped_via_gaps > 0, "the loss is visible in-band"
    assert delivered + dropped_via_gaps == 50, \
        "every captured item is either delivered or counted as dropped — nothing silent"
    assert overruns.get() == dropped_via_gaps, \
        "the runtime-wide overrun counter matches the in-band accounting"


# TEST8130: on_overrun=fail — a pipeline that declares it needs every frame
# gets a classified FEED_OVERRUN stream error instead of loss.
def test_8130_overrun_fail_ends_feed_with_classified_error():
    from capdag.bifaci.cartridge_runtime import demux_multi_stream

    ctx, _providers, _handles = _live_feed_ctx()
    raw_queue = queue.Queue()
    rid = MessageId.new_uuid()
    _send_live_reference(
        raw_queue,
        rid,
        '{"on_overrun":"fail","params":{"items":50,"interval_ms":2,"item_bytes":4,"ring":2}}',
    )

    package = demux_multi_stream(raw_queue, live_feed_ctx=ctx)
    stream = package.recv()
    assert not isinstance(stream, Exception)
    # Start, then lag.
    assert not isinstance(stream.recv(), Exception)
    time.sleep(0.4)

    saw_overrun_error = False
    while True:
        item = stream.recv()
        if item is None:
            break
        if isinstance(item, Exception):
            assert "FEED_OVERRUN" in str(item), f"the failure names the overrun: {item}"
            saw_overrun_error = True
    assert saw_overrun_error, "on_overrun=fail must surface the overrun as an error"


# TEST8131: max_items stop condition — the feed ends itself after exactly N
# captured items; the stream ends cleanly (a run stops on its own when its
# input ends, 15.2 §Runs Stop).
def test_8131_max_items_stop_condition_ends_feed():
    from capdag.bifaci.cartridge_runtime import demux_multi_stream

    ctx, _providers, _handles = _live_feed_ctx()
    raw_queue = queue.Queue()
    rid = MessageId.new_uuid()
    _send_live_reference(
        raw_queue,
        rid,
        '{"stop":{"max_items":3},"params":{"items":1000,"interval_ms":1,"item_bytes":4}}',
    )

    package = demux_multi_stream(raw_queue, live_feed_ctx=ctx)
    stream = package.recv()
    assert not isinstance(stream, Exception)
    delivered = 0
    while True:
        item = stream.recv()
        if item is None:
            break
        assert not isinstance(item, Exception)
        delivered += 1
    assert delivered == 3, "the stop condition bounds the feed exactly"


def _bridged(selector=b"", maxsize=8):
    """A feed bridged into a delivery queue, and the sink that captures into
    it: ``(sink, opened, delivery, runtime_overruns)``."""
    from capdag.bifaci.live_feed import LiveFeedSelector, _Counter, bridge_feed

    delivery = queue.Queue(maxsize=maxsize)
    runtime_overruns = _Counter()
    sinks = []
    opened = bridge_feed(
        LiveFeedSelector.parse(selector), delivery, runtime_overruns, lambda _selector, sink: sinks.append(sink)
    )
    return sinks[0], opened, delivery, runtime_overruns


def _push(sink, index, payload=b"x"):
    from capdag.bifaci.live_feed import LiveFeedItem

    return sink.push(LiveFeedItem(payload=payload, pts_us=index, capture_ts_us=index))


def _until(condition, what):
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline, what
        time.sleep(0.002)


def _start_reading(sink, opened, delivery):
    """Capture the feed's first item and read it: its reader has started."""
    assert _push(sink, 0)
    assert not isinstance(delivery.get(timeout=5), Exception)
    _until(opened.handle._shared.reader_started, "the feed sees that its reader took an item")


def _rest_of(delivery):
    """The items left in the feed, each its ``seq`` and what its gap says was
    dropped before it."""
    items = []
    while True:
        item = delivery.get(timeout=5)
        if item is None:
            return items
        assert not isinstance(item, Exception), f"the feed ends cleanly: {item}"
        _value, meta = item
        items.append((meta["seq"], meta.get("gap", {"dropped": 0})["dropped"]))


# TEST7432: stopping a feed whose reader has caught up ends its stream at once: the items the feeder took before the stop are delivered, in order, and none of those its ring still held, so every reader of the feed gets the same items.
def test_7432_a_closed_feed_delivers_nothing_its_ring_still_holds():
    sink, opened, delivery, _overruns = _bridged()
    _start_reading(sink, opened, delivery)
    # The reader has started, and lags: the feeder fills the delivery queue
    # and waits, the rest of what was captured still in the ring.
    for index in range(1, 41):
        assert _push(sink, index)
    _until(lambda: len(opened.handle._shared.ring) == 40 - 9, "the feeder fills the delivery queue")
    opened.handle.close()
    assert _rest_of(delivery) == [(seq, 0) for seq in range(1, 10)]


# TEST7480: stopping a feed whose reader is still starting ends the capture, and everything captured until then is delivered, in order: who stops the input wants what was said before the stop. A feed discarded, as by an abort, delivers nothing its ring still held.
def test_7480_a_stop_before_the_reader_starts_delivers_what_was_kept():
    sink, opened, delivery, _overruns = _bridged()
    for index in range(200):
        assert _push(sink, index)
    opened.handle.close()
    assert not _push(sink, 200), "nothing is captured after the stop"
    assert _rest_of(delivery) == [(seq, 0) for seq in range(200)]

    sink, opened, delivery, _overruns = _bridged()
    for index in range(200):
        assert _push(sink, index)
    _until(lambda: len(opened.handle._shared.ring) == 200 - 9, "the feeder fills the delivery queue")
    opened.handle.discard()
    assert _rest_of(delivery) == [(seq, 0) for seq in range(9)]


# TEST7481: a feed keeps KEPT_FOR_A_START bytes for a reader that has not started. Past that nothing it kept is dropped: its ring goes on behind, dropping its own oldest item and counting it, so a reader that starts later is given the beginning, one gap, and the present.
def test_7481_a_feed_past_its_bound_keeps_the_beginning_and_the_present():
    from capdag.bifaci.live_feed import DEFAULT_RING_CAP, KEPT_FOR_A_START

    sink, opened, delivery, overruns = _bridged()
    # What the feeder takes from the ring is not in it.
    for index in range(9):
        assert _push(sink, index)
    _until(lambda: not opened.handle._shared.ring, "the feeder fills the delivery queue")
    large = bytes(KEPT_FOR_A_START // 8)
    for index in range(9, 17):
        assert _push(sink, index, large)
    assert overruns.get() == 0, "the bound is what it keeps"
    captured = 17 + DEFAULT_RING_CAP + 6
    for index in range(17, captured):
        assert _push(sink, index)
    sink.finish()
    beginning = [(seq, 0) for seq in range(17)]
    present = [(23, 6)] + [(seq, 0) for seq in range(24, captured)]
    assert _rest_of(delivery) == beginning + present
    assert overruns.get() == 6


# TEST7482: a reader that starts late and is slower than its device is given all that was kept for it, and from then on the ring alone: the items it loses are dropped oldest first and counted, none of them one that was kept.
def test_7482_what_was_kept_is_never_dropped_for_a_slow_reader():
    sink, _opened, delivery, overruns = _bridged()
    for index in range(100):
        assert _push(sink, index)
    assert not isinstance(delivery.get(timeout=5), Exception)
    for index in range(100, 500):
        assert _push(sink, index)
    sink.finish()
    rest = _rest_of(delivery)
    assert rest[:99] == [(seq, 0) for seq in range(1, 100)]
    assert rest[-1][0] == 499, "the present is delivered"
    lost = sum(dropped for _seq, dropped in rest)
    assert lost > 0, "a reader slower than its device loses items"
    assert len(rest) + 1 + lost == 500, "every item is delivered or counted"
    assert overruns.get() == lost


# TEST7479: a feed whose reader starts late loses nothing: everything captured before the reader took its first item is delivered, in order from the first, with no gap and no overrun counted.
def test_7479_a_feed_keeps_everything_until_its_reader_starts():
    sink, opened, delivery, _overruns = _bridged()

    # Items as a microphone gives them, 10 ms each: 5 s of them before the
    # reader starts and 1 s after.
    def capture():
        for index in range(600):
            if not _push(sink, index):
                return
            time.sleep(0.01)
        sink.finish()

    threading.Thread(target=capture, daemon=True).start()
    time.sleep(5)
    assert _rest_of(delivery) == [(seq, 0) for seq in range(600)]
    assert opened.handle.overruns() == 0


# TEST7448: under on_overrun=fail, the item a full ring refuses is lost to the overrun that ends the feed, and is counted as one: the feed's tally and the runtime-wide counter each say one item was lost, and the stream ends with the FEED_OVERRUN error naming it.
def test_7448_a_feed_that_fails_on_overrun_counts_the_item_it_refused():
    from capdag.bifaci.live_feed import LiveFeedError

    sink, opened, delivery, runtime_overruns = _bridged(b'{"on_overrun":"fail","params":{"ring":2}}')
    _start_reading(sink, opened, delivery)
    # The reader has started, and lags: what the feeder can take is taken, two
    # items fill the ring and the next is refused.
    for index in range(1, 10):
        assert _push(sink, index)
        _until(lambda: not opened.handle._shared.ring, "the feeder takes it")
    assert _push(sink, 10)
    assert _push(sink, 11)
    assert not _push(sink, 12), "a full ring under fail ends the feed"

    for _ in range(1, 10):
        assert not isinstance(delivery.get(timeout=5), Exception), "what the feeder took is delivered"
    ended = delivery.get(timeout=5)
    assert isinstance(ended, LiveFeedError), f"the overrun ends the feed as an error, got {ended!r}"
    assert "FEED_OVERRUN" in str(ended) and "seq=12" in str(ended), str(ended)
    assert delivery.get(timeout=5) is None, "nothing follows the error"

    opened.handle.bind_source("media:live;synthetic", None)
    tally = opened.handle.tally()
    assert (tally.items, tally.overruns) == (10, 1), "the refused item is the one lost"
    assert opened.handle.overruns() == 1
    assert runtime_overruns.get() == 1, "the runtime-wide counter counts it too"


# TEST8132: stop = close the tap — closing the feed's handle ends the stream
# cleanly mid-capture: what the feeder took before the close is delivered,
# nothing more is taken from its ring, and the stream ends without error.
def test_8132_handle_close_stops_feed():
    from capdag.bifaci.cartridge_runtime import demux_multi_stream

    ctx, _providers, handles = _live_feed_ctx()
    raw_queue = queue.Queue()
    rid = MessageId.new_uuid()
    _send_live_reference(
        raw_queue,
        rid,
        '{"params":{"items":100000,"interval_ms":2,"item_bytes":4}}',
    )

    package = demux_multi_stream(raw_queue, live_feed_ctx=ctx)
    stream = package.recv()
    assert not isinstance(stream, Exception)
    first = stream.recv()
    assert first is not None and not isinstance(first, Exception), "live item"
    handles[0].close()

    deadline = time.monotonic() + 5.0
    while True:
        item = stream.recv()
        if item is None:
            break
        assert not isinstance(item, Exception), "delivered items are clean"
        assert time.monotonic() < deadline, "a closed feed must end promptly"


# TEST7433: a cap that takes a sequence without streaming reads a live feed whole: given the test family's feed with max_items = 3, it receives the three items as one bounded sequence once the feed has ended; given a feed a stop ends, it receives the items taken before the stop, in order.
def test_7433_a_sequence_input_that_does_not_stream_reads_a_feed_whole():
    from capdag.bifaci.cartridge_runtime import demux_multi_stream

    def read_all(stream):
        seqs = []
        while True:
            item = stream.recv()
            if item is None:
                return seqs
            assert not isinstance(item, Exception), f"a feed read whole is delivered cleanly: {item}"
            _value, meta = item
            seqs.append(meta["seq"])

    ctx, _overruns, _handles = _live_feed_ctx(streams=False)
    raw_queue = queue.Queue()
    _send_live_reference(
        raw_queue,
        MessageId.new_uuid(),
        '{"stop":{"max_items":3},"params":{"items":100,"interval_ms":1,"item_bytes":4}}',
    )
    stream = demux_multi_stream(raw_queue, live_feed_ctx=ctx).recv()
    assert not isinstance(stream, Exception)
    assert not stream.is_unbounded(), "read whole, the feed is a bounded sequence"
    assert read_all(stream) == [0, 1, 2], "the three items the stop condition admits"

    ctx, _overruns, handles = _live_feed_ctx(streams=False)
    raw_queue = queue.Queue()
    _send_live_reference(
        raw_queue,
        MessageId.new_uuid(),
        '{"params":{"items":100000,"interval_ms":2,"item_bytes":4}}',
    )
    stream = demux_multi_stream(raw_queue, live_feed_ctx=ctx).recv()
    assert not isinstance(stream, Exception)
    threading.Timer(0.1, lambda: [handle.close() for handle in handles]).start()
    taken = read_all(stream)
    assert 0 < len(taken) < 100000, f"the items taken before the stop: {len(taken)}"
    assert taken == list(range(len(taken))), "in order, nothing skipped"


# TEST7469: a cartridge runtime given a DEVICE reference refuses it, naming
# the rule: the host that runs the plan opens every device feed and streams
# its items to the cap (13.2 §Live feeds). A cap that declares the device's
# reference and one that takes its content at its main input are refused
# alike, and nothing is opened.
def test_7469_a_device_reference_is_refused_by_a_cartridge():
    from capdag.bifaci.cartridge_runtime import LiveFeedContext, demux_multi_stream
    from capdag.bifaci.live_feed import (
        MEDIA_FEED_FRAMES,
        MEDIA_LIVE_SYNTHETIC,
        MICROPHONE_REFERENCE,
        WEBCAM_REFERENCE,
        _Counter,
    )

    for reference in (MEDIA_LIVE_SYNTHETIC, MICROPHONE_REFERENCE, WEBCAM_REFERENCE):
        explicit_handles: list = []
        explicit = LiveFeedContext(
            LIVE_FEED_CAP_URN,
            _live_feed_manifest(True, reference=reference),
            _test_frames_family(),
            _Counter(),
            explicit_handles,
        )
        blind, _, blind_handles = _blind_live_feed_ctx(MEDIA_FEED_FRAMES)
        for ctx, handles in ((explicit, explicit_handles), (blind, blind_handles)):
            raw_queue = queue.Queue()
            _send_live_reference(raw_queue, MessageId.new_uuid(), "{}", reference)
            refused = demux_multi_stream(raw_queue, live_feed_ctx=ctx).recv()
            assert isinstance(refused, Exception), f"a cartridge never opens device '{reference}'"
            assert (
                f"a device feed ('{reference}') is opened by the host that runs the plan, "
                f"never by a cartridge (13.2 §Live feeds)"
            ) in str(refused), str(refused)
            assert handles == [], "nothing was opened"


# TEST7470: a cartridge's live families never open a device: a device
# reference is refused, naming the rule that the host opens it, and a
# reference no registered family covers is refused, naming it; neither has a
# content the families deliver.
def test_7470_live_families_refuse_a_device_reference():
    from capdag.bifaci.live_feed import (
        DEVICE_FAMILIES,
        LiveFamilies,
        LiveFeedError,
        LiveFeedSelector,
        _Counter,
        device_feed_refused,
    )
    from capdag.urn.media_urn import MediaUrn

    families = LiveFamilies()
    families.register("media:live;ticks", "media:tick", lambda selector, sink: None)
    for device in DEVICE_FAMILIES:
        with pytest.raises(LiveFeedError) as refused:
            families.open(device, LiveFeedSelector(), queue.Queue(), _Counter())
        assert str(refused.value) == device_feed_refused(device)
        assert families.content_urn_for(MediaUrn.from_string(device)) is None, device
    with pytest.raises(LiveFeedError, match=r"'media:live;quotes' is in no live family"):
        families.open("media:live;quotes", LiveFeedSelector(), queue.Queue(), _Counter())
    assert families.content_urn_for(MediaUrn.from_string("media:live;ticks")) == "media:tick"


# TEST8133: a live-feed arg declared is_sequence=false is a contract
# violation — a feed is an unbounded SEQUENCE — and fails hard at
# resolution, never delivering a mislabeled stream.
def test_8133_scalar_live_feed_arg_rejected():
    from capdag.bifaci.cartridge_runtime import demux_multi_stream

    ctx, _providers, _handles = _live_feed_ctx(arg_is_sequence=False)
    raw_queue = queue.Queue()
    rid = MessageId.new_uuid()
    _send_live_reference(raw_queue, rid, "{}")

    package = demux_multi_stream(raw_queue, live_feed_ctx=ctx)
    err = package.recv()
    assert isinstance(err, Exception), "a scalar live-feed arg must be rejected"
    assert "is_sequence" in str(err)


# TEST8134: an unparseable selector is a hard error — never a silent
# all-defaults feed.
def test_8134_invalid_selector_rejected():
    from capdag.bifaci.cartridge_runtime import demux_multi_stream

    ctx, _providers, _handles = _live_feed_ctx()
    raw_queue = queue.Queue()
    rid = MessageId.new_uuid()
    _send_live_reference(raw_queue, rid, "{not json")

    package = demux_multi_stream(raw_queue, live_feed_ctx=ctx)
    err = package.recv()
    assert isinstance(err, Exception), "garbage selectors must be rejected"
    assert "selector" in str(err)


# TEST8136: unknown selector fields are rejected at every nesting level —
# a misspelled stop condition (`duration` for `duration_ms`) silently
# ignored would run an unbounded feed the caller meant to bound.
def test_8136_unknown_selector_fields_rejected():
    from capdag.bifaci.cartridge_runtime import demux_multi_stream

    for bad in (
        '{"devise": "mic0"}',
        '{"stop": {"duration": 1000}}',
        '{"stop": {"max_item": 3}}',
    ):
        ctx, _providers, _handles = _live_feed_ctx()
        raw_queue = queue.Queue()
        rid = MessageId.new_uuid()
        _send_live_reference(raw_queue, rid, bad)

        package = demux_multi_stream(raw_queue, live_feed_ctx=ctx)
        err = package.recv()
        assert isinstance(err, Exception), f"unknown field must be rejected: {bad}"
        assert "selector" in str(err), f"{bad}: {err}"


def _blind_live_feed_ctx(main_in: str):
    """A TRANSPORT-BLIND cap (no explicit live arg): its main input consumes
    ``main_in`` via stdin. Used by the main-input fallback tests."""
    from capdag.bifaci.cartridge_runtime import LiveFeedContext
    from capdag.bifaci.live_feed import LiveFamilies, _Counter
    from capdag.bifaci.manifest import CapManifest

    cap_urn = f'cap:consume;in="{main_in}";out="media:enc=utf8;fmt=json;record"'
    manifest = CapManifest.from_dict({
        "name": "BlindCartridge",
        "version": "1.0.0",
        "channel": "release",
        "registry_url": None,
        "description": "Transport-blind live consumer",
        "cap_groups": [{
            "name": "default",
            "caps": [{
                "urn": cap_urn,
                "title": "Consume",
                "aliases": ["consume"],
                "args": [{
                    "media_urn": main_in, "name": "input",
                    "required": True,
                    "is_sequence": True,
                    "streaming": True,
                    "sources": [{"stdin": main_in}],
                }],
            }],
        }],
    })
    overruns = _Counter()
    handles: list = []
    ctx = LiveFeedContext(cap_urn, manifest, _test_frames_family(), overruns, handles)
    return ctx, overruns, handles


# TEST8137: main-input fallback — a cap with NO explicit reference arg
# consumes a live source of the cartridge's own family through its MAIN INPUT
# when the family's content urn conforms to it. This is what makes generic
# machines (planned over the CONTENT type) valid live-source machines.
def test_8137_main_input_fallback_resolves_live_reference():
    from capdag.bifaci.cartridge_runtime import demux_multi_stream

    ctx, _providers, handles = _blind_live_feed_ctx("media:feed-frames")
    raw_queue = queue.Queue()
    rid = MessageId.new_uuid()
    _send_live_reference(
        raw_queue, rid, '{"params":{"items":3,"interval_ms":1,"item_bytes":4}}'
    )

    package = demux_multi_stream(raw_queue, live_feed_ctx=ctx)
    stream = package.recv()
    assert not isinstance(stream, Exception), f"main-input resolution must succeed: {stream}"
    assert stream.media_urn() == "media:feed-frames", "labeled with the PROVIDER's content urn"
    assert stream.is_unbounded()
    count = 0
    while True:
        item = stream.recv()
        if item is None:
            break
        assert not isinstance(item, Exception), f"items must deliver cleanly: {item}"
        count += 1
    assert count == 3, "all captured items delivered through the main input"
    assert len(handles) == 1, "the open feed registered its handle"


# TEST8138: main-input fallback content mismatch — a provider whose content
# does not fit the cap's main input is a hard error at resolution,
# never a mislabeled stream.
def test_8138_main_input_fallback_content_mismatch_rejected():
    from capdag.bifaci.cartridge_runtime import demux_multi_stream

    ctx, _providers, _handles = _blind_live_feed_ctx("media:audio;audio-frames;pcm")
    raw_queue = queue.Queue()
    rid = MessageId.new_uuid()
    _send_live_reference(raw_queue, rid, "{}")

    package = demux_multi_stream(raw_queue, live_feed_ctx=ctx)
    err = package.recv()
    assert isinstance(err, Exception), "a non-conforming provider content must be rejected"
    assert "does not fit" in str(err), f"the error names the failure to fit: {err}"


# ── Live families a cartridge resolves itself ──

#: A family the test cartridge registers: an endless ticker whose items are
#: their own index, produced until a push says the feed is closed.
TICKS = "media:live;ticks"
TICK = "media:tick"


def _ticks_opener(_selector, sink):
    from capdag.bifaci.live_feed import LiveFeedItem

    def _produce():
        index = 0
        while sink.push(
            LiveFeedItem(payload=index.to_bytes(8, "big"), pts_us=index * 1000, capture_ts_us=0)
        ):
            index += 1
            time.sleep(0.001)

    threading.Thread(target=_produce, daemon=True, name="ticks").start()
    return {"feed": "ticks"}


def _ticks_family():
    from capdag.bifaci.live_feed import LiveFamilies

    families = LiveFamilies()
    families.register(TICKS, TICK, _ticks_opener)
    return families


def _ticks_ctx(cap_urn: str, arg_urn: str, stdin_urn: str):
    """A context for ``cap_urn``, whose one arg is ``arg_urn`` piped as
    ``stdin_urn``, resolving through the ticks family."""
    from capdag.bifaci.cartridge_runtime import LiveFeedContext
    from capdag.bifaci.live_feed import _Counter
    from capdag.bifaci.manifest import CapManifest

    manifest = CapManifest.from_dict({
        "name": "TickCartridge",
        "version": "1.0.0",
        "channel": "release",
        "registry_url": None,
        "description": "Its own live family",
        "cap_groups": [{
            "name": "default",
            "caps": [{
                "urn": cap_urn,
                "title": "Ticks",
                "aliases": ["ticks"],
                "args": [{
                    "media_urn": arg_urn, "name": "input",
                    "required": True,
                    "is_sequence": True,
                    "streaming": True,
                    "sources": [{"stdin": stdin_urn}],
                }],
            }],
        }],
    })
    handles: list = []
    ctx = LiveFeedContext(cap_urn, manifest, _ticks_family(), _Counter(), handles)
    return ctx, handles


def _send_reference(raw_queue, rid, reference: str, selector: str):
    payload = cbor2.dumps(selector)
    raw_queue.put(Frame.stream_start(rid, "ref", reference))
    raw_queue.put(Frame.chunk(rid, "ref", 0, payload, 0, compute_checksum(payload)))
    raw_queue.put(Frame.stream_end(rid, "ref", 1))
    raw_queue.put(Frame.end(rid))


def _tick_index(value) -> int:
    assert isinstance(value, bytes) and len(value) == 8, f"a tick is 8 bytes, got {value!r}"
    return int.from_bytes(value, "big")


# TEST8163: a live family the cartridge registered resolves like a device:
# the arg declaring the family's reference is handed an unbounded sequence
# labeled with its stdin content, carrying the opener's stream meta, its
# handle is registered for stop, and the selector's stop condition ends the
# feed — the opener produces without end, and exactly `max_items` arrive.
def test_8163_a_registered_live_family_resolves_and_its_stop_condition_applies():
    from capdag.bifaci.cartridge_runtime import demux_multi_stream

    cap = f'cap:drain-ticks;in="{TICK}";out="media:enc=utf8;fmt=json;record"'
    ctx, handles = _ticks_ctx(cap, TICKS, TICK)
    raw_queue = queue.Queue()
    _send_reference(raw_queue, MessageId.new_uuid(), TICKS, '{"stop":{"max_items":4}}')

    package = demux_multi_stream(raw_queue, live_feed_ctx=ctx)
    stream = package.recv()
    assert not isinstance(stream, Exception), f"it resolves: {stream}"
    assert stream.media_urn() == TICK, "labeled with the arg's content"
    assert stream.is_unbounded(), "a feed makes no length promise"
    assert stream.stream_meta().get("feed") == "ticks", \
        "the opener's stream meta rides STREAM_START"
    ticks = []
    while True:
        item = stream.recv()
        if item is None:
            break
        assert not isinstance(item, Exception), f"items deliver cleanly: {item}"
        ticks.append(_tick_index(item[0]))
    assert ticks == [0, 1, 2, 3], "the selector's max_items ends the family's feed"
    assert len(handles) == 1, "the open feed registered its handle"


# TEST8164: a transport-blind cap consumes a registered family through its
# main input when the family's content conforms to it, and is refused,
# naming the conformance, when it does not.
def test_8164_a_registered_family_feeds_a_transport_blind_main_input():
    from capdag.bifaci.cartridge_runtime import demux_multi_stream

    cap = f'cap:consume;in="{TICK}";out="media:enc=utf8;fmt=json;record"'
    ctx, _handles = _ticks_ctx(cap, TICK, TICK)
    raw_queue = queue.Queue()
    _send_reference(raw_queue, MessageId.new_uuid(), TICKS, '{"stop":{"max_items":2}}')
    package = demux_multi_stream(raw_queue, live_feed_ctx=ctx)
    stream = package.recv()
    assert not isinstance(stream, Exception), f"it resolves: {stream}"
    assert stream.media_urn() == TICK
    count = 0
    while True:
        item = stream.recv()
        if item is None:
            break
        assert not isinstance(item, Exception), f"items deliver cleanly: {item}"
        count += 1
    assert count == 2

    other = "media:image;video-frame"
    cap = f'cap:consume;in="{other}";out="media:enc=utf8;fmt=json;record"'
    ctx, _handles = _ticks_ctx(cap, other, other)
    raw_queue = queue.Queue()
    _send_reference(raw_queue, MessageId.new_uuid(), TICKS, "{}")
    package = demux_multi_stream(raw_queue, live_feed_ctx=ctx)
    err = package.recv()
    assert isinstance(err, Exception), \
        "a family whose content the main input does not take is refused"
    assert "does not fit" in str(err), f"{err}"


# TEST8165: a stop reaches a registered family's feed as it reaches a
# device's: closing the registered handle (what a stop to the request does)
# ends the opener's production, the items the feeder took before the close
# are delivered, and the stream ends cleanly — no error, no further items.
def test_8165_closing_a_registered_familys_feed_ends_it():
    from capdag.bifaci.cartridge_runtime import demux_multi_stream

    cap = f'cap:drain-ticks;in="{TICK}";out="media:enc=utf8;fmt=json;record"'
    ctx, handles = _ticks_ctx(cap, TICKS, TICK)
    raw_queue = queue.Queue()
    _send_reference(raw_queue, MessageId.new_uuid(), TICKS, "{}")
    package = demux_multi_stream(raw_queue, live_feed_ctx=ctx)
    stream = package.recv()
    assert not isinstance(stream, Exception), f"it resolves: {stream}"
    ticks = []
    for _ in range(3):
        item = stream.recv()
        assert item is not None, "the feed is running"
        assert not isinstance(item, Exception), f"items deliver cleanly: {item}"
        ticks.append(_tick_index(item[0]))
    for handle in handles:
        handle.close()
    deadline = time.monotonic() + 5.0
    while True:
        item = stream.recv()
        if item is None:
            break
        assert not isinstance(item, Exception), \
            f"a stopped feed ends cleanly, not with an error: {item}"
        assert time.monotonic() < deadline, "a closed feed must end promptly"
        ticks.append(_tick_index(item[0]))
    assert ticks[:3] == [0, 1, 2], "in order from the first"
    assert all(b == a + 1 for a, b in zip(ticks, ticks[1:])), f"nothing skipped: {ticks}"


# TEST8166: a live family is refused, naming why, when its pattern is no
# live reference, when its content is one, when it is a built-in device
# family, or when it covers references a registered family covers.
def test_8166_a_live_family_that_cannot_be_one_is_refused():
    from capdag.bifaci.live_feed import LiveFamilies, LiveFeedError

    def opener(_selector, _sink):
        return None

    def refused(families, pattern: str, content: str) -> str:
        with pytest.raises(LiveFeedError) as exc_info:
            families.register(pattern, content, opener)
        return str(exc_info.value)

    families = LiveFamilies()
    assert "does not carry the `live` marker" in refused(families, "media:ticks", TICK)
    assert "is itself a live reference" in refused(families, TICKS, "media:live;other")
    assert "built-in device family" in refused(families, "media:live;synthetic", TICK)
    assert "built-in device family" in refused(families, "media:live", TICK)
    families.register(TICKS, TICK, opener)
    assert "one reference has one opener" in refused(families, "media:live;ticks;fast", TICK)
    assert "one reference has one opener" in refused(families, "media:live;ticks", "media:other")


# TEST7437: a live output is registered as a source family is, and apart
# from every source: one a source family covers, and a source family an
# output covers, are refused, naming both; an output's reference is never
# opened as a source; its opener and content are the output's.
def test_7437_a_live_output_is_registered_apart_from_every_source():
    from capdag.bifaci.live_feed import LiveFamilies, LiveFeedError, LiveFeedSelector, _Counter

    record = "media:enc=utf8;fmt=json;record"

    def source(_selector, _sink):
        return None

    def output(_selector, items):
        assert list(items) == []

    families = LiveFamilies()
    families.register_output("media:live;socket", record, output)
    with pytest.raises(LiveFeedError, match="one reference has one opener"):
        families.register("media:live;socket", record, source)
    families.register("media:live;ticks", "media:tick", source)
    with pytest.raises(LiveFeedError, match="one reference has one opener"):
        families.register_output("media:live;ticks", record, output)
    with pytest.raises(LiveFeedError, match="built-in device family"):
        families.register_output("media:live;synthetic", record, output)
    with pytest.raises(LiveFeedError, match="does not carry the `live` marker"):
        families.register_output("media:socket", record, output)

    socket = MediaUrn.from_string("media:live;socket")
    assert families.is_output(socket)
    assert not families.is_output(MediaUrn.from_string("media:live;ticks"))
    opener, content = families.output_for(socket)
    assert opener is output and content == record
    with pytest.raises(LiveFeedError, match="is a live output"):
        families.open("media:live;socket", LiveFeedSelector.parse(b""), queue.Queue(), _Counter())


# TEST7438: a live output's opener cap writes what its call is given to the
# output: its selector, given as the output's reference argument after the
# content began, opens the output, and each item of its main input reaches
# the output, in order, as it comes; an output that fails fails the call,
# naming the output.
def test_7438_a_live_outputs_call_writes_each_item_to_it_in_order():
    from capdag.bifaci.cartridge_runtime import LiveOutputOp

    content_urn = "media:enc=utf8;fmt=json;record"
    socket = "media:live;socket"

    def call(items):
        rid = MessageId.new_uuid()
        frames = queue.Queue()
        frames.put(Frame.stream_start(rid, "content", content_urn))
        for index, item in enumerate(items):
            payload = cbor2.dumps(item)
            frames.put(Frame.chunk(rid, "content", index, payload, index, compute_checksum(payload)))
        frames.put(Frame.stream_end(rid, "content", len(items)))
        selector = cbor2.dumps('{"device":"port-9"}')
        frames.put(Frame.stream_start(rid, "socket", socket))
        frames.put(Frame.chunk(rid, "socket", 0, selector, 0, compute_checksum(selector)))
        frames.put(Frame.stream_end(rid, "socket", 1))
        frames.put(Frame.end(rid))
        return frames

    written = []
    devices = []

    def opener(selector, items):
        devices.append(selector.device)
        for item in items:
            written.append(item)

    emitter, _writer = make_mock_emitter()
    invoke_op(lambda: LiveOutputOp(socket, opener), call([b"one", b"two", b"three"]), emitter)
    assert devices == ["port-9"], "opened with the call's selector"
    assert written == [b"one", b"two", b"three"], "each item, in order"

    def failing(_selector, _items):
        raise RuntimeError("the socket refused the connection")

    emitter, _writer = make_mock_emitter()
    with pytest.raises(Exception) as refused:
        invoke_op(lambda: LiveOutputOp(socket, failing), call([b"one"]), emitter)
    assert "live output 'media:live;socket'" in str(refused.value)
    assert "the socket refused the connection" in str(refused.value)


# TEST8126: derive_response_media — the response label is the effect
# inference over the declared input, per effect value; an unparseable
# cap URN fails hard instead of falling back.
def test_8126_derive_response_media_per_effect():
    from capdag.bifaci.cartridge_runtime import derive_response_media

    assert (
        derive_response_media('cap:extract;in="media:document;ext=pdf";out="media:record"')
        == "media:record"
    ), "effect=declared derives the declared out="
    assert (
        derive_response_media(
            'cap:decimate-sequence;effect=none;in="media:ext=png;image";out="media:image"'
        )
        == "media:ext=png;image"
    ), "effect=none derives the declared in="
    assert (
        derive_response_media(
            'cap:convert;effect=patch;in="media:ext=jpeg;image";out="media:ext=png;image"'
        )
        == "media:ext=png;image"
    ), "effect=patch derives the patched declared in="

    with pytest.raises(Exception):
        derive_response_media("not-a-cap-urn")


def test_539_output_stream_sends_stream_start():
    mock_writer = MockFrameWriter()
    sync_writer = SyncFrameWriter(mock_writer)
    stream = OutputStream(
        writer=sync_writer,
        request_id=MessageId.new_uuid(),
        stream_id="stream-1",
        media_urn="media:test",
        max_chunk=256_000,
    )

    stream.start(False, None)
    stream.emit_cbor(b"test")
    # Small byte emissions coalesce; the flush is what ships the chunk. The
    # contract under test is unchanged: STREAM_START precedes the first chunk.
    stream.flush()

    assert len(mock_writer.frames) >= 2
    assert mock_writer.frames[0].frame_type == FrameType.STREAM_START
    assert mock_writer.frames[0].stream_id == "stream-1"


# TEST540: OutputStream::close sends STREAM_END with correct chunk_count
def test_540_output_stream_close_sends_stream_end():
    mock_writer = MockFrameWriter()
    sync_writer = SyncFrameWriter(mock_writer)
    stream = OutputStream(
        writer=sync_writer,
        request_id=MessageId.new_uuid(),
        stream_id="stream-1",
        media_urn="media:test",
        max_chunk=256_000,
    )

    # Three small rapid emissions COALESCE into one CHUNK (scalar-stream
    # chunk boundaries are non-semantic), flushed by close() BEFORE the
    # STREAM_END that promises the count — coalescing must be lossless and
    # order-preserving, and the count must match what actually shipped.
    stream.start(False, None)
    stream.emit_cbor(b"chunk1")
    stream.emit_cbor(b"chunk2")
    stream.emit_cbor(b"chunk3")
    stream.close()

    chunks = [f for f in mock_writer.frames if f.frame_type == FrameType.CHUNK]
    assert len(chunks) == 1, "small rapid emissions coalesce into one chunk"
    assert cbor2.loads(chunks[0].payload) == b"chunk1chunk2chunk3", \
        "coalescing is lossless and order-preserving"

    stream_end = next(frame for frame in mock_writer.frames if frame.frame_type == FrameType.STREAM_END)
    assert stream_end.chunk_count == 1, "STREAM_END promises the COALESCED chunk count"
    chunk_pos = next(i for i, f in enumerate(mock_writer.frames) if f.frame_type == FrameType.CHUNK)
    end_pos = next(i for i, f in enumerate(mock_writer.frames) if f.frame_type == FrameType.STREAM_END)
    assert chunk_pos < end_pos, "the flushed tail ships BEFORE STREAM_END"


# TEST7189: An array emitted after bytes still in the coalescing buffer does not overtake them: the bytes ship first, then the array's elements, each its own chunk, and STREAM_END counts all three.
def test_7189_array_emission_is_an_ordering_barrier():
    mock_writer = MockFrameWriter()
    stream = OutputStream(
        writer=SyncFrameWriter(mock_writer),
        request_id=MessageId.new_uuid(),
        stream_id="stream-1",
        media_urn="media:test",
        max_chunk=256_000,
    )
    stream.start(False, None)
    stream.write(b"abc")
    stream.emit_cbor([1, 2])
    stream.close()

    payloads = [cbor2.loads(f.payload) for f in mock_writer.frames if f.frame_type == FrameType.CHUNK]
    assert payloads == [b"abc", 1, 2], "the buffered bytes ship before the array's elements"
    stream_end = next(f for f in mock_writer.frames if f.frame_type == FrameType.STREAM_END)
    assert stream_end.chunk_count == 3


# TEST8119: the coalescing AGE bound — an emission arriving after the
# buffer's oldest byte crossed COALESCE_MAX_AGE flushes the accumulated
# batch, so steady token emission lags the wire by at most one write-gap;
# the tail emitted after that flush ships with close(). Nothing is lost,
# order is preserved, and the frame count is the batch count, not the
# emission count.
def test_8119_coalesce_age_bound_flushes_on_next_write():
    mock_writer = MockFrameWriter()
    sync_writer = SyncFrameWriter(mock_writer)
    stream = OutputStream(
        writer=sync_writer,
        request_id=MessageId.new_uuid(),
        stream_id="stream-1",
        media_urn="media:enc=utf8",
        max_chunk=256_000,
    )
    stream.start(False, None)

    stream.write(b"ab")
    stream.write(b"cd")
    # Cross the age bound, then write again: THIS write must flush all three
    # fragments as one chunk.
    time.sleep(COALESCE_MAX_AGE_SECONDS + 0.01)
    stream.write(b"ef")
    # A fresh fragment after the flush stays buffered until close.
    stream.write(b"gh")
    stream.close()

    chunks = [f for f in mock_writer.frames if f.frame_type == FrameType.CHUNK]
    assert len(chunks) == 2, \
        "one age-flushed batch + one close-flushed tail — never one frame per write"
    assert cbor2.loads(chunks[0].payload) == b"abcdef"
    assert cbor2.loads(chunks[1].payload) == b"gh"


# TEST8120: a non-bytes emission is an ordering BARRIER — buffered bytes ship
# first, then the barrier value, and close() flushes the tail. STREAM_END
# promises the coalesced count.
def test_8120_non_bytes_emission_barriers_coalesced_bytes():
    mock_writer = MockFrameWriter()
    sync_writer = SyncFrameWriter(mock_writer)
    stream = OutputStream(
        writer=sync_writer,
        request_id=MessageId.new_uuid(),
        stream_id="stream-1",
        media_urn="media:enc=utf8",
        max_chunk=256_000,
    )
    stream.start(False, None)

    stream.emit_cbor(b"tok1")
    stream.emit_cbor(b"tok2")
    stream.emit_cbor(7)
    stream.emit_cbor(b"tok3")
    stream.close()

    chunks = [f for f in mock_writer.frames if f.frame_type == FrameType.CHUNK]
    assert len(chunks) == 3, "batch, barrier value, close-flushed tail"
    assert cbor2.loads(chunks[0].payload) == b"tok1tok2"
    assert cbor2.loads(chunks[1].payload) == 7
    assert cbor2.loads(chunks[2].payload) == b"tok3"

    stream_end = next(f for f in mock_writer.frames if f.frame_type == FrameType.STREAM_END)
    assert stream_end.chunk_count == 3, "STREAM_END promises the coalesced count"
    last_chunk_pos = max(i for i, f in enumerate(mock_writer.frames) if f.frame_type == FrameType.CHUNK)
    end_pos = next(i for i, f in enumerate(mock_writer.frames) if f.frame_type == FrameType.STREAM_END)
    assert last_chunk_pos < end_pos, "tail ships before STREAM_END"


# TEST541: OutputStream chunks large data correctly
def test_541_output_stream_chunks_large_data():
    mock_writer = MockFrameWriter()
    sync_writer = SyncFrameWriter(mock_writer)
    stream = OutputStream(
        writer=sync_writer,
        request_id=MessageId.new_uuid(),
        stream_id="stream-1",
        media_urn="media:",
        max_chunk=100,
    )

    stream.start(False, None)
    stream.emit_cbor(bytes([0xAA]) * 250)
    stream.close()

    chunks = [frame for frame in mock_writer.frames if frame.frame_type == FrameType.CHUNK]
    assert len(chunks) >= 3


# TEST542: OutputStream empty stream sends STREAM_START and STREAM_END only
def test_542_output_stream_empty():
    mock_writer = MockFrameWriter()
    sync_writer = SyncFrameWriter(mock_writer)
    stream = OutputStream(
        writer=sync_writer,
        request_id=MessageId.new_uuid(),
        stream_id="stream-1",
        media_urn="media:void",
        max_chunk=256_000,
    )

    stream.start(False, None)
    stream.close()

    assert any(frame.frame_type == FrameType.STREAM_START for frame in mock_writer.frames)
    assert any(frame.frame_type == FrameType.STREAM_END for frame in mock_writer.frames)
    assert sum(1 for frame in mock_writer.frames if frame.frame_type == FrameType.CHUNK) == 0


# TEST543: PeerCall::arg creates OutputStream with correct stream_id
def test_543_peer_call_arg_creates_stream():
    mock_writer = MockFrameWriter()
    sync_writer = SyncFrameWriter(mock_writer)
    peer = PeerCall(
        writer=sync_writer,
        request_id=MessageId.new_uuid(),
        max_chunk=256_000,
    )

    arg_stream = peer.arg("media:argument")
    assert arg_stream.media_urn == "media:argument"
    assert arg_stream.stream_id != ""


# TEST544: PeerCall::finish sends END frame
def test_544_peer_invoker_sends_end_frame():
    """PeerInvokerImpl sends END frame after all args."""
    from capdag.bifaci.frame import compute_checksum

    # Create a mock writer that captures frames
    mock_writer = MockFrameWriter()
    sync_writer = SyncFrameWriter(mock_writer)
    pending_requests = {}

    from capdag.bifaci.cartridge_runtime import PeerInvokerImpl
    peer = PeerInvokerImpl(
        writer=sync_writer,
        pending_requests=pending_requests,
        max_chunk=DEFAULT_MAX_CHUNK,
    )

    args = [CapArgumentValue.from_str("media:test", "hello")]
    response_queue = peer.invoke('cap:in=media:void;test;out=media:void', args)

    # Check that frames include END
    end_frames = [f for f in mock_writer.frames if f.frame_type == FrameType.END]
    assert len(end_frames) == 1, f"Expected 1 END frame, got {len(end_frames)}"


# TEST545: PeerCall::finish returns PeerResponse with data
def test_545_peer_response_returns_data():
    """demux_peer_response yields data items from peer response frames."""
    from capdag.bifaci.frame import compute_checksum

    req_id = MessageId.new_uuid()
    raw_queue = queue.Queue()

    # STREAM_START
    raw_queue.put(Frame.stream_start(req_id, "s1", "media:binary"))

    # CHUNK with CBOR-encoded bytes
    data = b"response data"
    cbor_payload = cbor2.dumps(data)
    raw_queue.put(Frame.chunk(req_id, "s1", 0, cbor_payload, 0, compute_checksum(cbor_payload)))

    # STREAM_END + sentinel
    raw_queue.put(Frame.stream_end(req_id, "s1", 1))
    raw_queue.put(Frame.end(req_id, None))
    raw_queue.put(None)

    response = demux_peer_response(raw_queue)
    result = response.collect_bytes()
    assert result == b"response data"


# TEST839: LOG frames arriving BEFORE StreamStart are delivered immediately This tests the critical fix: during a peer call, the peer (e.g., modelcartridge) sends LOG frames for minutes during model download BEFORE sending any data (StreamStart + Chunk). The handler must receive these LOGs in real-time so it can re-emit progress and keep the engine's activity timer alive. Previously, demux_single_stream blocked on awaiting StreamStart before returning PeerResponse, which meant the handler couldn't call recv() until data arrived — causing 120s activity timeouts during long downloads.
def test_839_peer_response_delivers_logs_before_stream_start():
    from capdag.bifaci.frame import compute_checksum

    req_id = MessageId.new_uuid()
    raw_queue = queue.Queue()

    # Send LOG frames BEFORE any StreamStart — simulates modelcartridge
    # sending download progress before the actual data response
    raw_queue.put(Frame.progress(req_id, 0.1, "downloading file 1/10"))
    raw_queue.put(Frame.progress(req_id, 0.5, "downloading file 5/10"))
    raw_queue.put(Frame.log(req_id, "status", AttributionClass.INTERNAL, "large file in progress"))

    # Now send the actual data
    raw_queue.put(Frame.stream_start(req_id, "s1", "media:binary"))

    data = b"model output"
    cbor_payload = cbor2.dumps(data)
    raw_queue.put(Frame.chunk(req_id, "s1", 0, cbor_payload, 0, compute_checksum(cbor_payload)))
    raw_queue.put(Frame.stream_end(req_id, "s1", 1))
    raw_queue.put(Frame.end(req_id, None))
    raw_queue.put(None)

    response = demux_peer_response(raw_queue)

    # Handler must be able to recv() LOG frames right away
    item1 = response.recv()
    assert item1 is not None
    assert item1.is_log
    assert item1.log.log_progress() == pytest.approx(0.1, abs=0.01)
    assert item1.log.log_message() == "downloading file 1/10"

    item2 = response.recv()
    assert item2 is not None
    assert item2.is_log
    assert item2.log.log_progress() == pytest.approx(0.5, abs=0.01)
    assert item2.log.log_message() == "downloading file 5/10"

    item3 = response.recv()
    assert item3 is not None
    assert item3.is_log
    assert item3.log.log_message() == "large file in progress"

    # Data must arrive after the LOGs
    item4 = response.recv()
    assert item4 is not None
    assert item4.is_data
    assert item4.data_value == b"model output"

    assert response.recv() is None, "stream must end after STREAM_END"


# TEST840: PeerResponse::collect_bytes rejects unhandled LOG frames.
def test_840_peer_response_collect_bytes_rejects_unhandled_logs():
    from capdag.bifaci.frame import compute_checksum

    req_id = MessageId.new_uuid()
    raw_queue = queue.Queue()

    # STREAM_START
    raw_queue.put(Frame.stream_start(req_id, "s1", "media:binary"))

    # LOG frames require explicit forwarding.
    raw_queue.put(Frame.progress(req_id, 0.25, "working"))
    raw_queue.put(Frame.progress(req_id, 0.75, "almost"))

    # CHUNK
    cbor_payload = cbor2.dumps(b"hello")
    raw_queue.put(Frame.chunk(req_id, "s1", 0, cbor_payload, 0, compute_checksum(cbor_payload)))

    # Another LOG
    raw_queue.put(Frame.log(req_id, "info", AttributionClass.INTERNAL, "done"))

    # STREAM_END + sentinel
    raw_queue.put(Frame.stream_end(req_id, "s1", 1))
    raw_queue.put(Frame.end(req_id, None))
    raw_queue.put(None)

    response = demux_peer_response(raw_queue)
    with pytest.raises(PeerResponseError, match="explicit diagnostic forwarding"):
        response.collect_bytes()


# TEST841: PeerResponse::collect_value rejects unhandled LOG frames.
def test_841_peer_response_collect_value_rejects_unhandled_logs():
    from capdag.bifaci.frame import compute_checksum

    req_id = MessageId.new_uuid()
    raw_queue = queue.Queue()

    # STREAM_START
    raw_queue.put(Frame.stream_start(req_id, "s1", "media:binary"))

    # LOG frames before the data value
    raw_queue.put(Frame.progress(req_id, 0.5, "half"))
    raw_queue.put(Frame.log(req_id, "debug", AttributionClass.INTERNAL, "processing"))

    # Single CHUNK with a CBOR integer
    cbor_payload = cbor2.dumps(42)
    raw_queue.put(Frame.chunk(req_id, "s1", 0, cbor_payload, 0, compute_checksum(cbor_payload)))

    # STREAM_END + sentinel
    raw_queue.put(Frame.stream_end(req_id, "s1", 1))
    raw_queue.put(Frame.end(req_id, None))
    raw_queue.put(None)

    response = demux_peer_response(raw_queue)
    with pytest.raises(PeerResponseError, match="explicit diagnostic forwarding"):
        response.collect_value()


# =============================================================================
# find_stream / require_stream Tests
# =============================================================================

# TEST678: find_stream with exact equivalent URN (same tags, different order) succeeds
def test_678_find_stream_equivalent_urn():
    streams = [
        ("media:enc=utf8;ext=txt;text=prose", b"hello world", None),
    ]
    result = find_stream(streams, "media:enc=utf8;ext=txt;text=prose")
    assert result == b"hello world"


# TEST679: find_stream with base URN vs full URN fails — is_equivalent is strict This is the root cause of the cartridge_client.rs bug. Sender sent "media:llm-generation-request" but receiver looked for "media:enc=utf8;fmt=json;llm-generation-request;record".
def test_679_find_stream_base_vs_full_fails():
    streams = [
        ("media:enc=utf8;ext=txt;text=prose", b"hello", None),
    ]
    result = find_stream(streams, "media:enc=utf8")
    assert result is None, "Base URN must not match more specific URN (is_equivalent is strict)"


# TEST680: require_stream with missing URN returns hard StreamError
def test_680_require_stream_missing_fails():
    streams = [
        ("media:enc=utf8;ext=txt;text=prose", b"hello", None),
    ]
    with pytest.raises(CartridgeRuntimeError) as exc_info:
        require_stream(streams, "media:binary")
    assert "Missing required arg" in str(exc_info.value)


# TEST681: find_stream with multiple streams returns the correct one
def test_681_find_stream_multiple():
    streams = [
        ("media:enc=utf8;ext=txt;text=prose", b"text data", None),
        ("media:ext=png;image", b"image data", None),
        ("media:enc=utf8;fmt=json", b"json data", None),
    ]
    assert find_stream(streams, "media:ext=png;image") == b"image data"
    assert find_stream(streams, "media:enc=utf8;ext=txt;text=prose") == b"text data"
    assert find_stream(streams, "media:enc=utf8;fmt=json") == b"json data"


# TEST682: require_stream_str returns UTF-8 string for text data
def test_682_require_stream_returns_data():
    streams = [
        ("media:enc=utf8;ext=txt;text=prose", b"hello text", None),
    ]
    result = require_stream(streams, "media:enc=utf8;ext=txt;text=prose")
    assert result == b"hello text"


# TEST683: find_stream returns None for invalid media URN string (not a parse error — just None)
def test_683_find_stream_invalid_urn_returns_none():
    streams = [
        ("media:enc=utf8;ext=txt;text=prose", b"data", None),
    ]
    found = find_stream(streams, "")
    assert found is None, "Invalid URN must return None, not panic"


# =============================================================================
# ProgressSender Tests
# =============================================================================

# TEST842: run_with_keepalive returns closure result (fast operation, no keepalive frames)
def test_842_progress_sender_emits_frames():
    emitter, mock_writer = make_mock_emitter()

    ps = emitter.progress_sender()
    ps.progress(0.5, "halfway there")
    ps.log("info", AttributionClass.INTERNAL, "loading complete")

    # Filter out non-LOG frames (emitter may send STREAM_START etc)
    log_frames = [f for f in mock_writer.frames if f.frame_type == FrameType.LOG]
    assert len(log_frames) == 2, f"ProgressSender should emit 2 LOG frames, got {len(log_frames)}"
    assert log_frames[0].log_progress() == pytest.approx(0.5, abs=0.01)
    assert log_frames[0].log_message() == "halfway there"
    assert log_frames[1].log_level() == "info"
    assert log_frames[1].log_message() == "loading complete"


# TEST843: run_with_keepalive returns Ok/Err from closure
def test_843_progress_sender_from_background_thread():
    import threading

    emitter, mock_writer = make_mock_emitter()
    ps = emitter.progress_sender()

    results = []

    def background_work():
        ps.progress(0.25, "quarter")
        results.append("done")

    thread = threading.Thread(target=background_work)
    thread.start()
    thread.join(timeout=5.0)

    assert results == ["done"]
    log_frames = [f for f in mock_writer.frames if f.frame_type == FrameType.LOG]
    assert len(log_frames) == 1
    assert log_frames[0].log_progress() == pytest.approx(0.25, abs=0.01)


# TEST844: run_with_keepalive propagates errors from closure
def test_844_progress_sender_multiple_threads():
    import threading

    emitter, mock_writer = make_mock_emitter()
    ps = emitter.progress_sender()

    def worker(progress_val, msg):
        ps.progress(progress_val, msg)

    threads = [
        threading.Thread(target=worker, args=(0.25, "t1")),
        threading.Thread(target=worker, args=(0.75, "t2")),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    log_frames = [f for f in mock_writer.frames if f.frame_type == FrameType.LOG]
    assert len(log_frames) == 2, "Both threads must emit progress"
    messages = sorted([f.log_message() for f in log_frames])
    assert messages == ["t1", "t2"]


# TEST845: ProgressSender emits progress and log frames independently of OutputStream
def test_845_progress_sender_independent_of_emitter():
    emitter, mock_writer = make_mock_emitter()

    ps = emitter.progress_sender()
    ps.progress(0.5, "halfway there")
    ps.log("info", AttributionClass.INTERNAL, "loading complete")

    log_frames = [f for f in mock_writer.frames if f.frame_type == FrameType.LOG]
    assert len(log_frames) == 2, "ProgressSender should emit 2 frames"
    # Verify progress frame has correct progress value
    assert log_frames[0].log_progress() == pytest.approx(0.5, abs=0.01)
    assert log_frames[0].log_message() == "halfway there"
    # Verify log frame
    assert log_frames[1].log_level() == "info"
    assert log_frames[1].log_message() == "loading complete"


# TEST1282: AdapterSelectionOp is auto-registered by CartridgeRuntime
def test_1282_adapter_selection_auto_registered():
    runtime = CartridgeRuntime(VALID_MANIFEST.encode('utf-8'))
    assert runtime.find_handler(CAP_ADAPTER_SELECTION) is not None, \
        "CartridgeRuntime must auto-register adapter selection handler"


# TEST1283: Custom adapter selection Op overrides the default
def test_1283_adapter_selection_custom_override():
    runtime = CartridgeRuntime(VALID_MANIFEST.encode('utf-8'))

    # Verify default is registered
    assert runtime.find_handler(CAP_ADAPTER_SELECTION) is not None

    # Override with custom handler
    class CustomAdapterOp(Op):
        def perform(self, dry: DryContext, wet: WetContext):
            pass
        def metadata(self):
            return OpMetadata.builder("CustomAdapterOp").build()

    runtime.register_op_type(CAP_ADAPTER_SELECTION, CustomAdapterOp)

    # Must still find a handler (the custom one)
    assert runtime.find_handler(CAP_ADAPTER_SELECTION) is not None, \
        "Custom adapter selection handler must be findable after override"
    assert runtime.find_handler(CAP_ADAPTER_SELECTION) is CustomAdapterOp, \
        "Handler after override must be the custom class"


# =============================================================================
# Protocol v4 parity tests — writer-thread terminal gate, counted drops,
# credit-based output, LIVE credited input demux (mirrors capdag Rust tests
# in src/bifaci/cartridge_runtime.rs, adapted to the mirror's synchronous
# SyncFrameWriter — no separate writer *thread*). Input streams are consumed
# incrementally as frames arrive (protocol v4, L16) via `demux_multi_stream`
# + `InputStream.recv()` — never buffered to completion.
# =============================================================================

class _DeadWriter:
    """A FrameWriter stand-in whose write() always fails — simulates a
    closed output channel (broken pipe / dead relay) for counted-drop tests."""
    def __init__(self):
        self.calls = 0

    def write(self, frame):
        self.calls += 1
        raise IOError("broken pipe")

    def set_limits(self, limits):
        pass


def _decode_wire(mock_writer: "MockFrameWriter"):
    """The mirror's MockFrameWriter captures Frame objects directly (no wire
    encode/decode round-trip) — this alias documents the Rust reference's
    equivalent `decode_wire` helper for cross-reading the ported tests."""
    return mock_writer.frames


# TEST7020: A flow frame reaching the writer after the flow's END has been written is suppressed as a benign counted straggler (never a drop) — END is the last flow frame on the wire.
def test_7020_writer_gate_suppresses_post_terminal_stragglers():
    mock_writer = MockFrameWriter()
    sync_writer = SyncFrameWriter(mock_writer)
    rid = MessageId.new_uuid()

    # In-order: chunk, END — both written.
    payload = bytes([1, 2, 3])
    checksum = compute_checksum(payload)
    chunk = Frame.chunk(rid, "s1", 0, payload, 0, checksum)
    assert sync_writer.write(chunk) == GatedWrite.WRITTEN

    end = Frame.end_ok_with(rid, None, 1.0, None)
    assert sync_writer.write(end) == GatedWrite.WRITTEN

    # The detached-sender race: a straggler progress LOG enqueued after the
    # handler returned reaches the writer after END. Dropped+counted.
    straggler = Frame.progress(rid, 1.0, "late keepalive")
    assert sync_writer.write(straggler) == GatedWrite.SUPPRESSED_STRAGGLER
    assert sync_writer.stragglers.get(FrameType.LOG) == 1, \
        "the suppressed straggler is counted as benign, named by frame type"
    assert sync_writer.drops.total() == 0, \
        "benign stragglers must never count as drops"

    frames = _decode_wire(mock_writer)
    assert len(frames) == 2, "straggler must not reach the wire"
    assert frames[0].frame_type == FrameType.CHUNK
    assert frames[1].frame_type == FrameType.END
    assert frames[-1].frame_type == FrameType.END, "END is the last flow frame on the wire (L4)"
    # Seq is contiguous and terminal-final
    assert frames[0].seq == 0
    assert frames[1].seq == 1


# TEST7021: The writer gate is precise — flow frames before END are written, non-flow frames (heartbeat, credit) still pass after a flow's terminal, and only that flow is gated.
def test_7021_writer_gate_precision():
    mock_writer = MockFrameWriter()
    sync_writer = SyncFrameWriter(mock_writer)
    rid_a = MessageId.new_uuid()
    rid_b = MessageId.new_uuid()

    # Progress before END is written (the gate never over-drops).
    progress = Frame.progress(rid_a, 0.5, "halfway")
    assert sync_writer.write(progress) == GatedWrite.WRITTEN
    end_a = Frame.end_ok(rid_a, None)
    assert sync_writer.write(end_a) == GatedWrite.WRITTEN

    # Non-flow frames for the terminated flow still pass (heartbeats and
    # credit must never be blocked by data-flow termination).
    hb = Frame.heartbeat(rid_a)
    assert sync_writer.write(hb) == GatedWrite.WRITTEN
    credit = Frame.credit(rid_a, None, 4, CreditDirection.RESPONSE)
    assert sync_writer.write(credit) == GatedWrite.WRITTEN

    # A different flow is untouched by A's terminal.
    progress_b = Frame.progress(rid_b, 0.1, "other request")
    assert sync_writer.write(progress_b) == GatedWrite.WRITTEN

    # But a flow frame for A is gated.
    late_a = Frame.log(rid_a, "info", AttributionClass.INTERNAL, "late")
    assert sync_writer.write(late_a) == GatedWrite.SUPPRESSED_STRAGGLER

    frames = _decode_wire(mock_writer)
    types = [f.frame_type for f in frames]
    assert types == [
        FrameType.LOG, FrameType.END, FrameType.HEARTBEAT, FrameType.CREDIT, FrameType.LOG,
    ]
    assert sync_writer.stragglers.get(FrameType.LOG) == 1, \
        "only A's late flow frame was suppressed, as a benign straggler"
    assert sync_writer.drops.total() == 0, \
        "benign stragglers must never count as drops"


# TEST7027: A frame sent through a writer whose sink is gone is a counted channel_closed drop, never a silent loss.
def test_7027_channel_closed_sends_are_counted():
    mock_writer = MockFrameWriter()
    sync_writer = SyncFrameWriter(mock_writer)

    # Open channel: send succeeds, nothing counted.
    frame = Frame.progress(MessageId.new_uuid(), 0.4, "working")
    sync_writer.write(frame)
    assert sync_writer.drops.get(DropReason.CHANNEL_CLOSED) == 0

    # Dead channel: send fails AND the drop is counted.
    dead_writer = _DeadWriter()
    dead_sync = SyncFrameWriter(dead_writer)
    with pytest.raises(Exception):
        dead_sync.write(frame)
    assert dead_sync.drops.get(DropReason.CHANNEL_CLOSED) == 1

    with pytest.raises(Exception):
        dead_sync.write(frame)
    assert dead_sync.drops.get(DropReason.CHANNEL_CLOSED) == 2, \
        "every dropped frame increments exactly once (L8)"


# TEST7086: The runtime's counters keep the two categories apart — benign
# writer-gate stragglers land in the straggler counters (named by frame
# type), a closed-channel send is a genuine drop — each counted exactly
# once, and neither pollutes the other (L8/L4).
def test_7086_drop_snapshot_matches_induced_drops():
    drops = DropCounters()
    stragglers = StragglerCounters()
    rid = MessageId.new_uuid()

    # Source 1: benign post-terminal stragglers at the writer gate (two).
    mock_writer = MockFrameWriter()
    sync_writer = SyncFrameWriter(mock_writer, drops=drops, stragglers=stragglers)
    sync_writer.write(Frame.end_ok(rid, None))
    for _ in range(2):
        sync_writer.write(Frame.progress(rid, 1.0, "straggler"))

    # Source 2: closed-channel send (one genuine drop).
    dead_writer = _DeadWriter()
    dead_sync = SyncFrameWriter(dead_writer, drops=drops)
    try:
        dead_sync.write(Frame.log(rid, "info", AttributionClass.INTERNAL, "dead channel"))
    except Exception:
        pass

    straggler_snap = stragglers.snapshot()
    assert straggler_snap.total == 2, "each benign straggler counted exactly once (L4)"
    assert straggler_snap.by_frame_type.get("log") == 2

    snap = drops.snapshot()
    assert snap.total == 1, "each genuine drop counted exactly once (L8)"
    assert snap.by_reason.get("channel_closed") == 1
    assert snap.by_reason_frame_type.get("channel_closed", {}).get("log") == 1, \
        "the drop is named by frame type"
    assert "post_terminal" not in snap.by_reason, \
        "benign stragglers never appear among drops"


# TEST7050: A credited sender emits exactly its window of chunks then stalls until a CREDIT grant arrives — observed on the frame channel.
def test_7050_sender_stalls_at_window_and_resumes_on_grant():
    mock_writer = MockFrameWriter()
    sync_writer = SyncFrameWriter(mock_writer)
    router = CreditRouter()
    rid = MessageId.new_uuid()
    # Window of 4 chunks; payload needs 6 chunks at max_chunk=4 bytes.
    output = OutputStream(
        writer=sync_writer,
        request_id=rid,
        stream_id="s1",
        media_urn="media:enc=utf8",
        max_chunk=4,
        credit_router=router,
        initial_credit=4,
    )
    output.start(False, None)

    data = bytes(range(24))  # 6 chunks of 4 bytes
    result = {}

    def writer_thread():
        output.write(data)
        output.close()
        result["done"] = True

    t = threading.Thread(target=writer_thread, daemon=True)
    t.start()

    # Exactly STREAM_START + 4 chunks appear, then the sender stalls.
    time.sleep(0.1)
    got = list(mock_writer.frames)
    assert got[0].frame_type == FrameType.STREAM_START
    chunks_before = [f for f in got if f.frame_type == FrameType.CHUNK]
    assert len(chunks_before) == 4, "sender must stall at exactly the window"
    assert t.is_alive(), "writer must be blocked on credit"

    # Grant 2 → the remaining 2 chunks + STREAM_END flow; data is intact
    # and chunk indexes are contiguous (nothing lost or reordered).
    router.grant(Frame.credit(rid, "s1", 2, CreditDirection.RESPONSE))
    t.join(timeout=2.0)
    assert not t.is_alive(), "grant must unblock the writer"
    assert result.get("done") is True

    rest = mock_writer.frames[len(got):]
    chunks_after = [f for f in rest if f.frame_type == FrameType.CHUNK]
    assert len(chunks_after) == 2, "grant releases exactly the granted chunks"
    assert rest[-1].frame_type == FrameType.STREAM_END
    indexes = [f.chunk_index for f in mock_writer.frames if f.frame_type == FrameType.CHUNK]
    assert indexes == [0, 1, 2, 3, 4, 5], "in order, none lost"


# TEST7062: LOG/progress frames flow while the data window is exhausted — control frames are never credited.
def test_7062_log_flows_while_window_exhausted():
    mock_writer = MockFrameWriter()
    sync_writer = SyncFrameWriter(mock_writer)
    router = CreditRouter()
    rid = MessageId.new_uuid()
    emitter = ThreadSafeEmitter(
        sync_writer, rid, "s1", "media:enc=utf8", None, 4,
        credit_router=router, initial_credit=1,
    )

    # Exhaust the window (1 chunk), then block trying to send another.
    def writer_thread():
        try:
            emitter.write(bytes([0] * 8))  # 2 chunks; blocks after 1
        except Exception:
            pass

    t = threading.Thread(target=writer_thread, daemon=True)
    t.start()
    time.sleep(0.1)
    assert t.is_alive(), "data sender must be stalled"

    # Progress still flows — uncredited (L14).
    emitter.progress(0.5, "still alive")
    saw_progress = any(
        f.frame_type == FrameType.LOG and f.log_progress() == pytest.approx(0.5)
        for f in mock_writer.frames
    )
    assert saw_progress, "progress must bypass the exhausted data window"


def _mk_scalar_chunk(rid, stream_id, i):
    payload = cbor2.dumps(bytes([i & 0xFF]))
    checksum = compute_checksum(payload)
    return Frame.chunk(rid, stream_id, i, payload, i, checksum)


# TEST7052: Input consumption emits batched CREDIT grants — roughly one grant per half-window consumed, not one per chunk.
def test_7052_input_grants_are_batched():
    mock_writer = MockFrameWriter()
    sync_writer = SyncFrameWriter(mock_writer)
    rid = MessageId.new_uuid()
    raw = queue.Queue()

    # Stream 16 chunks through a credited demux with window 8.
    raw.put(Frame.stream_start(rid, "s1", "media:enc=utf8", False))
    for i in range(8):
        raw.put(_mk_scalar_chunk(rid, "s1", i))

    package = demux_multi_stream(
        raw, InputCreditContext(writer=sync_writer, rid=rid, xid=None, initial_credit=8),
    )
    stream = package.recv()
    # Let the demux thread forward ALL pre-queued chunks into the handler's
    # channel before consuming — recv() then never hits an empty channel, so
    # no flush-before-block fires and batching is deterministic.
    time.sleep(0.1)
    consumed = 0
    for _ in range(8):
        item = stream.recv()
        assert not isinstance(item, Exception)
        consumed += 1

    # ...then the rest only after consumption granted more window.
    for i in range(8, 16):
        raw.put(_mk_scalar_chunk(rid, "s1", i))
    raw.put(Frame.stream_end(rid, "s1", 16))
    raw.put(Frame.end(rid, None))
    time.sleep(0.1)
    while True:
        item = stream.recv()
        if item is None:
            break
        assert not isinstance(item, Exception)
        consumed += 1
    assert consumed == 16

    grants = [f.credit_count() for f in mock_writer.frames if f.frame_type == FrameType.CREDIT]
    assert grants == [4, 4, 4, 4], \
        "drained consumption must batch deterministically at window/2 (initial_credit=8 -> batch=4)"


# TEST7063: A receiver flushes pending sub-batch grants before blocking on an empty input — progress is guaranteed even when the sender's window is smaller than the receiver's grant batch threshold.
def test_7063_pending_grants_flush_before_blocking():
    mock_writer = MockFrameWriter()
    sync_writer = SyncFrameWriter(mock_writer)
    rid = MessageId.new_uuid()
    raw = queue.Queue()

    # Receiver negotiated a 32 window -> batch threshold 16. The sender (a
    # different link) has a window of only 8: it emits 8 chunks and stalls,
    # BELOW the receiver's batch threshold. Channel stays open — the sender
    # is stalled, not finished.
    raw.put(Frame.stream_start(rid, "s1", "media:enc=utf8", False))
    for i in range(8):
        raw.put(_mk_scalar_chunk(rid, "s1", i))

    package = demux_multi_stream(
        raw, InputCreditContext(writer=sync_writer, rid=rid, xid=None, initial_credit=32),
    )
    stream = package.recv()

    # Consume all 8 available items, then attempt the 9th — which blocks on
    # the empty queue and MUST flush the pending 8-chunk grant first.
    def consumer():
        for _ in range(8):
            item = stream.recv()
            assert not isinstance(item, Exception)
        stream.recv()  # blocks (sender stalled) — but only AFTER flushing grants.

    t = threading.Thread(target=consumer, daemon=True)
    t.start()

    # Everything consumed is granted by the time the consumer blocks, though
    # 8 < batch(16). In one grant or several: the consumer can outpace the
    # demux thread, find the queue empty for a moment, and flush what it had
    # consumed so far — legally. What may not happen is consumption left
    # ungranted while the consumer waits.
    deadline = time.time() + 2.0
    granted = 0
    while time.time() < deadline:
        granted = sum(
            f.credit_count() for f in list(mock_writer.frames) if f.frame_type == FrameType.CREDIT
        )
        if granted >= 8:
            break
        time.sleep(0.01)
    assert granted == 8, f"pending grants must flush before blocking (L10 corollary): granted {granted} of 8"


# TEST7053: A chunk received beyond the granted window is a CREDIT_VIOLATION error on that stream; the request goes on: another stream of the same request is still delivered whole (L12).
def test_7053_over_window_chunk_is_credit_violation():
    mock_writer = MockFrameWriter()
    sync_writer = SyncFrameWriter(mock_writer)
    rid = MessageId.new_uuid()
    raw = queue.Queue()

    for stream_id in ("s1", "s2"):
        raw.put(Frame.stream_start(rid, stream_id, "media:enc=utf8", False))
    # Window is 2; a misbehaving sender pushes 3 chunks on s1 with no grants
    # possible (nothing consumed yet), and keeps to the window on s2.
    for i in range(3):
        raw.put(_mk_scalar_chunk(rid, "s1", i))
    for i in range(2):
        raw.put(_mk_scalar_chunk(rid, "s2", i))
    raw.put(Frame.stream_end(rid, "s1", 3))
    raw.put(Frame.stream_end(rid, "s2", 2))
    raw.put(Frame.end(rid, None))

    package = demux_multi_stream(
        raw, InputCreditContext(writer=sync_writer, rid=rid, xid=None, initial_credit=2),
    )
    s1 = package.recv()
    s2 = package.recv()
    # The premise is that nothing is consumed while the chunks arrive, so no
    # grant can extend the window. The demux runs on its own thread: the
    # request's end is when it has seen them all, and consuming before that
    # grants credit back and makes the third chunk legitimate.
    assert package.recv() is None, "the request has two streams and then ends: the violation breaks only s1"
    assert not isinstance(s1.recv(), Exception), "chunk 0 is within the window"
    assert not isinstance(s1.recv(), Exception), "chunk 1 is within the window"
    item2 = s1.recv()
    assert isinstance(item2, Exception), "chunk 2 exceeds the granted window (L12)"
    assert "CREDIT_VIOLATION" in str(item2)
    # The request goes on: s2 is delivered whole.
    assert not isinstance(s2.recv(), Exception)
    assert not isinstance(s2.recv(), Exception)
    assert s2.recv() is None, "s2 ends after its two chunks"


# TEST7202: A caller that does not read a peer's response grants nothing beyond the initial window; the chunks it then reads are granted back.
def test_7202_unread_peer_response_is_not_granted():
    mock_writer = MockFrameWriter()
    rid = MessageId.new_uuid()
    raw = queue.Queue()
    raw.put(Frame.stream_start(rid, "r", "media:enc=utf8", False))
    for i in range(4):
        raw.put(_mk_scalar_chunk(rid, "r", i))
    raw.put(Frame.stream_end(rid, "r", 4))
    raw.put(Frame.end(rid, None))
    raw.put(None)

    response = demux_peer_response(raw, SyncFrameWriter(mock_writer), rid, initial_credit=4)

    def granted():
        return sum(
            f.credit_count() or 0 for f in list(mock_writer.frames) if f.frame_type == FrameType.CREDIT
        )

    # The demux has every frame and nothing has been read.
    time.sleep(0.1)
    assert granted() == 0, "a response nobody has read is granted nothing beyond the initial window"
    items = 0
    while True:
        item = response.recv()
        if item is None:
            break
        if item.is_data:
            items += 1
    assert items == 4, "the caller reads the whole response"
    assert granted() == 4, "the chunks the caller reads are granted back"


def _demux_of(indices, chunk_count):
    """A request whose stream ``s`` carries one chunk per index given, then a
    STREAM_END saying ``chunk_count``, then END, read by the demux as a
    handler reads it."""
    rid = MessageId.new_uuid()
    raw = queue.Queue()
    raw.put(Frame.stream_start(rid, "s", "media:enc=utf8", False))
    for i in indices:
        raw.put(_mk_scalar_chunk(rid, "s", i))
    raw.put(Frame.stream_end(rid, "s", chunk_count))
    raw.put(Frame.end(rid, None))
    return demux_multi_stream(raw)


def _handler_sees(package):
    """Everything the handler is given, in order: each stream's items, and any
    error, as text."""
    seen = []
    while True:
        stream = package.recv()
        if stream is None:
            return seen
        if isinstance(stream, Exception):
            seen.append(f"package error: {stream}")
            continue
        while True:
            item = stream.recv()
            if item is None:
                break
            seen.append(f"stream error: {item}" if isinstance(item, Exception) else "item")


# TEST7191: A request stream whose CHUNKs carry chunk_index 0 then 2 gives its handler a protocol error naming the chunk out of place, the stream, and the index expected and the one received.
def test_7191_chunk_out_of_place_is_a_protocol_error():
    seen = _handler_sees(_demux_of([0, 2], 2))
    assert any("chunk out of place on stream s: expected 1, got 2" in s for s in seen), (
        f"the out-of-place chunk must be an error, saw {seen}"
    )
    assert seen.count("item") == 1, f"only the chunk in place is delivered: {seen}"


# TEST7192: A stream of two CHUNKs ended by a STREAM_END whose chunk_count is 3 gives a protocol error naming the count wrong: sent 2, said 3.
def test_7192_chunk_count_wrong_is_a_protocol_error():
    seen = _handler_sees(_demux_of([0, 1], 3))
    assert any("chunk count wrong on stream s: sent 2, said 3" in s for s in seen), (
        f"the wrong count must be an error, saw {seen}"
    )


# -----------------------------------------------------------------------
# END-carries-final-progress (L3/L5) — not individually numbered in the
# Rust diff (covered there at the E2E/interop level), exercised here at the
# unit level since `ThreadSafeEmitter.end_frame()` is the mirror's direct
# equivalent of the Rust reference's spawn_handler END construction.
# -----------------------------------------------------------------------

def test_end_carries_handler_declared_final_progress():
    emitter, mock_writer = make_mock_emitter()
    emitter.finish(0.42, "custom done")
    end = emitter.end_frame()
    assert end.frame_type == FrameType.END
    assert end.final_progress() == pytest.approx(0.42)
    assert end.final_message() == "custom done"
    assert mock_writer.frames == [], "the runtime sends the END, once every output has ended"


def test_end_defaults_to_progress_one_without_finish():
    emitter, _mock_writer = make_mock_emitter()
    end = emitter.end_frame()
    assert end.frame_type == FrameType.END
    assert end.final_progress() == pytest.approx(1.0)
    assert end.final_message() is None


# -----------------------------------------------------------------------
# Concurrency pools (see ``bifaci.pools``) — the runtime's admission
# substrate, shared-range TEST numbers with the Rust reference.
# -----------------------------------------------------------------------

POOL_CAP_A = "cap:pool-a"
POOL_CAP_B = "cap:pool-b"


def _pool_declarations(pools=None, capacities=None):
    from capdag.bifaci.pools import PoolDeclarations

    return PoolDeclarations(pools=pools or {}, capacities=capacities or {})


def _admitted_on_arrival(pools, pattern, request="req"):
    """A request for `pattern` arrives: whether it was admitted at once."""
    return pools.arrive(pattern, request) is None


# TEST1527: RuntimePools materializes one singleton per registered pattern,
# every declared shared pool, and `all` — and a declaration referencing a
# cap no handler serves is a hard cartridge-author error, never a silently
# ignored name.
def test_1527_runtime_pools_materialization_and_declaration_resolution():
    import pytest

    pools = RuntimePools(
        [POOL_CAP_A, POOL_CAP_B],
        _pool_declarations({"gpu": [POOL_CAP_A, POOL_CAP_B]}, {"gpu": 1}),
    )
    snapshot = pools.snapshot()
    assert len(snapshot) == 4, "two singletons + gpu + all"
    assert snapshot["gpu"].declared == 1
    assert len(snapshot["gpu"].caps) == 2
    assert snapshot["all"].caps == [POOL_CAP_A, POOL_CAP_B]
    assert pools.chain(POOL_CAP_A) == [POOL_CAP_A, "gpu", "all"]

    with pytest.raises(ValueError, match="cap:ghost"):
        RuntimePools([POOL_CAP_A], _pool_declarations({"gpu": ["cap:ghost"]}))


# TEST376: a request taken out of line — cancelled before its handler started —
# leaves the pools as if it had never queued: it held no slot, so nothing is
# released, and the request behind it is admitted when the slot frees, never
# stranded behind a waiter that is gone. A request that is not in line is not
# found.
def test_376_a_request_taken_out_of_line_strands_nobody():
    pools = RuntimePools([POOL_CAP_A], _pool_declarations(None, {POOL_CAP_A: 1}))
    assert _admitted_on_arrival(pools, POOL_CAP_A, "running")
    assert pools.arrive(POOL_CAP_A, "cancelled") == 1
    assert pools.arrive(POOL_CAP_A, "behind") == 2

    assert pools.remove_queued(lambda request: request == "cancelled") == "cancelled"
    assert pools.remove_queued(lambda request: request == "cancelled") is None, "it is out of line"
    assert pools.remove_queued(lambda request: request == "running") is None, \
        "a request that holds a slot is not in line"
    assert pools.snapshot()[POOL_CAP_A].queued == 1, "only the request behind it still waits"
    assert pools.admit_next() is None, "the slot is still held"

    pools.release(POOL_CAP_A)
    assert pools.admit_next() == (POOL_CAP_A, "behind"), "the request behind is admitted"
    assert pools.admit_next() is None


# TEST1528: singleton queues are ISOLATED — saturating one cap queues its
# requests without touching a sibling cap's admission, and a release admits
# the queued request.
def test_1528_singleton_queue_isolation():
    pools = RuntimePools(
        [POOL_CAP_A, POOL_CAP_B], _pool_declarations(None, {POOL_CAP_A: 1})
    )
    assert _admitted_on_arrival(pools, POOL_CAP_A), "first dispatch admits"
    assert pools.arrive(POOL_CAP_A, "req-a") == 1, \
        "singleton capacity 1 is full; queue position is 1-based"
    assert _admitted_on_arrival(pools, POOL_CAP_B), "a saturated sibling must not block this cap"
    assert pools.admit_next() is None, "nothing admissible while the singleton is full"
    pools.release(POOL_CAP_A)
    admitted = pools.admit_next()
    assert admitted is not None, "the release must admit the queued request"
    assert admitted == (POOL_CAP_A, "req-a")


# TEST1529: admission across a shared pool's members on release is
# arrival-ordered by the GLOBAL ticket — never cap-biased.
def test_1529_shared_pool_release_admits_in_global_arrival_order():
    pools = RuntimePools(
        [POOL_CAP_A, POOL_CAP_B],
        _pool_declarations({"gpu": [POOL_CAP_A, POOL_CAP_B]}, {"gpu": 1}),
    )
    assert _admitted_on_arrival(pools, POOL_CAP_A), "gpu slot taken"
    # B arrives before A — the order of arrival must be remembered even
    # though "cap:pool-a" sorts first.
    assert pools.arrive(POOL_CAP_B, "req-b") == 1
    assert pools.arrive(POOL_CAP_A, "req-a") == 1, \
        "a position is among the requests waiting on the same cap"
    pools.release(POOL_CAP_A)
    first = pools.admit_next()
    assert first is not None and first[0] == POOL_CAP_B, "arrival order, not cap order"
    assert pools.admit_next() is None, "gpu capacity 1 admits exactly one"


# TEST1530: the operator's desired batch applies atomically — one unknown
# pool refuses the WHOLE batch (nothing half-applied), a valid batch
# rewrites `configured` and admission follows immediately.
def test_1530_apply_desired_is_atomic_and_immediate():
    import pytest

    pools = RuntimePools([POOL_CAP_A], _pool_declarations(None, {POOL_CAP_A: 1}))
    with pytest.raises(ValueError, match="ghost"):
        pools.apply_desired({POOL_CAP_A: 3, "ghost": 1})
    assert pools.snapshot()[POOL_CAP_A].configured == 1, "a refused batch applies NOTHING"

    pools.apply_desired({POOL_CAP_A: 2})
    assert _admitted_on_arrival(pools, POOL_CAP_A)
    assert _admitted_on_arrival(pools, POOL_CAP_A), "raise admits immediately"
    assert not _admitted_on_arrival(pools, POOL_CAP_A), "raised bound still bounds"


# TEST1531: `available` is the cartridge's self-report — effective =
# min(configured, available) — and the snapshot counts a waiter on its own
# singleton AND on every chain pool actually blocking it.
def test_1531_available_self_report_and_snapshot_queued_attribution():
    import pytest

    pools = RuntimePools(
        [POOL_CAP_A, POOL_CAP_B],
        _pool_declarations({"gpu": [POOL_CAP_A, POOL_CAP_B]}, {"gpu": 2}),
    )
    # Self-limit gpu to 1 (model loading): effective = min(2, 1) = 1.
    pools.set_available("gpu", 1)
    assert _admitted_on_arrival(pools, POOL_CAP_A)
    assert pools.arrive(POOL_CAP_B, "req-b") == 1, "the self-report must bound admission"

    snapshot = pools.snapshot()
    assert snapshot["gpu"].available == 1
    assert snapshot[POOL_CAP_B].queued == 1, "a waiter always counts on its own singleton"
    assert snapshot["gpu"].queued == 1, "the full shared pool owns the queued count"
    assert snapshot["all"].queued == 0, "an unlimited chain pool blocks nobody"

    pools.set_available("gpu", 0)
    assert pools.admit_next() == (POOL_CAP_B, "req-b"), \
        "clearing the self-limit (0 = unlimited) restores min(configured, inf) = 2: the request it held back goes"
    with pytest.raises(ValueError, match="cap:ghost"):
        pools.set_available("cap:ghost", 1)


def test_protocol_drops_snapshot_starts_empty():
    runtime = CartridgeRuntime(VALID_MANIFEST.encode('utf-8'))
    snap = runtime.protocol_drops()
    assert snap.total == 0


# =============================================================================
# LIVE INPUT MODEL parity tests (protocol v4, L16) — mirror capdag Rust's
# src/bifaci/cartridge_runtime.rs test7070/test7073/test1300/test1301/test1302.
# `demux_multi_stream` delivers InputStream items incrementally as raw wire
# frames arrive — never buffered to completion — and item-granular sequence
# reassembly (SeqReassembly) turns multi-fragment RFC-8742 items back into
# exactly one delivered item per emit_list_item() call.
# =============================================================================

def _seq_mk_chunk(rid, stream_id, i):
    payload = cbor2.dumps(bytes([i & 0xFF]))
    checksum = compute_checksum(payload)
    return Frame.chunk(rid, stream_id, i, payload, i, checksum)


# TEST7070: An unbounded input stream is consumed live — the handler observes early items while the producer is still emitting, and the stream reports itself unbounded.
def test_7070_unbounded_input_consumed_live():
    rid = MessageId.new_uuid()
    raw = queue.Queue()

    # Announce an UNBOUNDED stream and send only the first item.
    raw.put(Frame.stream_start_unbounded(rid, "live", "media:enc=utf8", True))
    raw.put(_seq_mk_chunk(rid, "live", 0))

    package = demux_multi_stream(raw)
    stream = package.recv()
    assert not isinstance(stream, Exception)
    assert stream.is_unbounded(), "STREAM_START flag must surface"

    # The handler receives item 0 while the producer has not produced item 1
    # — no buffering-to-completion (L16).
    item0 = stream.recv()
    assert not isinstance(item0, Exception)
    v0, _m0 = item0
    assert v0 == bytes([0])

    # Producer continues; consumer keeps up item by item.
    raw.put(_seq_mk_chunk(rid, "live", 1))
    item1 = stream.recv()
    v1, _m1 = item1
    assert v1 == bytes([1])

    # The unbounded stream still ENDS cleanly — no chunk_count promise.
    raw.put(Frame.stream_end_unbounded(rid, "live"))
    raw.put(Frame.end(rid, None))
    assert stream.recv() is None, "stream closes after STREAM_END"


# TEST7073: Buffering collectors refuse unbounded streams with a hard error instead of buffering without bound.
def test_7073_collect_refuses_unbounded_streams():
    def make_unbounded():
        q = queue.Queue()
        q.put((b"\x01", None))
        # Producer stays open — an unbounded collect would hang forever;
        # the guard must reject BEFORE consuming.
        stream = InputStream(
            media_urn="media:enc=utf8", stream_meta=None, q=q, unbounded=True, grants=None,
        )
        return stream

    with pytest.raises(StreamError) as exc_info:
        make_unbounded().collect_bytes()
    assert "unbounded" in str(exc_info.value)

    with pytest.raises(StreamError) as exc_info:
        make_unbounded().collect_items()
    assert "unbounded" in str(exc_info.value)

    with pytest.raises(StreamError) as exc_info:
        make_unbounded().collect_value()
    assert "unbounded" in str(exc_info.value)


# TEST1300: A sequence item CBOR-encoded once and split across multiple CHUNK frames (the emit_list_item framing) reassembles into exactly one delivered item carrying the first fragment's per-item metadata.
def test_1300_sequence_item_fragments_reassemble_into_one_item():
    rid = MessageId.new_uuid()
    raw = queue.Queue()

    # One large item, encoded once, then fragmented — exactly what
    # emit_list_item does for an item bigger than max_chunk. Per-frame
    # decoding of any fragment fails to decode as a complete CBOR value,
    # which is how cap→cap forwarding of rendered page images broke.
    item_bytes = bytes(i % 251 for i in range(600_000))
    encoded = cbor2.dumps(item_bytes)
    assert len(encoded) > DEFAULT_MAX_CHUNK, "item must span multiple fragments"

    raw.put(Frame.stream_start(rid, "s1", "media:ext=png;image", True))

    item_meta = {"title": "page 1"}
    fragment_size = DEFAULT_MAX_CHUNK
    n_frames = 0
    for offset in range(0, len(encoded), fragment_size):
        fragment = encoded[offset:offset + fragment_size]
        checksum = compute_checksum(fragment)
        frame = Frame.chunk(rid, "s1", n_frames, fragment, n_frames, checksum)
        # emit_list_item puts per-item meta on the FIRST fragment only.
        if n_frames == 0:
            frame.meta = dict(item_meta)
        raw.put(frame)
        n_frames += 1

    # A second, single-fragment item follows — reassembly must realign on
    # the item boundary, not swallow it into the first.
    second = cbor2.dumps(bytes([7, 7, 7]))
    checksum = compute_checksum(second)
    raw.put(Frame.chunk(rid, "s1", n_frames, second, n_frames, checksum))
    n_frames += 1
    raw.put(Frame.stream_end(rid, "s1", n_frames))
    raw.put(Frame.end(rid, None))

    package = demux_multi_stream(raw)
    stream = package.recv()

    v0, m0 = stream.recv()
    assert v0 == item_bytes, "fragments must reassemble into the original item"
    assert m0 == item_meta, "first fragment's meta rides the item"

    v1, m1 = stream.recv()
    assert v1 == bytes([7, 7, 7])
    assert m1 is None

    assert stream.recv() is None, "exactly two items"


# TEST1301: A sequence stream that ENDs mid-item (trailing fragment bytes that never complete a CBOR item) surfaces a hard decode error instead of silently dropping the partial item.
def test_1301_sequence_stream_truncated_mid_item_fails_hard():
    rid = MessageId.new_uuid()
    raw = queue.Queue()

    encoded = cbor2.dumps(bytes([42] * 4096))
    # Send only a strict prefix of the item, then STREAM_END.
    payload = encoded[:len(encoded) // 2]
    checksum = compute_checksum(payload)

    raw.put(Frame.stream_start(rid, "s1", "media:ext=png;image", True))
    raw.put(Frame.chunk(rid, "s1", 0, payload, 0, checksum))
    raw.put(Frame.stream_end(rid, "s1", 1))
    raw.put(Frame.end(rid, None))

    package = demux_multi_stream(raw)
    stream = package.recv()
    err = stream.recv()
    assert err is not None, "truncation must surface, not close silently"
    assert isinstance(err, Exception), "a partial item is an error"
    assert "mid-item" in str(err), f"expected truncation error, got: {err}"


# TEST1302: Continuation fragments of a multi-frame sequence item are credited back by the demux on arrival — the handler grants one frame per consumed item, so without fragment grants an item spanning more frames than the credit window could never finish arriving.
def test_1302_sequence_fragment_frames_are_credited_on_arrival():
    mock_writer = MockFrameWriter()
    sync_writer = SyncFrameWriter(mock_writer)
    rid = MessageId.new_uuid()
    raw = queue.Queue()

    # One item spanning 4 fragments against a credit window of 2: only
    # demux-side fragment grants keep the producer's window open.
    item_bytes = bytes([9] * (4 * 1024))
    encoded = cbor2.dumps(item_bytes)
    fragment_size = -(-len(encoded) // 4)  # ceil division

    raw.put(Frame.stream_start(rid, "s1", "media:ext=png;image", True))
    n_fragments = 0
    for offset in range(0, len(encoded), fragment_size):
        fragment = encoded[offset:offset + fragment_size]
        checksum = compute_checksum(fragment)
        raw.put(Frame.chunk(rid, "s1", n_fragments, fragment, n_fragments, checksum))
        n_fragments += 1
    assert n_fragments == 4
    raw.put(Frame.stream_end(rid, "s1", n_fragments))
    raw.put(Frame.end(rid, None))

    package = demux_multi_stream(
        raw, InputCreditContext(writer=sync_writer, rid=rid, xid=None, initial_credit=2),
    )
    stream = package.recv()
    v0, _m0 = stream.recv()
    assert v0 == item_bytes
    assert stream.recv() is None

    # Continuation fragments (all but the item's first frame) must have been
    # credited by the demux as they arrived: 3 immediate one-frame grants.
    # The item's own frame is granted by handler consumption.
    demux_granted = sum(
        f.credit_count() or 0 for f in mock_writer.frames if f.frame_type == FrameType.CREDIT
    )
    assert demux_granted >= n_fragments - 1, (
        f"expected at least {n_fragments - 1} fragment credits, saw {demux_granted}"
    )


class _RecordingEmitter:
    """Captures the side-channel calls a forwarding collector makes, so a test
    can assert WHAT was forwarded rather than merely that nothing blew up.

    The data-path methods are unused by forwarding and fail loudly if called,
    because a forwarding collector writing to the output stream would be a
    defect.
    """

    def __init__(self):
        self.progress_calls = []
        self.log_calls = []

    def start_unbounded(self, is_sequence):  # pragma: no cover - must not run
        raise AssertionError("not used by forwarding")

    def emit_cbor(self, value):  # pragma: no cover - must not run
        raise AssertionError("not used by forwarding")

    def write(self, data):  # pragma: no cover - must not run
        raise AssertionError("not used by forwarding")

    def emit_list_item(self, value):  # pragma: no cover - must not run
        raise AssertionError("not used by forwarding")

    def finish(self, progress, message):  # pragma: no cover - must not run
        raise AssertionError("not used by forwarding")

    def emit_log(self, level, attribution_class, message, arg_urn=None):
        self.log_calls.append((level, attribution_class, message, arg_urn))

    def progress(self, progress, message):
        self.progress_calls.append((progress, message))


# TEST7118: finite peer collection preserves source diagnostics instead of
# consuming them as data or dropping them. Progress is mapped into the caller's
# range and argument attribution survives byte-for-byte.
def test_7118_collect_bytes_forwarding_preserves_peer_side_channels():
    from capdag.bifaci.frame import compute_checksum

    req_id = MessageId.new_uuid()
    raw_queue = queue.Queue()

    raw_queue.put(Frame.progress(req_id, 0.5, "halfway"))
    raw_queue.put(
        Frame.log(req_id, "warn", AttributionClass.RESOURCE, "cache pressure", "media:model-spec")
    )

    raw_queue.put(Frame.stream_start(req_id, "s1", "media:test"))
    payload = cbor2.dumps("payload")
    raw_queue.put(Frame.chunk(req_id, "s1", 0, payload, 0, compute_checksum(payload)))
    raw_queue.put(Frame.stream_end(req_id, "s1", 1))
    raw_queue.put(Frame.end(req_id, None))
    raw_queue.put(None)

    emitter = _RecordingEmitter()
    result = demux_peer_response(raw_queue).collect_bytes_forwarding(emitter, 0.2, 0.4)
    assert result == b"payload"

    assert len(emitter.progress_calls) == 1, "expected exactly one forwarded progress"
    value, message = emitter.progress_calls[0]
    # 0.2 + 0.5*0.4 = 0.4 — the peer's midpoint mapped into the caller's slice.
    assert abs(value - 0.4) < 0.001, f"expected progress 0.4, got {value}"
    assert message == "halfway"

    assert len(emitter.log_calls) == 1, "expected exactly one forwarded diagnostic"
    level, attribution_class, log_message, arg_urn = emitter.log_calls[0]
    assert level == "warn"
    assert attribution_class == AttributionClass.RESOURCE, "the SOURCE's class must survive"
    assert arg_urn == "media:model-spec", "argument attribution must survive"


# TEST1949: a peer progress LOG with no numeric value FAILS HARD. Forwarding
# must not silently drop it or substitute a value — a malformed frame is an
# emitter defect and must surface as one, which is exactly the failure the
# engine raises for the same frame.
def test_1949_peer_progress_without_numeric_value_fails_hard():
    req_id = MessageId.new_uuid()
    raw_queue = queue.Queue()

    # level="progress" with no `progress` key — malformed at the emitter.
    malformed = Frame(FrameType.LOG, req_id)
    malformed.meta = {"level": "progress", "message": "no number here"}
    raw_queue.put(malformed)
    raw_queue.put(None)

    emitter = _RecordingEmitter()
    with pytest.raises(Exception) as excinfo:
        demux_peer_response(raw_queue).collect_bytes_forwarding(emitter, 0.0, 1.0)
    assert "progress" in str(excinfo.value), (
        f"the failure must name the missing progress value: {excinfo.value}"
    )
    assert not emitter.progress_calls and not emitter.log_calls, (
        "no frame may be emitted from a malformed peer frame"
    )


def _log_with_meta(rid, meta):
    """A LOG frame of rid whose meta is exactly meta, for the fixtures that
    carry what no frame constructor writes."""
    frame = Frame(FrameType.LOG, rid)
    frame.meta = dict(meta)
    return frame


def _forward_log(log):
    """Send log, then a one-chunk response, through a peer response the
    forwarding collector reads: what it returned (or the error it raised) and
    the emitter it forwarded to."""
    from capdag.bifaci.frame import compute_checksum

    rid = log.id
    raw_queue = queue.Queue()
    raw_queue.put(log)
    raw_queue.put(Frame.stream_start(rid, "s1", "media:enc=utf8"))
    payload = cbor2.dumps("payload")
    raw_queue.put(Frame.chunk(rid, "s1", 0, payload, 0, compute_checksum(payload)))
    raw_queue.put(Frame.stream_end(rid, "s1", 1))
    raw_queue.put(Frame.end(rid, None))
    raw_queue.put(None)
    emitter = _RecordingEmitter()
    try:
        return demux_peer_response(raw_queue).collect_bytes_forwarding(emitter, 0.0, 1.0), emitter
    except PeerResponseError as error:
        return error, emitter


# TEST7390: a progress LOG may carry an empty message, or none: either is
# taken as an empty message and moves the progress.
def test_7390_a_progress_log_may_carry_an_empty_message():
    rid = MessageId.new_uuid()
    for fixture, log in [
        ("empty", Frame.progress(rid, 0.5, "")),
        ("absent", _log_with_meta(rid, {"level": "progress", "progress": 0.5})),
    ]:
        collected, emitter = _forward_log(log)
        assert collected == b"payload", f"{fixture}: {collected}"
        assert emitter.progress_calls == [(0.5, "")], f"{fixture}: {emitter.progress_calls}"
        assert not emitter.log_calls, f"{fixture}: progress is never a diagnostic"


# TEST7391: a progress LOG whose value is absent, NaN or outside [0, 1] is
# refused, whatever its message, naming the value; nothing is clamped.
def test_7391_a_progress_log_needs_a_value_within_whole():
    rid = MessageId.new_uuid()
    for value, named in [
        (None, "`progress` value is absent"),
        (float("nan"), "`progress` value is NaN, outside [0, 1]"),
        (1.7, "`progress` value is 1.7, outside [0, 1]"),
        (-0.2, "`progress` value is -0.2, outside [0, 1]"),
    ]:
        for message in ["working", "", None]:
            meta = {"level": "progress"}
            if value is not None:
                meta["progress"] = value
            if message is not None:
                meta["message"] = message
            refused, emitter = _forward_log(_log_with_meta(rid, meta))
            assert isinstance(refused, PeerResponseError) and named in str(refused), (
                f"{value} {message!r}: the refusal names the value: {refused}"
            )
            assert not emitter.progress_calls, f"{value} {message!r}: nothing moves"


# TEST7392: a LOG other than progress must carry a non-empty message: one
# with an empty message, or none, is refused.
def test_7392_a_diagnostic_log_needs_a_message():
    rid = MessageId.new_uuid()
    header = {"level": "info", "attribution_class": AttributionClass.INTERNAL.as_str()}
    for fixture, meta, named in [
        ("empty", {**header, "message": ""}, "a LOG at level 'info' whose message is empty"),
        ("absent", header, "a LOG at level 'info' with no text message"),
    ]:
        refused, emitter = _forward_log(_log_with_meta(rid, meta))
        assert isinstance(refused, PeerResponseError) and named in str(refused), (
            f"{fixture}: {refused}"
        )
        assert not emitter.log_calls, f"{fixture}: nothing is logged"


# TEST7393: a progress LOG carries no attribution, a LOG other than progress
# carries no progress value, and every LOG has a non-empty level: a LOG that
# breaks one is refused, naming the field.
def test_7393_a_log_is_refused_for_a_field_its_kind_does_not_carry():
    rid = MessageId.new_uuid()
    internal = AttributionClass.INTERNAL.as_str()
    progress = {"level": "progress", "progress": 0.5, "message": "working"}
    diagnostic = {"level": "info", "message": "careful", "attribution_class": internal}
    for fixture, meta, named in [
        ("progress with a class", {**progress, "attribution_class": internal},
         "a progress LOG that carries `attribution_class`"),
        ("progress with an argument", {**progress, "arg_urn": "media:pdf"},
         "a progress LOG that carries `arg_urn`"),
        ("a diagnostic with a progress value", {**diagnostic, "progress": 0.5},
         "a LOG at level 'info' that carries a `progress` value"),
        ("a diagnostic with an empty argument", {**diagnostic, "arg_urn": ""},
         "a LOG at level 'info' with no valid attribution: diagnostic arg_urn must not be empty"),
        ("a diagnostic with an unknown class", {**diagnostic, "attribution_class": "nobody"},
         "a LOG at level 'info' with no valid attribution: unknown attribution_class 'nobody'"),
        ("an empty level", {**diagnostic, "level": ""}, "a LOG frame whose level is empty"),
    ]:
        refused, emitter = _forward_log(_log_with_meta(rid, meta))
        assert isinstance(refused, PeerResponseError) and named in str(refused), (
            f"{fixture}: {refused}"
        )
        assert not emitter.log_calls and not emitter.progress_calls, f"{fixture}: nothing moves"
    collected, emitter = _forward_log(_log_with_meta(rid, diagnostic))
    assert collected == b"payload", "a well-formed diagnostic is taken"
    assert len(emitter.log_calls) == 1, "a well-formed diagnostic is forwarded"


# TEST7394: a handler's progress is clamped to [0, 1] before it is sent, by
# the output stream and its progress sender; a progress of NaN is refused,
# naming it, and sends nothing.
def test_7394_a_sent_progress_is_clamped_and_nan_is_refused():
    emitter, mock_writer = make_mock_emitter()
    ps = emitter.progress_sender()
    sends = [
        (emitter.progress, 1.0000001, "a hair past", 1.0),
        (emitter.progress, 1.7, "past the end", 1.0),
        (emitter.progress, -0.5, "", 0.0),
        (ps.progress, float("inf"), "unbounded", 1.0),
        (ps.progress, 0.25, "a quarter", 0.25),
    ]
    for send, value, message, _ in sends:
        send(value, message)
    for send in (emitter.progress, ps.progress):
        with pytest.raises(ValueError, match="progress of NaN"):
            send(float("nan"), "nothing")
    records = [f.log_record() for f in mock_writer.frames if f.frame_type == FrameType.LOG]
    assert [(r.is_progress, r.progress, r.message) for r in records] == [
        (True, expected, message) for _, _, message, expected in sends
    ], "each value is sent clamped, and a refused one never"


# ---------------------------------------------------------------------------
# Reading piped stdin.
#
# Every stdin test above hands `_extract_arg_value` a `stdin_data` argument
# directly, which is why the reader that PRODUCES that argument went wrong
# unnoticed: nothing exercised it. It asked `select.select()` whether stdin was
# ready, and on Windows `select` accepts only sockets — a pipe raises OSError,
# which a bare `except (OSError, IOError): return None` turned into "nothing
# was piped".
#
# So on Windows every Python cartridge silently believed it had been given no
# input. The cap's required argument was never filled and the runtime refused
# with `MissingArgumentError`, naming an argument the caller had supplied,
# before the handler was ever reached. Rust and Go passed the same case, which
# is what a mirror divergence looks like from the outside.
#
# These run the reader against a real redirected stdin on every platform, so
# the Windows-only failure is reproducible from a mac.
# ---------------------------------------------------------------------------


def _reader_with_stdin(monkeypatch, stream):
    """The runtime's stdin reader, pointed at a stream of our choosing."""
    monkeypatch.setattr(sys, "stdin", stream)
    manifest = create_test_manifest("TestCartridge", "1.0.0", "Test", [])
    return CartridgeRuntime.with_manifest(manifest)._read_stdin_if_available()


class _PipedStdin:
    """Redirected stdin, as a shell pipe presents it: not a tty, with bytes."""

    def __init__(self, data: bytes) -> None:
        self.buffer = io.BytesIO(data)

    def isatty(self) -> bool:
        return False


class _TerminalStdin:
    """An interactive terminal: nothing was piped, and reading would block."""

    def __init__(self) -> None:
        self.buffer = io.BytesIO(b"nobody typed this")

    def isatty(self) -> bool:
        return True


# TEST11866: piped stdin is read, without asking whether it is "ready".
#
# Readiness is not the question — existence is. `select` answers the first, is
# unavailable for pipes on Windows, and reports "not ready" on every platform
# for a producer that has not written its first byte yet.
def test_11866_piped_stdin_is_read(monkeypatch):
    assert _reader_with_stdin(monkeypatch, _PipedStdin(b"I love this")) == b"I love this"


# TEST11867: a terminal means nothing was piped.
#
# The one case that must NOT read: there is no producer, and reading blocks on
# a person who is not there to type.
def test_11867_a_terminal_is_not_input(monkeypatch):
    assert _reader_with_stdin(monkeypatch, _TerminalStdin()) is None


# TEST11868: an empty pipe is no input, not empty input.
#
# `cartridge < /dev/null` is a caller who supplied nothing. Returning b"" would
# fill a required argument with emptiness and take the cap past the check that
# exists to catch exactly that.
def test_11868_an_empty_pipe_is_no_input(monkeypatch):
    assert _reader_with_stdin(monkeypatch, _PipedStdin(b"")) is None


# TEST11869: the reader never consults `select`.
#
# The regression guard, and the only one that reproduces the Windows failure on
# a mac: `select` on a pipe works on POSIX and raises on Windows, so a test
# that merely checked the RESULT would pass here with the bug still present.
# What is asserted is that the code path does not go near it.
def test_11869_stdin_is_not_gated_on_select(monkeypatch):
    import select as _select

    def refuse(*args, **kwargs):
        raise AssertionError(
            "the stdin reader called select(); on Windows this raises OSError "
            "for a pipe, and catching that reports piped input as absent"
        )

    monkeypatch.setattr(_select, "select", refuse)
    assert _reader_with_stdin(monkeypatch, _PipedStdin(b"still read")) == b"still read"


# TEST11870: a read error is raised, not reported as "no input".
#
# The blanket `except (OSError, IOError): return None` is what made the Windows
# bug invisible. A stdin that genuinely cannot be read is a fault to surface —
# reporting it as "the caller supplied nothing" sends the diagnosis to the
# caller's command line, which is where a whole day went.
def test_11870_a_read_error_surfaces(monkeypatch):
    class _Broken:
        def isatty(self):
            return False

        @property
        def buffer(self):
            class _Fails:
                def read(self_inner):
                    raise OSError("stdin is not readable")
            return _Fails()

    with pytest.raises(OSError, match="not readable"):
        _reader_with_stdin(monkeypatch, _Broken())


# ---------------------------------------------------------------------------
# The emitter contract, in both modes.
#
# `OutputStream.start` sends STREAM_START carrying whole-stream metadata, and
# handlers call it to propagate their input's provenance across a hop — which
# is the documented thing for a handler to do. `CliStreamEmitter` simply did
# not have the method.
#
# So every such handler died in CLI mode with `'CliStreamEmitter' object has no
# attribute 'start'`, raised as a HandlerError, which reads as the handler
# being at fault. The reference has one `OutputStream` used by both modes and
# could not have this bug; the Python mirror split the two and gave the method
# to one of them.
#
# The guard is not "does CliStreamEmitter have a start" — that is a test
# somebody satisfies with a no-op that then drifts. It is that the two emitters
# offer the SAME surface, so a method added to one is noticed on the other.
# ---------------------------------------------------------------------------


# TEST11881: the CLI emitter offers everything the streaming emitter does.
#
# Found by reflection rather than by a list written here, so a method added to
# the frame-mode emitter tomorrow fails this until CLI mode has an answer for
# it — which is exactly what did not happen for `start`.
def test_11881_both_emitters_offer_the_same_surface():
    from capdag.bifaci.cartridge_runtime import CliStreamEmitter, StreamEmitter

    def surface(kind) -> set:
        return {
            name for name in dir(kind)
            if not name.startswith("_") and callable(getattr(kind, name, None))
        }

    streaming = surface(StreamEmitter)
    cli = surface(CliStreamEmitter)

    missing = streaming - cli
    assert not missing, (
        f"CliStreamEmitter is missing {sorted(missing)}. A handler calling one "
        f"of these works in frame mode and dies in CLI mode with an "
        f"AttributeError reported as a HandlerError — which is what happened "
        f"to `start`. CLI mode may have nothing to transmit for a method, and "
        f"it still has to answer it."
    )


# TEST11882: `start` carries stream metadata without a stream to carry it on.
#
# CLI output goes straight to stdout as bytes: there is no envelope for meta to
# travel in, and nothing is transmitted. That is not the same as having no
# method — a handler propagating its input's provenance must work in both
# modes, and in CLI mode the propagation is simply a no-op.
def test_11882_cli_start_accepts_what_a_handler_propagates():
    from capdag.bifaci.cartridge_runtime import CliStreamEmitter

    emitter = CliStreamEmitter()
    emitter.start(is_sequence=True, meta={"title": "a thing", "source": "upstream"})
    emitter.start_unbounded(is_sequence=False, meta=None)


# TEST11883: a start after the first emission is refused, in CLI mode too.
#
# Frame mode cannot accept one — STREAM_START after a CHUNK is a malformed
# stream — and a CLI mode that shrugged would let the defect through on the
# platform it is easiest to test on, to be found in frame mode on another day
# by somebody else.
def test_11883_cli_start_after_output_is_refused(capsysbinary):
    from capdag.bifaci.cartridge_runtime import (
        CliStreamEmitter,
        RuntimeError as _RuntimeError,
    )

    emitter = CliStreamEmitter()
    emitter.emit_cbor(b"already out")

    with pytest.raises(_RuntimeError) as refused:
        emitter.start()
    assert "before" in str(refused.value) or "precede" in str(refused.value)


# TEST11884: writing raw bytes counts as having emitted.
#
# `write` is the other path to stdout. A start-ordering check that only knew
# about `emit_cbor` would accept a start after raw output, which is the same
# malformed order by a different route.
def test_11884_raw_write_also_starts_the_output(capsysbinary):
    from capdag.bifaci.cartridge_runtime import (
        CliStreamEmitter,
        RuntimeError as _RuntimeError,
    )

    emitter = CliStreamEmitter()
    emitter.write(b"raw")

    with pytest.raises(_RuntimeError):
        emitter.start()


def _chunk(rid, stream_id, value, index=0):
    payload = cbor2.dumps(value)
    return Frame.chunk(rid, stream_id, index, payload, index, compute_checksum(payload))


# TEST351: frames cut short before their END are an error, not a stream that
# finished. A cancel stops the request's input, and the demux took the stopped
# input for the end of every stream: a handler saw its input end normally and
# answered with whatever part had arrived. A peer response cut short the same
# way read as a complete response.
def test_351_frames_cut_short_are_an_error():
    rid = MessageId.new_uuid()

    # A request's input, stopped mid-stream (the runtime's None).
    raw = queue.Queue()
    raw.put(Frame.stream_start(rid, "arg0", "media:enc=utf8"))
    raw.put(_chunk(rid, "arg0", b"part"))
    package = demux_multi_stream(raw)
    stream = package.recv()
    assert stream.recv_data() == b"part"
    raw.put(None)
    assert isinstance(stream.recv_data(), StreamAbandoned), "an open stream whose input stopped errors"
    assert isinstance(package.recv(), StreamAbandoned), "and so does the package"

    # The same input with its END is a stream that finished.
    raw = queue.Queue()
    for frame in (
        Frame.stream_start(rid, "arg0", "media:enc=utf8"),
        _chunk(rid, "arg0", b"part"),
        Frame.stream_end(rid, "arg0", 1),
        Frame.end(rid),
    ):
        raw.put(frame)
    package = demux_multi_stream(raw)
    stream = package.recv()
    assert stream.recv_data() == b"part"
    assert stream.recv_data() is None, "a stream that reached STREAM_END ends"
    assert package.recv() is None, "an input that reached END ends"

    # A peer response, stopped before its END.
    raw = queue.Queue()
    raw.put(Frame.stream_start(rid, "r", "media:enc=utf8"))
    raw.put(_chunk(rid, "r", b"part"))
    raw.put(None)
    response = demux_peer_response(raw)
    first = response.recv()
    assert first.is_data and first.data_error is None, "the part that arrived is delivered"
    cut = response.recv()
    assert cut.is_data and isinstance(cut.data_error, StreamAbandoned), "a peer response cut short errors"
    assert response.recv() is None

    # A peer response that reached its END is complete.
    raw = queue.Queue()
    for frame in (
        Frame.stream_start(rid, "r", "media:enc=utf8"),
        _chunk(rid, "r", b"part"),
        Frame.stream_end(rid, "r", 1),
        Frame.end(rid),
        None,
    ):
        raw.put(frame)
    response = demux_peer_response(raw)
    assert response.recv().data_error is None
    assert response.recv() is None, "nothing follows a response that ended"


# TEST373: a request's terminal is claimed exactly once, by its handler or by
# a cancel. Both used to send: a handler finishing just as a cancel arrived had
# its END followed by the cancel's ERR. Whoever claims first ends the request,
# however many try at once.
def test_373_a_terminal_is_claimed_exactly_once():
    for _ in range(200):
        claim = TerminalClaim()
        barrier = threading.Barrier(2)
        handler_won = []

        def handler():
            barrier.wait()
            handler_won.append(claim.for_handler())

        thread = threading.Thread(target=handler)
        thread.start()
        barrier.wait()
        cancel_won = claim.for_cancel()
        thread.join()
        assert handler_won[0] != cancel_won, "exactly one of them ends the request"
        assert not claim.for_handler() and not claim.for_cancel(), "and nobody after"


def _responder_with_no_pools() -> HeartbeatResponder:
    """A responder over real pools (none declared), as a started cartridge has."""
    from capdag.bifaci.pools import PoolDeclarations
    return HeartbeatResponder(
        RuntimePools([], PoolDeclarations()),
        threading.Lock(),
        DropCounters(),
        StragglerCounters(),
        lambda: 7,
    )


def _reader_under_test():
    """The frame reader between two pipes, as the runtime runs it between stdin
    and stdout: the host's writer and the file it writes into, the host's
    reader of what the cartridge wrote, and the reader's feed."""
    import os
    from capdag.bifaci.io import FrameReader, FrameWriter
    in_r, in_w = os.pipe()
    out_r, out_w = os.pipe()
    host_in = os.fdopen(in_w, "wb")
    writer = SyncFrameWriter(FrameWriter(os.fdopen(out_w, "wb")))
    feed = spawn_frame_reader(FrameReader(os.fdopen(in_r, "rb")), _responder_with_no_pools(), writer)
    return FrameWriter(host_in), host_in, FrameReader(os.fdopen(out_r, "rb")), feed


# TEST12647: A heartbeat is answered while the main loop takes nothing — the reader's thread answers it by itself. A cartridge whose main loop waited (on a handler slow to take a peer call's answer) stopped answering, and was declared dead in the middle of correct work.
def test_12647_heartbeat_is_answered_without_the_main_loop():
    host_writer, host_in, host_reader, feed = _reader_under_test()
    try:
        probe = MessageId.new_uuid()
        # Nothing takes from the feed from here on: whatever answers, it is
        # not the main loop.
        host_writer.write(Frame.heartbeat(probe))

        replies: "queue.Queue" = queue.Queue()
        threading.Thread(target=lambda: replies.put(host_reader.read()), daemon=True).start()
        reply = replies.get(timeout=5)
        assert reply.frame_type == FrameType.HEARTBEAT
        assert reply.id == probe, "the reply is to the probe that was sent"
        from capdag.bifaci.pools import META_POOLS
        assert META_POOLS in reply.meta, "the pool state rides every reply; the host refuses one without it"
        assert reply.meta["overruns_total"] == 7

        # And the main loop is still told, so that it turns and admits.
        passed_on = feed.next()
        assert passed_on.frame_type == FrameType.HEARTBEAT
        assert passed_on.id == probe
    finally:
        host_in.close()


# TEST12648: Every other frame goes to the main loop untouched and in order, and nothing is written for it; the end of input ends the reader and closes the loop's channel.
def test_12648_other_frames_reach_the_loop_in_order_and_eof_closes_it():
    host_writer, host_in, host_reader, feed = _reader_under_test()
    written: "queue.Queue" = queue.Queue()

    def _drain():
        while True:
            try:
                frame = host_reader.read()
            except Exception:
                return
            if frame is None:
                return
            written.put(frame)

    threading.Thread(target=_drain, daemon=True).start()

    first, second = MessageId.new_uuid(), MessageId.new_uuid()
    host_writer.write(Frame.end(first))
    host_writer.write(Frame.heartbeat(MessageId.new_uuid()))
    host_writer.write(Frame.end(second))
    host_in.close()  # the host closes its end

    seen = []
    while True:
        frame = feed.next()
        if frame is None:
            break
        seen.append(frame)
    assert [f.frame_type for f in seen] == [FrameType.END, FrameType.HEARTBEAT, FrameType.END], \
        "in the order the host sent them"
    assert seen[0].id == first
    assert seen[2].id == second
    feed.thread.join(timeout=5)
    assert not feed.thread.is_alive(), "the reader's thread ends at the end of input"

    reply = written.get(timeout=5)
    assert reply.frame_type == FrameType.HEARTBEAT, "one reply, to the one heartbeat"
    with pytest.raises(queue.Empty):
        written.get(timeout=0.2)  # and nothing for the others
