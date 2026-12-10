"""Tests for the outputs a request answers on: one stream per output its cap
declares, the main one naming none and every other naming the output it is."""

import queue
import uuid

import cbor2
import pytest
from ops import DryContext, Op, OpMetadata, WetContext

from capdag.bifaci.cartridge_runtime import (
    CartridgeRuntime,
    CliStreamEmitter,
    _definition_for,
    HandlerError,
    NoPeerInvoker,
    PeerCall,
    PeerInvokerImpl,
    PeerResponseError,
    Request,
    ResponseOutputs,
    StreamError,
    SyncFrameWriter,
    ThreadSafeEmitter,
    UnknownOutputError,
    WET_KEY_REQUEST,
    demux_multi_stream,
    demux_peer_response,
    derive_response_media,
    dispatch_op,
)
from capdag.bifaci.frame import Frame, FrameType, MessageId, compute_checksum
from capdag.bifaci.io import ProtocolError
from capdag.bifaci.manifest import CapManifest, default_group
from capdag.cap.caller import CapArgumentValue
from capdag.cap.definition import Cap, CapArg, CapOutput, StdinSource
from capdag.cap.validation import validate_cap_definition
from capdag.standard.caps import identity_cap
from capdag.urn.cap_urn import CapUrn
from capdag.urn.media_urn import MediaUrn

SERIES = "media:enc=utf8;series"
FIT = "media:enc=utf8;fmt=json;record;regression"
RESIDUALS = "media:enc=utf8;fmt=json;list;record;residual"
NOTE = "media:enc=utf8;note"
REJECTED = "media:enc=utf8;rejected"



def _full_network():
    """A network handle under `full`, for handlers run directly by tests."""
    from capdag.bifaci.cartridge_runtime import NetworkAccess
    from capdag.bifaci.policy import HostPolicy, LivePolicy, NetworkPolicy

    return NetworkAccess(LivePolicy(HostPolicy(NetworkPolicy.FULL)))

def _regress_cap() -> Cap:
    """A cap with four outputs: the main one, a required sequence, an optional
    one, and an optional one that carries the input's type unchanged."""
    cap = Cap(CapUrn.from_string(f'cap:in="{SERIES}";regress;out="{FIT}"'), "Regress", ["regress"])
    cap.add_arg(CapArg(SERIES, "series", True, [StdinSource(SERIES)]))
    # The main output is not the first declared: it is found by its URN.
    residuals = CapOutput(RESIDUALS, "residuals", "Residuals")
    residuals.is_sequence = True
    cap.add_output(residuals)
    cap.add_output(CapOutput(FIT, "fit", "The fit"))
    cap.add_output(CapOutput(NOTE, "note", "A note").as_optional(True))
    cap.add_output(CapOutput(REJECTED, "rejected", "Rejected input").as_optional(True).carrying_input())
    validate_cap_definition(cap)
    return cap


def _manifest(cap: Cap) -> CapManifest:
    return CapManifest(
        name="Regress",
        version="1.0.0",
        channel="release",
        registry_url=None,
        description="Test",
        cap_groups=[default_group([identity_cap(), cap])],
    )


class _Recorder:
    """A frame writer that keeps every frame it is given."""

    def __init__(self):
        self.frames = []
        self.limits = None

    def write(self, frame):
        self.frames.append(frame)

    def set_limits(self, limits):
        self.limits = limits


def _defined(cap_urn: str) -> CapManifest:
    """A manifest whose one cap besides identity is `cap_urn`, taking its
    `in=` and declaring its `out=` as one required value (no output when
    `out=` is void)."""
    urn = CapUrn.from_string(cap_urn)
    void = MediaUrn.from_string("media:void")
    cap = Cap(urn, "Defined", ["defined"])
    if not MediaUrn.from_string(str(urn.in_spec())).is_equivalent(void):
        cap.add_arg(CapArg(str(urn.in_spec()), "input", True, [StdinSource(str(urn.in_spec()))]))
    if not MediaUrn.from_string(str(urn.out_spec())).is_equivalent(void):
        cap.add_output(CapOutput(str(urn.out_spec()), "output", "What it makes"))
    return CapManifest(
        name="Defined",
        version="1.0.0",
        channel="release",
        registry_url=None,
        description="Test",
        cap_groups=[default_group([identity_cap(), cap])],
    )


def _recorded_outputs(cap_urn: str, manifest: CapManifest):
    """The outputs of `cap_urn`, served with the definition the runtime serves
    it with for `manifest`, on streams that record every frame they send."""
    recorder = _Recorder()
    writer = SyncFrameWriter(recorder)
    rid = MessageId.new_uuid()
    definition = _definition_for(manifest, CapUrn.from_string(cap_urn))
    assert definition is not None, f"'{cap_urn}' has a definition to be served with"
    outputs = ResponseOutputs.for_cap(
        cap_urn, definition, manifest.name,
        lambda label: ThreadSafeEmitter(writer, rid, str(uuid.uuid4()), label),
    )
    return outputs, recorder.frames


def _starts(frames):
    """(output named, media label, is_sequence, stream id) of every STREAM_START sent."""
    return [
        (frame.output, frame.media_urn or "", frame.is_sequence, frame.stream_id or "")
        for frame in frames
        if frame.frame_type == FrameType.STREAM_START
    ]


def _empty_input():
    frames: queue.Queue = queue.Queue()
    frames.put(Frame.end(MessageId.new_uuid(), None))
    return demux_multi_stream(frames)


# TEST7273: a handler may state what an output gave, inside what the output
# declares, before its stream starts. A declared cap's main output takes a
# label inside its declared out=, read complete, and its STREAM_START carries
# it; another output takes one inside its own URN, read complete. A label outside the output,
# one stated after the stream started, one on the main output of an
# effect=none cap and one on an output that carries the input are each
# refused, naming the stream's default label and the label stated.
def test_7273_a_handler_states_what_an_output_gave_inside_what_it_declares():
    declared_out = MediaUrn.from_string("media:enc=utf8;fmt=json;?list;?record")
    save = f'cap:in="media:enc=utf8;fmt=json;!ext";save;out="{declared_out}"'
    list_of_records = MediaUrn.from_string("media:enc=utf8;fmt=json;list;record")
    yaml = MediaUrn.from_string("media:enc=utf8;fmt=yaml")

    def refusal(stream, media):
        with pytest.raises(HandlerError) as refused:
            stream.label(media)
        return str(refused.value)

    # Inside the declared output: the stream opens with the stated label.
    outputs, frames = _recorded_outputs(save, _defined(save))
    outputs.main().label(list_of_records)
    outputs.main().start(False, None)
    assert _starts(frames)[0][1] == str(list_of_records)
    # Once the stream has started, its label is said.
    after = refusal(outputs.main(), list_of_records)
    assert "before the stream starts" in after and str(list_of_records) in after, after

    # Unstated, the stream opens with its default: the declared output.
    outputs, frames = _recorded_outputs(save, _defined(save))
    outputs.main().start(False, None)
    assert _starts(frames)[0][1] == str(declared_out)

    # Outside the declared output: refused, naming both, and nothing sent.
    outputs, frames = _recorded_outputs(save, _defined(save))
    outside = refusal(outputs.main(), yaml)
    assert str(yaml) in outside and str(declared_out) in outside, outside
    # A tag the declared output does not say, read complete, is outside it.
    refusal(outputs.main(), MediaUrn.from_string("media:enc=utf8;fmt=json;record;table"))
    outputs.main().start(False, None)
    assert _starts(frames)[0][1] == str(declared_out), "a refused label is not kept"

    # The main output of an effect=none cap is what it was sent.
    tidy = 'cap:effect=none;in="media:enc=utf8;fmt=json";tidy;out="media:enc=utf8;fmt=json"'
    outputs, _ = _recorded_outputs(tidy, _defined(tidy))
    fixed = refusal(outputs.main(), list_of_records)
    assert "fixed by its input" in fixed, fixed
    assert str(list_of_records) in fixed and str(MediaUrn.from_string("media:enc=utf8;fmt=json")) in fixed, fixed

    # Another output: inside its own URN read complete it is stated, a tag the
    # URN does not say is outside it, and an output that carries the input
    # takes none.
    cap = _regress_cap()
    outputs, frames = _recorded_outputs(cap.urn_string(), _manifest(cap))
    note_urn = MediaUrn.from_string("media:note;enc=utf8")
    short_note = MediaUrn.from_string("media:enc=utf8;note;short")
    note = outputs.stream_for(NOTE)
    more = refusal(note, short_note)
    assert NOTE in more and str(short_note) in more, more
    note.label(note_urn)
    note.start(False, None)
    sent = _starts(frames)
    assert sent[0][0] == NOTE and sent[0][1] == str(note_urn), sent
    outside_note = refusal(outputs.stream_for(RESIDUALS), short_note)
    assert RESIDUALS in outside_note and str(short_note) in outside_note, outside_note
    assert "fixed by its input" in refusal(outputs.stream_for(REJECTED), MediaUrn.from_string(SERIES))


# TEST12719: a request answers on every output its cap declares. Each has a
# stream of its own, carrying the label of what it holds: the main output the
# label the cap's effect derives, another output its own URN, and one that
# carries the input the cap's declared input. The main output's stream names
# no output — it is the cap's answer — and every other stream names the output
# it is. An output is found by its media URN as a tagged URN; one the cap does
# not declare is UnknownOutput.
def test_12719_a_request_answers_on_every_declared_output():
    cap = _regress_cap()
    outputs, frames = _recorded_outputs(cap.urn_string(), _manifest(cap))
    req = Request.with_outputs(_empty_input(), outputs, NoPeerInvoker(), _full_network())

    # The main output is the one whose URN is `out=`, wherever it is declared.
    assert req.emitter() is req.output_for(FIT)
    assert req.emitter() is req.output_for("media:regression;record;fmt=json;enc=utf8")
    # Another output, with its tags in another order, is the same stream.
    residuals = req.output_for(RESIDUALS)
    assert residuals is req.output_for("media:residual;record;list;fmt=json;enc=utf8")
    assert residuals is not req.emitter()

    for urn, sequence in [(FIT, False), (RESIDUALS, True), (NOTE, False), (REJECTED, False)]:
        stream = req.output_for(urn)
        assert not stream.is_started()
        stream.start(sequence, None)
        assert stream.is_started()
        stream.close()
    sent = _starts(frames)

    def named(urn: str):
        found = [start for start in sent if start[0] == urn]
        assert len(found) == 1, f"no STREAM_START names {urn}: {sent}"
        return found[0]

    assert len(sent) == 4
    # Exactly one stream names no output: the main one.
    unnamed = [start for start in sent if start[0] is None]
    assert len(unnamed) == 1, sent
    assert unnamed[0][1] == FIT, "the main output carries the label the effect derives"
    assert all(start[0] != FIT for start in sent), f"the main output is not named: {sent}"
    assert named(RESIDUALS)[1] == RESIDUALS, "another output carries its own URN"
    assert named(NOTE)[1] == NOTE
    assert named(REJECTED)[1] == SERIES, "an output that carries the input is labelled with it"
    assert len({start[3] for start in sent}) == 4, "each output has a stream of its own"
    # The stream says which output it is, and the accessor agrees.
    assert req.emitter().output_urn() is None
    assert req.output_for(NOTE).output_urn() == NOTE

    # What the cap does not declare is not an output of it — a tag short or a
    # tag more is another URN.
    for unknown in ["media:enc=utf8", "media:enc=utf8;fmt=json;record", "media:enc=utf8;note;extra", "not a urn"]:
        with pytest.raises(UnknownOutputError) as refusal:
            req.output_for(unknown)
        assert refusal.value.cap_urn == cap.urn_string()
        assert refusal.value.output == unknown
        assert str(refusal.value) == f"Cap '{cap.urn_string()}' declares no output '{unknown}'"

    # A stream is ended once.
    with pytest.raises(HandlerError):
        req.emitter().close()

    # A request made from a bare stream has the one output that stream is.
    bare, _ = _recorded_outputs('cap:in="media:enc=utf8";count;out="media:integer"', _defined('cap:in="media:enc=utf8";count;out="media:integer"'))
    lone = Request(_empty_input(), bare.main(), NoPeerInvoker(), _full_network())
    assert lone.emitter() is bare.main()
    assert lone.output_for("media:") is bare.main()
    with pytest.raises(UnknownOutputError) as refusal:
        lone.output_for("media:integer")
    assert refusal.value.cap_urn == "", "nothing is known of the cap such a request is for"


class _ResidualsOnlyOp(Op):
    """An op that writes two residual rows and nothing else, or fails."""

    def __init__(self, fail: bool):
        self.fail = fail

    async def perform(self, dry: DryContext, wet: WetContext) -> None:
        req: Request = wet.get_required(WET_KEY_REQUEST)
        residuals = req.output_for(RESIDUALS)
        residuals.start(True, None)
        for row in [1, 2]:
            residuals.emit_list_item(row)
        if self.fail:
            raise HandlerError("no fit")

    def metadata(self) -> OpMetadata:
        return OpMetadata.builder("ResidualsOnlyOp").build()


class _Silent(Op):
    async def perform(self, dry: DryContext, wet: WetContext) -> None:
        return None

    def metadata(self) -> OpMetadata:
        return OpMetadata.builder("Silent").build()


class _MainOnly(Op):
    """An op that writes one value on its main output and nothing else."""

    async def perform(self, dry: DryContext, wet: WetContext) -> None:
        req: Request = wet.get_required(WET_KEY_REQUEST)
        main = req.emitter()
        main.start(False, None)
        main.emit_cbor("{}")

    def metadata(self) -> OpMetadata:
        return OpMetadata.builder("MainOnly").build()


# TEST7370: what the runtime does for an output the handler did not write to,
# once it has returned OK. A required single value fails the request,
# HANDLER_ERROR, class internal, naming the cartridge, the output and the cap;
# nothing is closed or made up for it. A required sequence is sent as an empty
# sequence: STREAM_START stating a sequence, then STREAM_END promising no
# chunks. An optional output is not sent: it did not fire.
def test_7370_an_unwritten_required_value_fails_and_a_required_sequence_is_empty():
    from capdag.bifaci.cartridge_runtime import _classify_handler_error
    from capdag.bifaci.frame import AttributionClass
    cap = _regress_cap()
    manifest = _manifest(cap)

    # The fit written, nothing else: the residuals are an empty sequence, the
    # optional outputs are not sent.
    outputs, frames = _recorded_outputs(cap.urn_string(), manifest)
    dispatch_op(_MainOnly(), _empty_input(), outputs, NoPeerInvoker(), _full_network())
    sent = _starts(frames)
    assert len(sent) == 2, f"the fit and the empty residuals, nothing optional: {sent}"
    residuals = next(start for start in sent if start[0] == RESIDUALS)
    assert residuals[2] is True, "the residuals are declared a sequence"
    residual_frames = [frame for frame in frames if frame.stream_id == residuals[3]]
    assert [frame.frame_type for frame in residual_frames] == [FrameType.STREAM_START, FrameType.STREAM_END]
    assert residual_frames[1].chunk_count == 0
    assert sum(1 for frame in frames if frame.frame_type == FrameType.STREAM_END) == 2

    # Nothing written: the fit is missing, and the request fails.
    outputs, frames = _recorded_outputs(cap.urn_string(), manifest)
    with pytest.raises(HandlerError) as failure:
        dispatch_op(_Silent(), _empty_input(), outputs, NoPeerInvoker(), _full_network())
    code, attribution_class, message, arg_urn, hint = _classify_handler_error(failure.value)
    assert (code, attribution_class, arg_urn, hint) == ("HANDLER_ERROR", AttributionClass.INTERNAL, None, None)
    assert message == f"Regress did not give its output 'fit', which {cap.urn_string()} requires as one value"
    assert frames == [], "nothing is sent for a request that failed"


# TEST7371: a label a handler states for an output other than the main one is
# held to that output read complete: an output does not give what it does not
# mention. An output declared media:enc=utf8;fmt=json refuses
# media:enc=utf8;fmt=json;record, naming both, and takes
# media:enc=utf8;fmt=json; one declared media:enc=utf8;fmt=json;?record takes
# both.
def test_7371_another_outputs_stated_label_is_inside_it_read_complete():
    json_urn = MediaUrn.from_string("media:enc=utf8;fmt=json")
    record = MediaUrn.from_string("media:enc=utf8;fmt=json;record")

    def summarize(data: str):
        cap = Cap(
            CapUrn.from_string('cap:in="media:enc=utf8";summarize;out="media:enc=utf8;summary"'),
            "Summarize", ["summarize"],
        )
        cap.add_arg(CapArg("media:enc=utf8", "input", True, [StdinSource("media:enc=utf8")]))
        cap.add_output(CapOutput("media:enc=utf8;summary", "summary", "The summary"))
        cap.add_output(CapOutput(data, "data", "What it read"))
        validate_cap_definition(cap)
        return _recorded_outputs(cap.urn_string(), _manifest(cap))

    outputs, frames = summarize("media:enc=utf8;fmt=json")
    data = outputs.stream_for("media:enc=utf8;fmt=json")
    with pytest.raises(HandlerError) as refused:
        data.label(record)
    assert str(record) in str(refused.value) and f"{json_urn}'" in str(refused.value), str(refused.value)
    data.label(json_urn)
    data.start(False, None)
    assert _starts(frames)[0][1] == str(json_urn)

    for stated in [record, json_urn]:
        outputs, frames = summarize("media:enc=utf8;fmt=json;?record")
        data = outputs.stream_for("media:enc=utf8;fmt=json;?record")
        data.label(stated)
        data.start(False, None)
        assert _starts(frames)[0][1] == str(stated)


def _content(data: bytes):
    """An input package of one stream holding `data`, ended."""
    rid = MessageId.new_uuid()
    frames: queue.Queue = queue.Queue()
    frames.put(Frame.stream_start(rid, "content", "media:"))
    payload = cbor2.dumps(data)
    frames.put(Frame.chunk(rid, "content", 0, payload, 0, compute_checksum(payload)))
    frames.put(Frame.stream_end(rid, "content", 1))
    frames.put(Frame.end(rid, None))
    return demux_multi_stream(frames)


def _inspector_manifest(caps) -> CapManifest:
    return CapManifest(
        name="Plain",
        version="1.0.0",
        channel="release",
        registry_url=None,
        description="Test",
        cap_groups=[default_group([identity_cap()] + caps)],
    )


# TEST7358: a cartridge that inspects no file answers adapter selection with
# no claim: the runtime serves the cap with its own definition, whose output
# is optional, whether or not the manifest declares it, and its default
# handler drains the content it is given and ends the request with END and no
# stream, never ERR. A manifest that declares the cap as the library defines
# it is served the same way.
def test_7358_the_default_adapter_selection_ends_with_no_stream():
    from capdag.bifaci.cartridge_runtime import AdapterSelectionOp
    from capdag.standard.caps import CAP_ADAPTER_SELECTION, adapter_selection_cap

    for how, manifest in [
        ("left out of", _inspector_manifest([])),
        ("declared by", _inspector_manifest([adapter_selection_cap()])),
    ]:
        runtime = CartridgeRuntime.with_manifest(manifest)
        assert runtime.find_handler(CAP_ADAPTER_SELECTION) is not None, \
            f"with the cap {how} the manifest, the runtime serves adapter selection"
        outputs, frames = _recorded_outputs(CAP_ADAPTER_SELECTION, manifest)
        dispatch_op(
            AdapterSelectionOp(), _content(b"this is not a png at all"), outputs, NoPeerInvoker(), _full_network(),
        )
        assert frames == [], f"with the cap {how} the manifest, no claim opens no stream: {frames}"


# TEST7359: a manifest that declares one of the runtime's built-in caps with
# another output contract than the runtime serves it with is refused when the
# runtime is made, naming the cartridge, the cap and the output: adapter
# selection declared with its output required.
def test_7359_a_built_in_cap_declared_with_another_output_contract_is_refused():
    from capdag.standard.caps import adapter_selection_cap

    required = adapter_selection_cap()
    for output in required.get_outputs():
        output.optional = False
    manifest = _inspector_manifest([required])
    manifest.name = "Inspector"
    with pytest.raises(ValueError) as refusal:
        CartridgeRuntime.with_manifest(manifest)
    assert str(refusal.value) == (
        f"the manifest of 'Inspector' declares the runtime's cap '{adapter_selection_cap().urn_string()}' "
        "with the output 'output' (media:adapter-selection;enc=utf8;fmt=json;record), required as one value, "
        "where the runtime serves it as 'output' (media:adapter-selection;enc=utf8;fmt=json;record), "
        "optional as one value; the runtime serves it with its own definition"
    )


# TEST7360: every cap the runtime serves has a definition, the manifest's or
# the runtime's own: a handler registered for a cap with neither is never
# chosen, so a request for that cap has no handler (a REQ for it is answered
# NO_HANDLER). Declared in the manifest, the same cap is served.
def test_7360_a_handler_for_a_cap_with_no_definition_is_never_chosen():
    cap = 'cap:in="media:enc=utf8";shout;out="media:enc=utf8;shouted"'
    undeclared = CartridgeRuntime.with_manifest(_inspector_manifest([]))
    undeclared.register_op_type(cap, _Silent)
    assert undeclared.find_handler(cap) is None, \
        "a handler for a cap the manifest does not define is never chosen"
    declared = CartridgeRuntime.with_manifest(_defined(cap))
    declared.register_op_type(cap, _Silent)
    assert declared.find_handler(cap) is not None, "the cap the manifest defines is served"


# TEST12720: what the runtime sends for outputs the handler did not write to,
# once it has returned, beyond TEST7370. A handler that wrote a required
# sequence and not the required single value fails, and what it wrote is left
# open — the request ends with ERR. A handler that failed gets nothing sent on
# its behalf. A cap whose `out=` is void has no output; a main output declared
# a sequence is sent empty; one declared optional is not sent.
def test_12720_unwritten_outputs_when_the_handler_returns():
    cap = _regress_cap()
    manifest = _manifest(cap)

    # The residuals written, the fit not: the request fails naming the fit,
    # and the residuals' stream is not closed for it.
    outputs, frames = _recorded_outputs(cap.urn_string(), manifest)
    with pytest.raises(HandlerError) as failure:
        dispatch_op(_ResidualsOnlyOp(fail=False), _empty_input(), outputs, NoPeerInvoker(), _full_network())
    assert "'fit'" in str(failure.value), str(failure.value)
    sent = _starts(frames)
    assert len(sent) == 1, sent
    assert sent[0][0] == RESIDUALS
    assert all(frame.frame_type != FrameType.STREAM_END for frame in frames)

    # A failed handler: only what it wrote itself, and that left open — the
    # request ends with ERR, not with outputs made up for it.
    outputs, frames = _recorded_outputs(cap.urn_string(), manifest)
    with pytest.raises(HandlerError) as failure:
        dispatch_op(_ResidualsOnlyOp(fail=True), _empty_input(), outputs, NoPeerInvoker(), _full_network())
    assert "no fit" in str(failure.value), "its own failure"
    sent = _starts(frames)
    assert len(sent) == 1, sent
    assert sent[0][0] == RESIDUALS
    assert all(frame.frame_type != FrameType.STREAM_END for frame in frames)

    # A cap whose `out=` is void has no output: nothing is opened for it.
    outputs, frames = _recorded_outputs('cap:in="media:enc=utf8";sink;out=media:void', _defined('cap:in="media:enc=utf8";sink;out=media:void'))
    dispatch_op(_Silent(), _empty_input(), outputs, NoPeerInvoker(), _full_network())
    assert frames == []

    # The main output's label follows the cap's effect, and is not its name:
    # a cap that passes its input through labels the stream with the input's
    # type and names the output its `out=`.
    passing = 'cap:effect=none;in="media:enc=utf8;line";out="media:enc=utf8";pass'
    outputs, frames = _recorded_outputs(passing, _defined(passing))
    dispatch_op(_MainOnly(), _empty_input(), outputs, NoPeerInvoker(), _full_network())
    sent = _starts(frames)
    assert len(sent) == 1
    assert sent[0][0] is None, "the main output's stream names no output"
    assert sent[0][1] == derive_response_media(passing)
    assert sent[0][1] != "media:enc=utf8", f"the label is the input's type: {sent[0][1]}"

    # A main output declared a sequence, that nobody wrote to, is an empty
    # sequence.
    listing = Cap(
        CapUrn.from_string('cap:in="media:enc=utf8";list;out="media:enc=utf8;line"'), "List", ["list"],
    )
    listing.add_arg(CapArg("media:enc=utf8", "input", True, [StdinSource("media:enc=utf8")]))
    lines = CapOutput("media:enc=utf8;line", "lines", "The lines")
    lines.is_sequence = True
    listing.add_output(lines)
    validate_cap_definition(listing)
    outputs, frames = _recorded_outputs(listing.urn_string(), _manifest(listing))
    dispatch_op(_Silent(), _empty_input(), outputs, NoPeerInvoker(), _full_network())
    sent = _starts(frames)
    assert [(start[0], start[2]) for start in sent] == [(None, True)], sent

    # A request made from a bare stream has an output nothing is known of:
    # nothing is sent for it unless the handler writes.
    bare, frames = _recorded_outputs('cap:in="media:enc=utf8";count;out="media:integer"', _defined('cap:in="media:enc=utf8";count;out="media:integer"'))
    dispatch_op(_Silent(), _empty_input(), ResponseOutputs.undeclared(bare.main()), NoPeerInvoker(), _full_network())
    assert frames == []

    # A main output its definition declares optional is not sent when nobody
    # wrote to it.
    optional_main = Cap(
        CapUrn.from_string('cap:in="media:enc=utf8";maybe;out="media:integer"'), "Maybe", ["maybe"],
    )
    optional_main.add_arg(CapArg("media:enc=utf8", "input", True, [StdinSource("media:enc=utf8")]))
    optional_main.add_output(CapOutput("media:integer", "count", "A count").as_optional(True))
    validate_cap_definition(optional_main)
    outputs, frames = _recorded_outputs(optional_main.urn_string(), _manifest(optional_main))
    dispatch_op(_Silent(), _empty_input(), outputs, NoPeerInvoker(), _full_network())
    assert frames == []


# TEST12721: a request stream names no output: the argument of a peer call is
# identified by its media URN alone. (That one which does name an output is
# refused where it is read is TEST12731.)
def test_12721_a_request_stream_names_no_output():
    recorder = _Recorder()
    writer = SyncFrameWriter(recorder)
    call = PeerCall(writer=writer, request_id=MessageId.new_uuid())
    arg = call.arg("media:enc=utf8;prompt")
    arg.start(False, None)
    sent = _starts(recorder.frames)
    assert len(sent) == 1
    assert sent[0][0] is None, "an argument stream does not carry key 21"
    assert sent[0][1] == "media:enc=utf8;prompt"

    # And the arguments a whole call is made with: one stream each.
    recorder = _Recorder()
    peer = PeerInvokerImpl(SyncFrameWriter(recorder), {})
    peer.invoke(
        'cap:in="media:enc=utf8;prompt";ask;out="media:enc=utf8"',
        [
            CapArgumentValue("media:enc=utf8;prompt", b"why"),
            CapArgumentValue("media:enc=utf8;model-spec", b"small"),
        ],
    )
    sent = _starts(recorder.frames)
    assert [(start[0], start[1]) for start in sent] == [
        (None, "media:enc=utf8;prompt"),
        (None, "media:enc=utf8;model-spec"),
    ]


class _FitAndNotesOp(Op):
    async def perform(self, dry: DryContext, wet: WetContext) -> None:
        req: Request = wet.get_required(WET_KEY_REQUEST)
        req.take_input().collect_streams()
        req.emitter().write(b"the fit")
        note = req.output_for(NOTE)
        note.write(b"a note")
        note.emit_cbor(b"another note")

    def metadata(self) -> OpMetadata:
        return OpMetadata.builder("FitAndNotesOp").build()


# TEST12722: a command line has one standard output, and it carries the cap's
# main output. A stream of another output is recognised by the output it is —
# not by what it carries, which may be the same type — and its data is not
# printed.
def test_12722_standard_output_carries_the_main_output(capsysbinary):
    cap = _regress_cap()
    manifest = _manifest(cap)
    outputs = ResponseOutputs.for_cap(cap.urn_string(), cap, manifest.name, lambda _label: CliStreamEmitter())
    main = outputs.main()
    assert main.output_urn() is None, "the main output is printed"
    for media_urn in [RESIDUALS, NOTE, REJECTED]:
        other = outputs.stream_for(media_urn)
        assert other.output_urn() == media_urn
        # What a handler writes to it is accepted without being read: a value
        # the printed stream refuses is taken here.
        other.emit_cbor(42)
        other.emit_list_item({"no": "value field"})
        other.write(b"raw")
    # The same value on the printed stream is read, and refused.
    with pytest.raises(Exception):
        main.emit_cbor(42)
    # Nothing is owed on a command line for an output nobody wrote to.
    outputs.finish()
    assert capsysbinary.readouterr().out == b""

    # Through the command-line dispatch itself: what the handler writes to the
    # stream it is given reaches standard output, and what it writes to
    # another output does not.
    runtime = CartridgeRuntime.with_manifest(manifest)
    runtime._dispatch_cli_payload(cap, _FitAndNotesOp, b"")
    assert capsysbinary.readouterr().out == b"the fit"


def _value_chunk(rid: MessageId, stream: str, index: int, value) -> Frame:
    payload = cbor2.dumps(value)
    return Frame.chunk(rid, stream, 0, payload, index, compute_checksum(payload))


def _feed(frames, **credit):
    raw: queue.Queue = queue.Queue()
    for frame in frames:
        raw.put(frame)
    raw.put(None)
    return demux_peer_response(raw, **credit)


def _drain(response):
    items = []
    while True:
        item = response.recv()
        if item is None:
            return items
        items.append(item)


REST = "media:enc=utf8;split-rest"


def _two_output_response(rid: MessageId):
    return [
        # The other output starts first, ends first, and carries the same type
        # as the main one.
        Frame.stream_start(rid, "rest", "media:enc=utf8", False).for_output(REST),
        _value_chunk(rid, "rest", 0, b"R1"),
        Frame.stream_start(rid, "head", "media:enc=utf8", False),
        _value_chunk(rid, "head", 0, b"H1"),
        _value_chunk(rid, "rest", 1, b"R2"),
        Frame.stream_end(rid, "rest", 2),
        _value_chunk(rid, "head", 1, b"H2"),
        Frame.stream_end(rid, "head", 2),
        Frame.end_ok(rid, None),
    ]


# TEST12730: a peer call's response has one stream per output the callee
# answers on. The stream that names no output is the callee's main output: its
# items are the response's data. A stream that names an output yields items
# tagged with it, and they are not part of the data a caller collects. The
# response ends at the request's END, not at the first stream's end — it used
# to stop there, and lose whatever came after — and each stream is credited by
# name, since a grant that names no stream reaches a callee with several only
# by guessing.
def test_12730_a_peer_response_has_a_stream_per_output():
    rid = MessageId.new_uuid()

    # Item by item: which output each belongs to, in arrival order.
    seen = [
        (item.output if item.is_output else "main", item.data_value)
        for item in _drain(_feed(_two_output_response(rid)))
    ]
    assert seen == [(REST, b"R1"), ("main", b"H1"), (REST, b"R2"), ("main", b"H2")], \
        "everything up to END, each item under its own output"
    kinds = [(item.is_data, item.is_output) for item in _drain(_feed(_two_output_response(rid)))]
    assert kinds == [(False, True), (True, False), (False, True), (True, False)]

    # A caller that collects the cap's answer gets the main output only.
    assert _feed(_two_output_response(rid)).collect_bytes() == b"H1H2"
    one_answer = [
        Frame.stream_start(rid, "rest", "media:enc=utf8", False).for_output(REST),
        _value_chunk(rid, "rest", 0, b"R1"),
        Frame.stream_start(rid, "head", "media:enc=utf8", False),
        _value_chunk(rid, "head", 0, b"H1"),
        _value_chunk(rid, "rest", 1, b"R2"),
        Frame.stream_end(rid, "rest", 2),
        Frame.stream_end(rid, "head", 1),
        Frame.end_ok(rid, None),
    ]
    assert _feed(one_answer).collect_value() == b"H1"

    # Each stream is credited by name as its items are consumed.
    recorder_frames = []

    class _Grants:
        def write(self, frame):
            recorder_frames.append(frame)

        def set_limits(self, limits):
            pass

    credited = _feed(
        _two_output_response(rid), writer=SyncFrameWriter(_Grants()), request_id=rid, initial_credit=2,
    )
    _drain(credited)
    grants = [
        (frame.stream_id, frame.credit) for frame in recorder_frames if frame.frame_type == FrameType.CREDIT
    ]
    assert grants and all(stream is not None for stream, _ in grants), f"every grant names its stream: {grants}"

    def granted(stream: str) -> int:
        return sum(n for name, n in grants if name == stream)

    assert granted("rest") >= 1 and granted("head") >= 1, grants

    # A chunk for a stream that was never started is not data of any output,
    # and the response ends there: what follows it is not read.
    stray = _drain(_feed([
        _value_chunk(rid, "ghost", 0, b"?"),
        Frame.stream_start(rid, "head", "media:enc=utf8", False),
        _value_chunk(rid, "head", 0, b"H1"),
        Frame.end_ok(rid, None),
    ]))
    assert len(stray) == 1 and isinstance(stray[0].data_error, ProtocolError), stray
    assert "ghost" in str(stray[0].data_error)
    # So does a second STREAM_START for a stream: which of the two the chunks
    # after it belong to is not something to guess.
    twice = _drain(_feed([
        Frame.stream_start(rid, "head", "media:enc=utf8", False),
        _value_chunk(rid, "head", 0, b"H1"),
        Frame.stream_start(rid, "head", "media:enc=utf8", False).for_output(REST),
        _value_chunk(rid, "head", 1, b"H2"),
        Frame.end_ok(rid, None),
    ]))
    assert [item.data_error is None for item in twice] == [True, False], twice
    assert isinstance(twice[1].data_error, ProtocolError)
    assert "stream head started twice" in str(twice[1].data_error)

    # What goes wrong on another output's stream is an error of the response:
    # it is tagged with its output, and a collector does not pass over it.
    damaged = _value_chunk(rid, "rest", 0, b"R1")
    damaged.checksum = (damaged.checksum + 1) & 0xFFFFFFFF
    broken = [
        Frame.stream_start(rid, "rest", "media:enc=utf8", False).for_output(REST),
        Frame.stream_start(rid, "head", "media:enc=utf8", False),
        _value_chunk(rid, "head", 0, b"H1"),
        damaged,
        Frame.stream_end(rid, "rest", 1),
        Frame.stream_end(rid, "head", 1),
        Frame.end_ok(rid, None),
    ]
    tagged = [item for item in _drain(_feed(broken)) if item.data_error is not None]
    assert len(tagged) == 1 and tagged[0].output == REST and tagged[0].is_output
    for collect in [
        lambda response: response.collect_bytes(),
        lambda response: response.collect_value(),
        lambda response: response.collect_bytes_forwarding(CliStreamEmitter(), 0.0, 1.0),
    ]:
        with pytest.raises(PeerResponseError, match="Checksum mismatch"):
            collect(_feed(broken))

    # A sequence stream of another output that its STREAM_END cuts inside an
    # item ends with that error, under its output.
    rows = cbor2.dumps([1, 2, 3])
    cut = [
        Frame.stream_start(rid, "rest", "media:enc=utf8", True).for_output(REST),
        Frame.chunk(rid, "rest", 0, rows[:2], 0, compute_checksum(rows[:2])),
        Frame.stream_end(rid, "rest", 1),
        Frame.end_ok(rid, None),
    ]
    unfinished = _drain(_feed(cut))
    assert len(unfinished) == 1 and unfinished[0].output == REST
    assert "ended mid-item" in str(unfinished[0].data_error)
    # The request's END with that stream still open is a protocol error naming
    # it.
    open_at_end = _drain(_feed([
        Frame.stream_start(rid, "rest", "media:enc=utf8", True).for_output(REST),
        Frame.chunk(rid, "rest", 0, rows[:2], 0, compute_checksum(rows[:2])),
        Frame.end_ok(rid, None),
    ]))
    assert len(open_at_end) == 1 and isinstance(open_at_end[0].data_error, ProtocolError), open_at_end
    assert "END with stream rest still open" in str(open_at_end[0].data_error)


# TEST12731: a request stream names no output: an argument is identified by
# its media URN alone. A request stream that does name one is refused where it
# is read — the request ends with a protocol error, and nothing of the stream
# is read as an argument.
def test_12731_a_request_stream_that_names_an_output_is_refused():
    rid = MessageId.new_uuid()
    payload = cbor2.dumps(b"x")

    def feed(named):
        frames: queue.Queue = queue.Queue()
        start = Frame.stream_start(rid, "arg0", "media:enc=utf8")
        if named is not None:
            start.for_output(named)
        frames.put(start)
        frames.put(Frame.chunk(rid, "arg0", 0, payload, 0, compute_checksum(payload)))
        frames.put(Frame.stream_end(rid, "arg0", 1))
        frames.put(Frame.end(rid, None))
        return demux_multi_stream(frames)

    # An argument, as every request stream is.
    plain = feed(None)
    stream = plain.recv()
    assert not isinstance(stream, Exception), "an argument stream"
    assert not isinstance(stream.recv(), Exception)

    # The same stream naming an output: a response stream where an argument
    # belongs.
    named = feed("media:enc=utf8;kept")
    refusal = named.recv()
    assert isinstance(refusal, StreamError), refusal
    assert "names an output" in str(refusal) and "media:enc=utf8;kept" in str(refusal), str(refusal)
    assert named.recv() is None, "nothing of the request is read as an argument"
