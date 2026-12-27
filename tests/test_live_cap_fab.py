"""Parity tests for planner.live_cap_fab."""

import json

import pytest

from capdag.cap.definition import Cap, CapArg, CapOutput, StdinSource
from capdag.cap.registry import FabricRegistry
from capdag.machine.error import MachineAbstractionError, UnknownCapError
from capdag.planner.live_cap_fab import (
    ArgSourceRef,
    CapInput,
    LiveCapFab,
    LiveMachinePlanEdgeType,
    Strand,
    StrandStep,
    StrandStepType,
)
from capdag.standard.caps import identity_urn
from capdag.urn.cap_urn import CapUrn
from capdag.urn.media_urn import MediaUrn


def _media(urn_str: str) -> MediaUrn:
    return MediaUrn.from_string(urn_str)


def _all_bookends(caps) -> set:
    """Bookend set that treats every URN appearing in the supplied caps (in or
    out direction) as bookend-eligible. Tests use this when they want graph
    reachability without an extra "filter to file formats" constraint — the
    planner's bookend filter is exercised elsewhere (TEST7229)."""
    bookends = set()
    for cap in caps:
        bookends.add(_media(cap.urn.in_spec()))
        bookends.add(_media(cap.urn.out_spec()))
        # Every output the cap gives, not only its main one.
        for output in cap.get_outputs():
            bookends.add(_media(output.media_urn))
    return bookends


def _make_test_cap(
    in_spec: str,
    out_spec: str,
    op: str,
    title: str,
    *,
    input_is_sequence: bool = False,
    output_is_sequence: bool = False,
) -> Cap:
    urn = CapUrn.from_string(f'cap:{op};in="{in_spec}";out="{out_spec}"')
    cap = Cap.with_description(urn, title, [op], f"{title} cap")
    cap.add_arg(
        CapArg(
            media_urn=in_spec, name="input",
            required=True,
            sources=[StdinSource(in_spec)],
            is_sequence=input_is_sequence,
        )
    )
    cap.add_output(
        CapOutput(
            out_spec, "output",
            f"{title} output",
            is_sequence=output_is_sequence,
        )
    )
    return cap


# TEST772: Tests find_paths_to_exact_target() finds multi-step paths Verifies that paths through intermediate nodes are found correctly
def test_772_find_paths_finds_multi_step_paths():
    graph = LiveCapFab()
    graph.add_cap(_make_test_cap("media:a", "media:b", "step1", "A to B"))
    graph.add_cap(_make_test_cap("media:b", "media:c", "step2", "B to C"))

    graph.set_bookends({_media("media:a"), _media("media:c")})

    paths = graph.find_paths_to_exact_target(_media("media:a"), _media("media:c"), False, 5, 10)

    assert len(paths) == 1
    assert len(paths[0].steps) == 2
    assert paths[0].steps[0].title() == "A to B"
    assert paths[0].steps[1].title() == "B to C"


# TEST773: Tests find_paths_to_exact_target() returns empty when no path exists Verifies that pathfinding returns no paths when target is unreachable
def test_773_find_paths_returns_empty_when_no_path():
    graph = LiveCapFab()
    graph.add_cap(_make_test_cap("media:a", "media:b", "step1", "A to B"))

    graph.set_bookends({_media("media:a")})

    paths = graph.find_paths_to_exact_target(_media("media:a"), _media("media:c"), False, 5, 10)

    assert paths == []


# TEST774: Tests get_reachable_targets() returns all reachable targets Verifies that reachable targets include direct cap targets and cardinality variants (list versions via Collect)
def test_774_get_reachable_targets_finds_all_targets():
    graph = LiveCapFab()
    cap1 = _make_test_cap("media:a", "media:b", "step1", "A to B")
    cap2 = _make_test_cap("media:a", "media:d", "step3", "A to D")
    graph.add_cap(cap1)
    graph.add_cap(cap2)
    graph.set_bookends(_all_bookends([cap1, cap2]))

    targets = graph.get_reachable_targets(_media("media:a"), False, 5)
    assert any(t.media_def.is_equivalent(_media("media:b")) for t in targets)
    assert any(t.media_def.is_equivalent(_media("media:d")) for t in targets)


# TEST7439: a route ends on a live output's content when what it gives is
# wholly inside that content and arrives as a sequence: a CSV file's JSON
# records, a sequence, reach the live output taking JSON records, marked as
# feeding it, with no file type; JSON that may be anything (not wholly
# records) does not; one record, not a sequence, does not.
def test_7439_a_route_ends_on_a_live_outputs_content_as_a_sequence():
    csv = "media:enc=utf8;ext=csv;fmt=csv;list;record"
    record = "media:enc=utf8;fmt=json;record"
    any_json = "media:enc=utf8;fmt=json"
    one = "media:enc=utf8;fmt=json;one-record;record"
    graph = LiveCapFab()
    graph.add_cap(_make_test_cap(csv, record, "rows", "Rows", output_is_sequence=True))
    graph.add_cap(_make_test_cap(csv, any_json, "jsonify", "Jsonify", output_is_sequence=True))
    graph.add_cap(_make_test_cap(csv, one, "first-row", "First row"))
    graph.set_bookends({_media(csv)})
    socket = _media("media:live;socket")
    graph.set_live_outputs([(socket, _media(record))])

    targets = graph.get_reachable_targets(_media(csv), False, 4)
    fed = [(t.media_def, t.output, len(t.bookends)) for t in targets]
    assert fed == [(_media(record), socket, 0)], "only the records, a sequence, end on the output"
    assert graph._arrives(_media(record), True, _media(record))
    assert not graph._arrives(_media(record), False, _media(record)), "one value does not end on a live output"
    assert not graph._arrives(_media(any_json), True, _media(any_json))
    # A target naming the output is its content, reached only by a route
    # ending on it.
    assert graph._arrives(_media(record), True, socket)
    assert not graph._arrives(_media(record), False, socket)
    assert not graph._arrives(_media(csv), True, socket), "a file type is no route to the output"


_TRANSCRIPT = "media:enc=utf8;fmt=json;record;transcript"


def _transcript_graph(windows: bool) -> LiveCapFab:
    """A graph where a WAV file becomes a transcript, a named record no file
    type is, given as a sequence of one per window when ``windows``; a JSON
    record and any JSON are saved as ``.json`` files."""
    record_file = "media:enc=utf8;ext=json;fmt=json;record"
    graph = LiveCapFab()
    for cap in (
        _make_test_cap("media:audio;ext=mp3", "media:audio;ext=wav", "decode", "Decode"),
        _make_test_cap("media:audio;ext=wav", _TRANSCRIPT, "transcribe", "Transcribe", output_is_sequence=windows),
        _make_test_cap("media:enc=utf8;fmt=json;!ext", "media:enc=utf8;ext=json;fmt=json;?list;?record", "save-any", "Save as JSON"),
        _make_test_cap("media:enc=utf8;fmt=json;!list;record;!ext", record_file, "save-record", "Save as JSON Record"),
        _make_test_cap("media:enc=utf8;fmt=json;record", "media:enc=utf8;fmt=json;note;record", "annotate", "Annotate"),
    ):
        graph.add_cap(cap)
    graph.set_bookends({
        _media(file)
        for file in (
            "media:audio;ext=mp3",
            "media:audio;ext=wav",
            "media:enc=utf8;ext=json;fmt=json",
            "media:enc=utf8;ext=json;fmt=json;list",
            record_file,
            "media:enc=utf8;ext=json;fmt=json;list;record",
        )
    })
    return graph


# TEST7495: A target no file type is inside, a transcript, is reached by the
# route that saves one: from a WAV and an MP3 file, the transcription, then the
# save of a JSON record first and of any JSON after, one value or each of a
# sequence; a cap between the transcript and its save gives another value, and
# is no route to the transcript
@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.parametrize("source, before", [("media:audio;ext=wav", []), ("media:audio;ext=mp3", ["Decode"])])
def test_7495_a_named_record_is_reached_by_saving_it(windows, source, before):
    graph = _transcript_graph(windows)
    routes = graph.find_paths_to_exact_target(_media(source), _media(_TRANSCRIPT), False, 6, 50)
    caps = [[step.title() for step in route.steps if step.is_cap()] for route in routes]
    assert caps == [before + ["Transcribe", save] for save in ("Save as JSON Record", "Save as JSON")]
    for route in routes:
        assert any(step.step_type == StrandStepType.FOR_EACH for step in route.steps) == windows
        assert graph.is_bookend(route.target_media_urn), "the route gives a file"
        assert graph._route_answer(route, _media(_TRANSCRIPT)).is_equivalent(_media(_TRANSCRIPT))


# TEST7496: A target some file type is inside gains nothing from what a route
# saves: a record is reached by the record save and not by the generic one,
# whose file may be a list; and what a source can become lists files, never the
# transcript
def test_7496_a_target_a_file_type_is_inside_is_reached_as_before():
    graph = _transcript_graph(False)
    wav = _media("media:audio;ext=wav")
    for target in (_media("media:record"), _media("media:enc=utf8;fmt=json;record")):
        routes = graph.find_paths_to_exact_target(wav, target, False, 6, 50)
        assert routes
        assert all(route.target_media_urn.satisfies(target) for route in routes)
    targets = graph.get_reachable_targets(wav, False, 6)
    assert targets
    assert all(target.bookends for target in targets), "only files are listed"


# TEST777: Tests type checking prevents using PDF-specific cap with PNG input Verifies that media type compatibility is enforced during pathfinding
def test_777_type_mismatch_pdf_cap_does_not_match_png_input():
    graph = LiveCapFab()
    graph.add_cap(_make_test_cap("media:document;ext=pdf", "media:enc=utf8", "pdf2text", "PDF to Text"))

    graph.set_bookends({_media("media:ext=png;image")})

    paths = graph.find_paths_to_exact_target(
        _media("media:ext=png;image"),
        _media("media:enc=utf8"),
        False,
        5,
        10,
    )

    assert paths == []


# TEST778: Tests type checking prevents using PNG-specific cap with PDF input Verifies that media type compatibility is enforced during pathfinding
def test_778_type_mismatch_png_cap_does_not_match_pdf_input():
    graph = LiveCapFab()
    graph.add_cap(_make_test_cap("media:ext=png;image", "media:thumbnail", "png2thumb", "PNG to Thumbnail"))

    graph.set_bookends({_media("media:document;ext=pdf")})

    paths = graph.find_paths_to_exact_target(
        _media("media:document;ext=pdf"),
        _media("media:thumbnail"),
        False,
        5,
        10,
    )

    assert paths == []


# TEST779: Tests get_reachable_targets() only returns targets reachable via type-compatible caps Verifies that PNG and PDF inputs reach different cap targets (not each other's)
def test_779_get_reachable_targets_respects_type_matching():
    graph = LiveCapFab()
    pdf_to_text = _make_test_cap("media:document;ext=pdf", "media:enc=utf8", "pdf2text", "PDF to Text")
    png_to_thumb = _make_test_cap("media:ext=png;image", "media:thumbnail", "png2thumb", "PNG to Thumbnail")
    graph.add_cap(pdf_to_text)
    graph.add_cap(png_to_thumb)
    graph.set_bookends(_all_bookends([pdf_to_text, png_to_thumb]))

    png_targets = graph.get_reachable_targets(_media("media:ext=png;image"), False, 5)
    assert any(t.media_def.is_equivalent(_media("media:thumbnail")) for t in png_targets)
    assert not any(t.media_def.is_equivalent(_media("media:enc=utf8")) for t in png_targets)

    pdf_targets = graph.get_reachable_targets(_media("media:document;ext=pdf"), False, 5)
    assert any(t.media_def.is_equivalent(_media("media:enc=utf8")) for t in pdf_targets)
    assert not any(t.media_def.is_equivalent(_media("media:thumbnail")) for t in pdf_targets)


# TEST781: Tests find_paths_to_exact_target() enforces type compatibility across multi-step chains Verifies that paths are only found when all intermediate types are compatible
def test_781_find_paths_respects_type_chain():
    graph = LiveCapFab()
    graph.add_cap(_make_test_cap("media:ext=png;image", "media:resized-png", "resize", "Resize PNG"))
    graph.add_cap(_make_test_cap("media:resized-png", "media:thumbnail", "thumb", "To Thumbnail"))

    graph.set_bookends({_media("media:ext=png;image"), _media("media:document;ext=pdf"), _media("media:thumbnail")})

    png_paths = graph.find_paths_to_exact_target(
        _media("media:ext=png;image"),
        _media("media:thumbnail"),
        False,
        5,
        10,
    )
    assert len(png_paths) == 1
    assert len(png_paths[0].steps) == 2

    pdf_paths = graph.find_paths_to_exact_target(
        _media("media:document;ext=pdf"),
        _media("media:thumbnail"),
        False,
        5,
        10,
    )
    assert pdf_paths == []


# TEST787: Tests find_paths_to_exact_target() sorts paths by length, preferring shorter ones Verifies that among multiple paths, the shortest is ranked first
def test_787_find_paths_sorting_prefers_shorter():
    graph = LiveCapFab()
    graph.add_cap(_make_test_cap("media:format-a", "media:format-c", "direct", "Direct"))
    graph.add_cap(_make_test_cap("media:format-a", "media:format-b", "step1", "Step 1"))
    graph.add_cap(_make_test_cap("media:format-b", "media:format-c", "step2", "Step 2"))

    graph.set_bookends({_media("media:format-a"), _media("media:format-c")})

    paths = graph.find_paths_to_exact_target(
        _media("media:format-a"),
        _media("media:format-c"),
        False,
        5,
        10,
    )

    assert len(paths) >= 2
    assert len(paths[0].steps) == 1
    assert paths[0].steps[0].title() == "Direct"


# TEST7271: Among paths with as many cap steps, the one whose steps' specificities sum higher comes first, whatever order the caps were added in
def test_7271_paths_of_as_many_steps_are_ordered_by_specificity():
    general = _make_test_cap("media:format-a", "media:format-c", "convert", "Convert")
    specific = _make_test_cap("media:format-a", "media:format-c", "convert;fast", "Convert fast")
    assert specific.urn.specificity() > general.urn.specificity()

    for caps in ([general, specific], [specific, general]):
        graph = LiveCapFab()
        for cap in caps:
            graph.add_cap(cap)
        graph.set_bookends({_media("media:format-a"), _media("media:format-c")})
        paths = graph.find_paths_to_exact_target(
            _media("media:format-a"), _media("media:format-c"), False, 5, 10
        )
        assert len(paths) == 2, "one path through each cap"
        assert paths[0].steps[0].cap_urn.is_equivalent(specific.urn), \
            f"the convert;fast path comes first, got {paths[0].steps[0].cap_urn}"


# TEST7272: Paths equal in cap steps and specificity are ordered by their cap URNs' structure, not by their text or titles
def test_7272_equal_paths_are_ordered_structurally_not_by_text():
    # Structurally the tag key `a` comes before `a-x`. As text,
    # `cap:a-x=c;…` sorts before `cap:a=b;…` ('-' < '='), and by title
    # "Alpha" sorts before "Zed": either would put the other path first.
    zed = _make_test_cap("media:format-a", "media:format-c", "a=b", "Zed")
    alpha = _make_test_cap("media:format-a", "media:format-c", "a-x=c", "Alpha")
    assert zed.urn.specificity() == alpha.urn.specificity()
    assert str(alpha.urn) < str(zed.urn)

    for caps in ([zed, alpha], [alpha, zed]):
        graph = LiveCapFab()
        for cap in caps:
            graph.add_cap(cap)
        graph.set_bookends({_media("media:format-a"), _media("media:format-c")})
        paths = graph.find_paths_to_exact_target(
            _media("media:format-a"), _media("media:format-c"), False, 5, 10
        )
        assert len(paths) == 2, "one path through each cap"
        assert [path.steps[0].title() for path in paths] == ["Zed", "Alpha"]


# TEST788: ForEach is only synthesized when is_sequence=true
def test_788_foreach_only_with_sequence_input():
    graph = LiveCapFab()
    caps = [
        _make_test_cap("media:document;ext=pdf", "media:enc=utf8;page", "disbind", "Disbind PDF"),
        _make_test_cap(
            "media:enc=utf8",
            "media:decision;enc=utf8;fmt=json;record",
            "choose",
            "Make a Decision",
        ),
    ]
    graph.sync_from_caps(caps, _all_bookends(caps))
    assert graph.stats()[1] == 2, "Graph should contain exactly 2 Cap edges"

    source = _media("media:document;ext=pdf")
    target = _media("media:decision;enc=utf8;fmt=json;record")

    scalar_paths = graph.find_paths_to_exact_target(source, target, False, 10, 20)
    assert scalar_paths
    assert not any(
        any(step.step_type == StrandStepType.FOR_EACH for step in path.steps)
        for path in scalar_paths
    )

    seq_paths = graph.find_paths_to_exact_target(source, target, True, 10, 20)
    assert any(
        any(step.step_type == StrandStepType.FOR_EACH for step in path.steps)
        for path in seq_paths
    )


# TEST8064: a sequence-consuming cap is reached directly from sequence data,
# never through a dangling ForEach boundary. A ForEach followed by a SCALAR cap
# stays legal — that is the map half of the ordinary map-then-fold plan — so the
# invariant is about what may follow the boundary, not about ForEach appearing.
def test_8064_sequence_consumer_never_follows_foreach_directly():
    graph = LiveCapFab()
    graph.add_cap(
        _make_test_cap(
            "media:enc=utf8",
            "media:enc=utf8;ext=txt;text=prose",
            "concat",
            "Concat Text",
            input_is_sequence=True,
        )
    )
    graph.add_cap(
        _make_test_cap(
            "media:enc=utf8",
            "media:enc=utf8;summary",
            "summarize",
            "Summarize Text",
        )
    )

    graph.set_bookends({_media("media:enc=utf8;page"), _media("media:enc=utf8;ext=txt;text=prose")})

    paths = graph.find_paths_to_exact_target(
        _media("media:enc=utf8;page"),
        _media("media:enc=utf8;ext=txt;text=prose"),
        True,
        4,
        20,
    )

    assert paths
    # Sequence data reaches the sequence consumer directly, with no boundary.
    assert any(
        len(path.steps) == 1
        and path.steps[0].step_type == StrandStepType.CAP
        and path.steps[0].input_is_sequence
        for path in paths
    )
    # A ForEach boundary may only qualify a SCALAR-input cap. Following one with a
    # sequence consumer is the dangling `ForEach -> concat` the resolver rejects.
    # ForEach followed by a scalar cap stays legal — that is the map half of the
    # ordinary map-then-fold plan.
    for path in paths:
        for step, following in zip(path.steps, path.steps[1:]):
            if step.step_type != StrandStepType.FOR_EACH:
                continue
            assert following.step_type == StrandStepType.CAP
            assert not following.input_is_sequence


# TEST789: Tests that caps loaded from JSON have correct in_spec/out_spec
def test_789_cap_from_json_has_valid_specs():
    cap = Cap.from_dict(
        json.loads(
            r"""{
                "urn": "cap:disbind;in=\"media:document;ext=pdf\";out=\"media:disbound-page;enc=utf8\"",
                "aliases": ["disbind"],
                "title": "Disbind PDF",
                "args": []
            }"""
        )
    )

    in_spec = cap.urn.in_spec()
    out_spec = cap.urn.out_spec()

    assert in_spec == "media:document;ext=pdf"
    assert out_spec
    assert "disbound-page" in out_spec


# TEST790: Tests identity_urn is specific and doesn't match everything
def test_790_identity_urn_is_specific():
    identity = identity_urn()
    assert identity.in_spec() == "media:"
    assert identity.out_spec() == "media:"

    specific_cap = CapUrn.from_string(
        'cap:disbind;in="media:document;ext=pdf";out="media:disbound-page;enc=utf8"'
    )
    assert not specific_cap.is_equivalent(identity)


# TEST791: Tests sync_from_cap_urns actually adds edges
@pytest.mark.asyncio
async def test_791_sync_from_cap_urns_adds_edges():
    registry = FabricRegistry.new_for_test()
    disbind = _make_test_cap("media:document;ext=pdf", "media:enc=utf8;page", "disbind", "Disbind PDF")
    choose = _make_test_cap(
        "media:enc=utf8",
        "media:decision;enc=utf8;fmt=json;record",
        "choose",
        "Make a Decision",
    )
    registry.add_caps_to_cache([disbind, choose])

    graph = LiveCapFab()
    await graph.sync_from_cap_urns([str(disbind.urn), str(choose.urn)], registry)

    node_count, edge_count = graph.stats()
    assert edge_count == 2
    assert node_count >= 3


# TEST1289: Reachable targets never list the source's own type: a round trip offers what the source already is. A→B and B→A list B from A, and not A.
def test_1289_bfs_reachable_excludes_the_source_s_own_type():
    graph = LiveCapFab()
    cap1 = _make_test_cap(
        "media:enc=utf8",
        "media:integer;numeric",
        "coerce-to-int",
        "Coerce to Integer",
    )
    graph.add_cap(cap1)
    cap2 = _make_test_cap(
        "media:integer;numeric",
        "media:enc=utf8",
        "coerce-to-text",
        "Coerce to Text",
    )
    graph.add_cap(cap2)
    graph.set_bookends(_all_bookends([cap1, cap2]))

    source = _media("media:enc=utf8")
    targets = graph.get_reachable_targets(source, False, 5)
    assert not any(t.media_def.is_equivalent(source) for t in targets), "the source's own type is no target"
    assert any(t.media_def.is_equivalent(_media("media:integer;numeric")) for t in targets)


# TEST1290: A route is loop-free: from a type to itself, A→B and B→A give no route, since every route back steps into the source.
def test_1290_iddfs_finds_no_route_back_to_the_source():
    graph = LiveCapFab()
    graph.add_cap(_make_test_cap("media:a", "media:b", "a-to-b", "A to B"))
    graph.add_cap(_make_test_cap("media:b", "media:a", "b-to-a", "B to A"))
    source = _media("media:a")
    graph.set_bookends({source, _media("media:b")})
    assert graph.find_paths_to_exact_target(source, source, False, 5, 100) == [], (
        "no loop-free route returns to the source"
    )


# TEST1291: a route back to the source's own type is a loop, and no route:
# from one text value, text → integer → text is never found. From a sequence
# of texts, the route that maps over its items gives each item back as text
# inside a map, a node the source is not, so that route is loop-free and found.
def test_1291_a_route_back_to_the_sources_own_node_is_a_loop():
    graph = LiveCapFab()
    graph.add_cap(
        _make_test_cap(
            "media:enc=utf8",
            "media:integer;numeric",
            "coerce-to-int",
            "Coerce to Integer",
        )
    )
    graph.add_cap(
        _make_test_cap(
            "media:integer;numeric",
            "media:enc=utf8",
            "coerce-to-text",
            "Coerce to Text",
        )
    )

    source = _media("media:enc=utf8")
    graph.set_bookends({source})
    assert graph.find_paths_to_exact_target(source, source, False, 5, 100) == [], (
        "no loop-free route returns to one text value"
    )
    items = graph.find_paths_to_exact_target(source, source, True, 5, 100)
    assert len(items) == 1, [path.description for path in items]
    assert items[0].steps[0].step_type == StrandStepType.FOR_EACH, "the route maps over the items"
    assert [step.title() for step in items[0].steps[1:]] == ["Coerce to Integer", "Coerce to Text"], (
        "each item of the sequence, back as text inside the map"
    )


# TEST1292: Reachable targets and the path search agree on a cycle: from A in A→B→C→A, B and C are listed and found, and A neither.
def test_1292_bfs_iddfs_agree_on_a_cycle():
    graph = LiveCapFab()
    graph.add_cap(_make_test_cap("media:a", "media:b", "a-to-b", "A to B"))
    graph.add_cap(_make_test_cap("media:b", "media:c", "b-to-c", "B to C"))
    graph.add_cap(_make_test_cap("media:c", "media:a", "c-to-a", "C to A"))
    graph.set_bookends({_media("media:a"), _media("media:b"), _media("media:c")})

    source = _media("media:a")
    listed = sorted(str(t.media_def) for t in graph.get_reachable_targets(source, False, 5))
    assert listed == ["media:b", "media:c"], "the source's own type is no target"
    for target in (_media("media:b"), _media("media:c")):
        assert graph.find_paths_to_exact_target(source, target, False, 5, 100), f"a listed target has a route: {target}"
    assert graph.find_paths_to_exact_target(source, source, False, 5, 100) == []


# TEST7229: a node that may have several shapes ends on the bookends its
# shapes are, read complete. A save that gives JSON which may or may not be a
# list and may or may not be a record ends on the four JSON file types, and is
# one target carrying all four; a search for the JSON file type, which holds
# all four, finds the route, and one for the JSON record file does not, since
# the save may give a list or a value. A node one of whose shapes is no file
# type ends on none.
def test_7229_a_node_of_several_shapes_ends_on_each_bookend_it_may_be():
    saved = "media:enc=utf8;ext=json;fmt=json;?list;?record"
    file_types = [
        "media:enc=utf8;ext=json;fmt=json",
        "media:enc=utf8;ext=json;fmt=json;list",
        "media:enc=utf8;ext=json;fmt=json;record",
        "media:enc=utf8;ext=json;fmt=json;list;record",
    ]
    graph = LiveCapFab()
    graph.add_cap(_make_test_cap("media:enc=utf8;fmt=json;!ext", saved, "save-as-json", "Save as JSON"))
    source = _media("media:enc=utf8;fmt=json;list;record")
    record_file = _media("media:enc=utf8;ext=json;fmt=json;record")

    # The JSON list of records the save is planned from is a file type of this fabric.
    graph.set_bookends({_media(f) for f in file_types} | {source})
    files = sorted((_media(f) for f in file_types), key=MediaUrn.ordering_key)
    assert graph.is_bookend(_media(saved))
    assert graph.ends_on(_media(saved)) == files, "one bookend for each shape"

    reached = graph.get_reachable_targets(source, False, 3)
    assert len(reached) == 1, "the save's result is one target, however many file types it may be"
    assert reached[0].media_def.is_equivalent(_media(saved)), "the target is what the save gives"
    assert reached[0].min_path_length == 1, "one save away"
    assert reached[0].bookends == files, "it carries every file type it may be"

    paths = graph.find_paths_to_exact_target(source, _media(file_types[0]), False, 3, 10)
    assert len(paths) == 1, "the route through the save"
    assert paths[0].cap_step_count == 1
    assert paths[0].target_media_urn.is_equivalent(_media(saved)), "the route gives what the save may be"
    assert graph.find_paths_to_exact_target(source, record_file, False, 3, 10) == []

    # Without a file type for JSON that is neither a list nor a record, one of
    # the save's shapes is no file: the node ends on nothing.
    graph.set_bookends({_media(f) for f in file_types[1:]} | {source})
    assert not graph.is_bookend(_media(saved))
    assert graph.ends_on(_media(saved)) == []
    assert graph.get_reachable_targets(source, False, 3) == []


def _cap_of_urn(cap_text: str, title: str, sequence: bool = False) -> Cap:
    """A cap of the cap URN ``cap_text``, taking its input on stdin, as one
    value or, with ``sequence``, as a sequence."""
    urn = CapUrn.from_string(cap_text)
    cap = Cap.with_description(urn, title, [title], f"{title} cap")
    cap.add_arg(
        CapArg(
            media_urn=urn.in_spec(), name="input",
            required=True,
            sources=[StdinSource(urn.in_spec())],
            is_sequence=sequence,
        )
    )
    cap.add_output(CapOutput(urn.out_spec(), "output", f"{title} output"))
    return cap


def _json_record_graph():
    """A graph that reads a JSON record file and saves a JSON record as one,
    knowing the file as its one bookend and no live feed; and the file."""
    record_file = _media("media:enc=utf8;ext=json;fmt=json;record")
    graph = LiveCapFab()
    graph.sync_from_caps([
        _cap_of_urn('cap:in="media:enc=utf8;ext=json;fmt=json;record";out="media:enc=utf8;fmt=json;!list;record;!ext";read-json', "Read JSON Record"),
        _cap_of_urn('cap:in="media:enc=utf8;fmt=json;!list;record;!ext";out="media:enc=utf8;ext=json;fmt=json;record";save-as-json', "Save as JSON Record"),
    ], {record_file})
    return graph, record_file


# TEST7281: a plan begins on a file type or on a live feed's content. From a
# model list record, which is no file and which no live feed delivers,
# reachable targets, the path search and the streaming search are refused,
# naming it, and nothing is searched; from a JSON record file they plan as
# before.
def test_7281_a_source_that_is_no_file_type_and_no_feeds_content_is_refused():
    from capdag.planner.error import SourceNotAFileTypeError

    graph, record_file = _json_record_graph()
    models = _media("media:enc=utf8;fmt=json;model-list;record")
    assert models.satisfies(_media("media:enc=utf8;fmt=json;!list;record;!ext")), (
        "the model list takes the save's edge, were it planned from"
    )
    said = ("'media:enc=utf8;fmt=json;model-list;record' is neither a file type nor a live feed's "
            "content: a plan begins on a media type that lists file extensions, or on what a live "
            "feed delivers")
    for is_sequence in (False, True):
        with pytest.raises(SourceNotAFileTypeError) as reachable:
            graph.get_reachable_targets(models, is_sequence, 4)
        assert str(reachable.value) == said
        with pytest.raises(SourceNotAFileTypeError) as paths:
            graph.find_paths_to_exact_target(models, record_file, is_sequence, 4, 10)
        assert str(paths.value) == said
        events = []
        with pytest.raises(SourceNotAFileTypeError):
            graph.find_paths_streaming(models, record_file, is_sequence, 4, 10, None, events.append)
        assert events == [], "nothing is searched from a source that is refused"

    routes = graph.find_paths_to_exact_target(record_file, record_file, False, 4, 10)
    assert routes == [], "read, then saved, returns to the source's own type"
    graph.get_reachable_targets(record_file, False, 4)


def _targets(targets):
    """What reachable targets say, field by field."""
    return [(str(t.media_def), t.display_name, t.min_path_length, t.path_count) for t in targets]


def _routes(routes):
    """What routes say, step by step."""
    return [
        (r.description, r.total_steps, r.cap_step_count,
         [(step.step_type, str(step.from_spec), str(step.to_spec)) for step in r.steps])
        for r in routes
    ]


# TEST7284: a plan begins on a live feed's content as a sequence. A market
# quote record, the content of the fabric's live market quotes, reaches the
# JSON record file each quote is saved as, and asked as one value it is
# planned as a sequence all the same.
def test_7284_a_live_feeds_content_is_planned_as_a_sequence():
    from capdag.planner.error import SourceNotAFileTypeError

    graph, record_file = _json_record_graph()
    quote = _media("media:enc=utf8;fmt=json;market-quote;record")
    with pytest.raises(SourceNotAFileTypeError):
        graph.get_reachable_targets(quote, True, 4)

    graph.set_live_contents([quote])
    assert graph.admits_source(quote, False) is True, "one quote is planned as a sequence"
    assert graph.admits_source(record_file, False) is False, "a file is planned as asked"
    as_a_sequence = graph.get_reachable_targets(quote, True, 4)
    assert [str(t.media_def) for t in as_a_sequence] == [str(record_file)], "each quote saved as a JSON record file"
    assert _targets(graph.get_reachable_targets(quote, False, 4)) == _targets(as_a_sequence), (
        "one quote is planned as a sequence"
    )

    routes = graph.find_paths_to_exact_target(quote, record_file, True, 4, 10)
    assert len(routes) == 1, "each quote is saved"
    from_one = graph.find_paths_to_exact_target(quote, record_file, False, 4, 10)
    assert _routes(from_one) == _routes(routes), "one quote is planned as a sequence"
    events = []
    graph.find_paths_streaming(quote, record_file, False, 4, 10, None, events.append)
    assert events, "the streaming search plans one quote too"


# TEST7283: the graph of the whole fabric takes a file type to be what its
# media definition says, never what its URN's tags say, and knows what the
# fabric's live feeds deliver. A word list that lists the extension `words`
# and carries no `ext` tag is a file type: a text file reaches it, and a plan
# may begin on it. A log whose URN carries `ext=log` and whose definition
# lists no extensions is no file type and no feed's content: no plan reaches
# it or begins on it. Nor does one begin on a model list, content no feed
# delivers. A market quote, the content of the live market quotes, is planned
# as a sequence.
@pytest.mark.asyncio
async def test_7283_the_fabrics_file_types_are_the_definitions_that_list_extensions():
    from capdag.fabric.registry import FabricRegistry as Registry, StoredMediaDef
    from capdag.planner.error import SourceNotAFileTypeError

    registry = Registry.new_for_test()
    for urn, extensions in [
        ("media:enc=utf8;ext=txt", ["txt"]),
        ("media:enc=utf8", []),
        ("media:enc=utf8;word-list", ["words"]),
        ("media:enc=utf8;ext=log", []),
        ("media:enc=utf8;fmt=json;market-quote;record", []),
    ]:
        registry.add_spec(StoredMediaDef(urn=urn, media_type="text/plain", title=urn, version=1, extensions=extensions))
    registry.add_spec(StoredMediaDef(
        urn="media:live;market-quotes",
        media_type="application/x-live-feed-reference",
        title="Market Quotes Feed",
        version=1,
        metadata={"direction": "in", "content": "media:enc=utf8;fmt=json;market-quote;record"},
    ))
    registry.add_caps_to_cache([
        _make_test_cap("media:enc=utf8", "media:enc=utf8;word-list", "split-words", "Split Words"),
        _make_test_cap("media:enc=utf8", "media:enc=utf8;ext=log", "log-text", "Log Text"),
        _make_test_cap("media:enc=utf8;fmt=json;market-quote;record", "media:enc=utf8;word-list", "quote-words", "Quote Words"),
    ])

    fab = await LiveCapFab.from_fabric(registry)

    text_file = _media("media:enc=utf8;ext=txt")
    word_list = _media("media:enc=utf8;word-list")
    log = _media("media:enc=utf8;ext=log")
    quote = _media("media:enc=utf8;fmt=json;market-quote;record")
    reached = [str(t.media_def) for t in fab.get_reachable_targets(text_file, False, 4)]
    assert reached == [str(word_list)], "a text file becomes a word list, and no log"
    assert fab.admits_source(word_list, False) is False, "a word list lists the extension `words`"
    models = _media("media:enc=utf8;fmt=json;model-list;record")
    for content in (log, models):
        for is_sequence in (False, True):
            with pytest.raises(SourceNotAFileTypeError):
                fab.admits_source(content, is_sequence)
    assert fab.admits_source(quote, False) is True, "a live feed's content is planned as a sequence"


# TEST7292: the graph lists its bookends, the file types a plan may begin on:
# in the whole fabric's graph, a text file and the JSON record file a cap
# gives, the definitions that list extensions, and neither a log whose URN
# carries `ext=log` and whose definition lists none, nor a JSON record, a
# model list or a market quote.
@pytest.mark.asyncio
async def test_7292_a_graph_lists_its_bookends():
    from capdag.fabric.registry import FabricRegistry as Registry, StoredMediaDef

    text_file = "media:enc=utf8;ext=txt"
    record_file = "media:enc=utf8;ext=json;fmt=json;record"
    record = "media:enc=utf8;fmt=json;!list;record;!ext"
    log = "media:enc=utf8;ext=log"
    model_list = "media:enc=utf8;fmt=json;model-list;record"
    quote = "media:enc=utf8;fmt=json;market-quote;record"
    registry = Registry.new_for_test()
    for urn, extensions in [
        (text_file, ["txt"]),
        (record_file, ["json"]),
        (record, []),
        (log, []),
        (model_list, []),
        (quote, []),
    ]:
        registry.add_spec(StoredMediaDef(urn=urn, media_type="text/plain", title=urn, version=1, extensions=extensions))
    registry.add_caps_to_cache([
        _make_test_cap(record, record_file, "save-json", "Save as JSON Record"),
        _make_test_cap(text_file, log, "log-text", "Log Text"),
        _make_test_cap(model_list, record, "model-record", "Model Record"),
        _make_test_cap(quote, record, "quote-record", "Quote Record"),
    ])

    fab = await LiveCapFab.from_fabric(registry)

    expected = sorted((_media(record_file), _media(text_file)), key=MediaUrn.ordering_key)
    assert [str(u) for u in fab.bookends()] == [str(u) for u in expected], (
        "the definitions that list extensions, in structural order"
    )


# TEST7286: a graph synced from the caps cartridges advertise takes its
# bookends from the registry, not from what the media cache holds. A file
# type the manifest publishes and nothing has fetched yet is admitted as a
# source, its definition fetched, and the cap from it reaches the file type
# it gives.
@pytest.mark.asyncio
async def test_7286_a_synced_graph_plans_from_a_file_type_the_cache_does_not_hold():
    import json

    from capdag.fabric.cache import key_hash
    from capdag.fabric.registry import FabricRegistry as Registry, RegistryConfig, StoredMediaDef
    from tests.stub_registry import Answer, StubRegistry

    draft_urn = "media:enc=utf8;ext=tdraft;test-draft"
    output_urn = "media:enc=utf8;ext=txt;test-output;text=prose"
    draft = _media(draft_urn)
    draft_path = f"/media/{key_hash(str(draft))}/1.json"
    draft_def = json.dumps(
        StoredMediaDef(urn=str(draft), media_type="text/plain", title="Test Draft", version=1, extensions=["tdraft"]).to_dict()
    ).encode("utf-8")

    def answer(path: str) -> Answer:
        return Answer(body=draft_def) if path == draft_path else Answer(status=404)

    async with StubRegistry(answer) as stub:
        registry = Registry.new_for_test_with_config(RegistryConfig().with_anchor(stub.anchor))
        registry.list_media_in_manifest_for_test(draft_urn, 1)
        registry.add_spec(StoredMediaDef(urn=output_urn, media_type="text/plain", title="Test Output", version=1, extensions=["txt"]))
        render = _make_test_cap(draft_urn, output_urn, "render-draft", "Render Draft")
        registry.add_caps_to_cache([render])

        graph = LiveCapFab()
        await graph.sync_from_cap_urns([str(render.urn)], registry)

    assert graph.admits_source(draft, False) is False, "a file type the registry publishes, cached or not"
    reached = [str(t.media_def) for t in graph.get_reachable_targets(draft, False, 4)]
    assert reached == [str(_media(output_urn))], "a draft is rendered as text"


# TEST7434: a rebuild fetches every advertised cap's definition the cache does not hold before it builds the graph, and the fetch writes it to the cache: the graph holds the cap, its cache file is there for the next run, and a cap the manifest defines no definition of is dropped.
@pytest.mark.asyncio
async def test_7434_a_rebuild_fetches_and_caches_the_definitions_it_lacks():
    import json

    from capdag.fabric.cache import entry_path, key_hash
    from capdag.fabric.registry import FabricRegistry as Registry, RegistryConfig, StoredMediaDef, normalize_cap_urn
    from capdag.standard.caps import identity_urn
    from tests.stub_registry import Answer, StubRegistry

    input_urn = "media:enc=utf8;fetch-7434-in"
    output_urn = "media:enc=utf8;fetch-7434-out"
    fetched = _make_test_cap(input_urn, output_urn, "fetch-7434", "Fetched")
    fetched.version = 1
    unknown = _make_test_cap(input_urn, output_urn, "unknown-7434", "Unknown")
    normalized = normalize_cap_urn(str(fetched.urn))
    cap_path = f"/caps/{key_hash(normalized)}/1.json"
    body = json.dumps(fetched.to_dict()).encode("utf-8")

    def answer(path: str) -> Answer:
        return Answer(body=body) if path == cap_path else Answer(status=404)

    async with StubRegistry(answer) as stub:
        registry = Registry.new_for_test_with_config(RegistryConfig().with_anchor(stub.anchor))
        for media_urn in (input_urn, output_urn):
            registry.add_spec(StoredMediaDef(urn=media_urn, media_type="text/plain", title=media_urn, version=1))
        registry.list_cap_in_manifest_for_test(str(fetched.urn), 1)
        cache_file = entry_path(registry.cache_dir, "caps", normalized, 1)
        cache_file.unlink(missing_ok=True)

        graph = LiveCapFab()
        await graph.sync_from_cap_urns([str(identity_urn()), str(fetched.urn), str(unknown.urn)], registry)

    try:
        assert len(graph._edges) == 1, "the fetched cap is in the graph, the one the manifest does not define is dropped"
        assert cache_file.is_file(), f"the fetched definition is in the cache for the next run: {cache_file}"
    finally:
        cache_file.unlink(missing_ok=True)


# TEST7277: A patch cap's edge gives what it was sent with its change, not its declared output: JSON to YAML sent a JSON list of records file gives a YAML list of records, no file, which the save of a YAML list of records takes
def test_7277_a_patch_edge_gives_what_it_was_sent_with_its_change():
    source = _media("media:enc=utf8;ext=json;fmt=json;list;record")
    target = _media("media:enc=utf8;ext=yaml;fmt=yaml;list;record")
    graph = LiveCapFab()
    graph.sync_from_caps([
        _cap_of_urn('cap:convert-format;effect=patch;in="media:enc=utf8;fmt=json";json-to-yaml;out="media:enc=utf8;fmt=yaml;!ext"', "Convert JSON to YAML"),
        _cap_of_urn('cap:in="media:enc=utf8;fmt=yaml;list;record;!ext";out="media:enc=utf8;ext=yaml;fmt=yaml;list;record";save-as-yaml', "Save as YAML List of Records"),
    ], {source, target})

    routes = graph.find_paths_to_exact_target(source, target, False, 4, 10)
    assert len(routes) == 1, "JSON to YAML, then the save"
    assert routes[0].cap_step_count == 2
    converted = routes[0].steps[0].to_spec
    assert converted.is_equivalent(_media("media:enc=utf8;!ext;fmt=yaml;list;record")), (
        f"the patch gives a YAML list of records, no file, not {converted}"
    )


def _json_saves_graph() -> LiveCapFab:
    """The graph a YAML record is planned to a JSON file in, as the fabric
    declares its caps: YAML to JSON (a patch, keeping the record), the merge of
    YAML mappings into a JSON array (taking a sequence), and the four JSON
    saves, with the file types they read and write as bookends."""
    caps = [
        _cap_of_urn('cap:convert-format;effect=patch;in="media:enc=utf8;fmt=yaml";out="media:enc=utf8;fmt=json;!ext";yaml-to-json', "Convert YAML to JSON"),
        _cap_of_urn('cap:collect-yaml-mappings-to-json-array;in="media:enc=utf8;fmt=yaml;!list;record";out="media:enc=utf8;fmt=json;list;record"', "Merge YAML Mappings into JSON Array", sequence=True),
        _cap_of_urn('cap:in="media:enc=utf8;fmt=json;!ext";out="media:enc=utf8;ext=json;fmt=json;?list;?record";save-as-json', "Save as JSON"),
        _cap_of_urn('cap:in="media:enc=utf8;fmt=json;!list;!record;!ext";out="media:enc=utf8;ext=json;fmt=json";save-as-json', "Save as JSON Value"),
        _cap_of_urn('cap:in="media:enc=utf8;fmt=json;!list;record;!ext";out="media:enc=utf8;ext=json;fmt=json;record";save-as-json', "Save as JSON Record"),
        _cap_of_urn('cap:in="media:enc=utf8;fmt=json;list;record;!ext";out="media:enc=utf8;ext=json;fmt=json;list;record";save-as-json', "Save as JSON List of Records"),
    ]
    graph = LiveCapFab()
    graph.sync_from_caps(caps, {
        _media("media:enc=utf8;ext=yaml;fmt=yaml;record"),
        _media("media:enc=utf8;ext=json;fmt=json"),
        _media("media:enc=utf8;ext=json;fmt=json;list"),
        _media("media:enc=utf8;ext=json;fmt=json;record"),
        _media("media:enc=utf8;ext=json;fmt=json;list;record"),
    })
    return graph


def _last_titles(routes) -> list:
    return [route.steps[-1].title() for route in routes]


# TEST7275: A target is a search over what routes give: from a YAML record, every route whose output is inside the JSON file type reaches it, listed nearest to what was asked first, each with what it gives
def test_7275_routes_to_a_target_are_every_route_inside_it_nearest_first():
    graph = _json_saves_graph()
    source = _media("media:enc=utf8;ext=yaml;fmt=yaml;record")
    target = _media("media:enc=utf8;ext=json;fmt=json")

    routes = graph.find_paths_to_exact_target(source, target, False, 4, 50)
    titles = _last_titles(routes)
    for title in ("Save as JSON", "Save as JSON Record", "Save as JSON List of Records"):
        assert title in titles, f"a route ends with {title}: {titles}"
    assert (
        titles.index("Save as JSON")
        < titles.index("Save as JSON Record")
        < titles.index("Save as JSON List of Records")
    ), f"the generic save (as specific as the target), then the record save, then the list-of-records save: {titles}"
    for route in routes:
        gives = route.steps[-1].to_spec
        assert gives.satisfies(target), f"{gives} is inside {target}"
        assert route.target_media_urn.is_equivalent(gives), (
            f"the route names what it gives, {gives}, not {route.target_media_urn}"
        )


# TEST7276: A route whose output may fall outside the target does not reach it: none from a YAML record reaches a JSON file that is neither a list nor a record, and the generic save does not reach a JSON record file, which the record save does
def test_7276_a_route_that_may_give_more_than_was_asked_does_not_reach_it():
    graph = _json_saves_graph()
    source = _media("media:enc=utf8;ext=yaml;fmt=yaml;record")

    plain = _media("media:enc=utf8;ext=json;fmt=json;!list;!record")
    assert _last_titles(graph.find_paths_to_exact_target(source, plain, False, 4, 50)) == [], (
        "no save of a YAML record's content gives JSON that is surely neither a list nor a record"
    )

    record_file = _media("media:enc=utf8;ext=json;fmt=json;record")
    titles = _last_titles(graph.find_paths_to_exact_target(source, record_file, False, 4, 50))
    assert "Save as JSON Record" in titles, titles
    assert "Save as JSON" not in titles, (
        f"the generic save may write a list or a value, so it does not reach a JSON record file: {titles}"
    )


# TEST7428: A route may pass through a node inside the target before its end: with a → t1 and t1 → t2, both inside the target and both file types, the route to t1 and the route on to t2 are both found, the shorter first
def test_7428_a_route_passes_through_a_node_inside_the_target():
    graph = LiveCapFab()
    graph.add_cap(_make_test_cap("media:a", "media:t;one", "a-to-t1", "A to T1"))
    graph.add_cap(_make_test_cap("media:t;one", "media:t;two", "t1-to-t2", "T1 to T2"))
    graph.set_bookends({_media("media:a"), _media("media:t;one"), _media("media:t;two")})
    routes = graph.find_paths_to_exact_target(_media("media:a"), _media("media:t"), False, 4, 10)
    assert len(routes) == 2, "both routes are found"
    assert routes[0].target_media_urn.is_equivalent(_media("media:t;one"))
    assert routes[0].cap_step_count == 1
    assert routes[1].target_media_urn.is_equivalent(_media("media:t;two"))
    assert routes[1].cap_step_count == 2


# TEST7429: What a source can become is one target per node: from a YAML record, the generic JSON save's result is listed once, carrying the four JSON file types it may be, and its route is not counted toward the JSON record file, which only the record save gives
def test_7429_a_reached_node_is_one_target_carrying_its_bookends():
    graph = _json_saves_graph()
    source = _media("media:enc=utf8;ext=yaml;fmt=yaml;record")
    targets = graph.get_reachable_targets(source, False, 4)
    saved = _media("media:enc=utf8;ext=json;fmt=json;?list;?record")
    generic = [t for t in targets if t.media_def.is_equivalent(saved)]
    assert len(generic) == 1, "the generic save's result is listed once"
    files = sorted((_media(f) for f in (
        "media:enc=utf8;ext=json;fmt=json",
        "media:enc=utf8;ext=json;fmt=json;list",
        "media:enc=utf8;ext=json;fmt=json;record",
        "media:enc=utf8;ext=json;fmt=json;list;record",
    )), key=MediaUrn.ordering_key)
    assert generic[0].bookends == files, "with every JSON file type it may be"
    record_file = _media("media:enc=utf8;ext=json;fmt=json;record")
    record = [t for t in targets if t.media_def.is_equivalent(record_file)]
    assert len(record) == 1, "the record save's result is its own target"
    assert record[0].path_count == 1, "only the record save's route reaches it"
    assert not any(t.media_def.is_equivalent(source) for t in targets), "the source's own type is no target"


# TEST7430: A route ends on a file type, whatever its target: from a YAML record to JSON content (media:enc=utf8;fmt=json), every route found ends in a save, giving a JSON file type, and none ends on the JSON record content the conversion gives, which no file holds
def test_7430_a_route_to_content_ends_in_a_save():
    graph = _json_saves_graph()
    source = _media("media:enc=utf8;ext=yaml;fmt=yaml;record")
    routes = graph.find_paths_to_exact_target(source, _media("media:enc=utf8;fmt=json"), False, 4, 50)
    assert routes, "the saves of the converted JSON reach the target"
    content = _media("media:enc=utf8;fmt=json;record;!ext")
    for route in routes:
        assert graph.is_bookend(route.target_media_urn), f"{route.description} ends on a file type"
        assert route.steps[-1].title().startswith("Save as JSON"), f"{route.description} ends in a save"
        assert not route.target_media_urn.is_equivalent(content), "no route ends on JSON content no file holds"


# TEST1293: IDDFS round-trip does not produce paths with 0 cap steps. Identity-only round trips (no real transformation) must be excluded.
def test_1293_roundtrip_requires_cap_steps():
    graph = LiveCapFab()
    graph.add_cap(_make_test_cap("media:a", "media:b", "a-to-b", "A to B"))

    source = _media("media:a")
    graph.set_bookends({source})
    paths = graph.find_paths_to_exact_target(source, source, False, 5, 100)
    assert paths == []


# =============================================================================
# Tests ported from Rust planner/live_cap_fab.rs (1150-1154)
# =============================================================================

# TEST1150: Adding one cap creates one edge and makes its output reachable in one step.
def test_1150_add_cap_and_basic_traversal():
    graph = LiveCapFab()
    cap = _make_test_cap("media:document;ext=pdf", "media:digitized", "extract-text", "Extract Text")
    graph.add_cap(cap)
    graph.set_bookends(_all_bookends([cap]))

    assert len(graph._edges) == 1
    assert len(graph._nodes) == 2

    source = _media("media:document;ext=pdf")
    targets = graph.get_reachable_targets(source, False, 5)

    digitized_text = _media("media:digitized")
    cap_target = next(
        (t for t in targets if t.media_def.is_equivalent(digitized_text)),
        None
    )
    assert cap_target is not None, "digitized-text should be reachable"
    assert cap_target.min_path_length == 1


# TEST7216: a source is read complete: a JSON record file, which does not
# mention `list`, takes the edge of a cap whose input refuses lists, though as a
# type it may be a list; a JSON list does not.
def test_7216_a_source_takes_an_edge_it_satisfies():
    graph = LiveCapFab()
    cap = _make_test_cap(
        "media:enc=utf8;fmt=json;record;!list",
        "media:enc=utf8;fmt=yaml;record",
        "record-to-yaml",
        "Record To YAML",
    )
    graph.add_cap(cap)
    graph.set_bookends(_all_bookends([cap]) | {_media("media:enc=utf8;ext=json;fmt=json;record"), _media("media:enc=utf8;ext=json;fmt=json;list;record")})
    yaml = _media("media:enc=utf8;fmt=yaml;record")
    record = _media("media:enc=utf8;ext=json;fmt=json;record")
    assert not record.conforms_to(_media("media:enc=utf8;fmt=json;record;!list")), "as a type the file may be a list"

    def reaches(source):
        return next(
            (t for t in graph.get_reachable_targets(source, False, 5) if t.media_def.is_equivalent(yaml)),
            None,
        )

    found = reaches(record)
    assert found is not None, "the record file takes the edge to YAML"
    assert found.min_path_length == 1
    assert len(graph.find_paths_to_exact_target(record, yaml, False, 5, 10)) == 1

    assert reaches(_media("media:enc=utf8;ext=json;fmt=json;list;record")) is None, (
        "a list does not take an edge that refuses lists"
    )


# TEST7219: the exact-path search steps only into states the target is
# reachable from. Twelve kinds of dead-end data, each convertible into every
# other, give hundreds of millions of routes within eight steps; the one route
# to the target is six steps long and is found without walking them.
def test_7219_search_skips_branches_that_cannot_reach_the_target():
    graph = LiveCapFab()
    for n in range(12):
        graph.add_cap(_make_test_cap("media:start", f"media:dead;n={n}", f"into-dead-{n}", "Into Dead"))
        for m in range(12):
            if m != n:
                graph.add_cap(
                    _make_test_cap(f"media:dead;n={n}", f"media:dead;n={m}", f"dead-{n}-to-{m}", "Dead To Dead")
                )
    graph.add_cap(_make_test_cap("media:start", "media:route;n=1", "route-1", "Route 1"))
    for n in range(1, 5):
        graph.add_cap(_make_test_cap(f"media:route;n={n}", f"media:route;n={n + 1}", f"route-{n + 1}", "Route"))
    graph.add_cap(_make_test_cap("media:route;n=5", "media:finish", "finish", "Finish"))

    start, finish = _media("media:start"), _media("media:finish")
    graph.set_bookends({start, finish})
    paths = graph.find_paths_to_exact_target(start, finish, False, 8, 10)
    assert len(paths) == 1, "the one route is found"
    assert paths[0].cap_step_count == 6

    distances = graph._distances_to_exact_target(start, finish, finish.holds_file(graph._bookends), False, 8)
    assert (_media("media:dead;n=3"), False, False) not in distances, "dead-end data cannot reach the target"
    assert distances[(start, False, False)] == 6
    assert graph._distances_to_exact_target(finish, start, start.holds_file(graph._bookends), False, 8) is None


# TEST1151: A target is reached by every route giving something inside it, the nearest first: a singular result is reached by the singular route and then the list route, a list result only by the list route.
def test_1151_a_target_is_reached_by_every_route_inside_it():
    singular = _media("media:analysis-result")
    lst = _media("media:analysis-result;list")
    assert not singular.is_equivalent(lst)
    assert not lst.is_equivalent(singular)

    graph = LiveCapFab()
    graph.add_cap(_make_test_cap("media:document;ext=pdf", "media:analysis-result", "analyze", "Analyze PDF"))
    graph.add_cap(_make_test_cap("media:document;ext=pdf", "media:analysis-result;list", "analyze-multi", "Analyze PDF Multi"))

    source = _media("media:document;ext=pdf")

    # The singular target, read open, holds the list as well: both routes reach
    # it, the one giving exactly what was asked first.
    graph.set_bookends({source, singular, lst})
    paths_singular = graph.find_paths_to_exact_target(source, singular, False, 5, 10)
    assert [p.steps[0].title() for p in paths_singular] == ["Analyze PDF", "Analyze PDF Multi"], \
        "the nearest route first"

    # The list target does not hold a result that is no list: only the list
    # route reaches it.
    paths_plural = graph.find_paths_to_exact_target(source, lst, False, 5, 10)
    assert [p.steps[0].title() for p in paths_plural] == ["Analyze PDF Multi"], \
        "only the route giving a list"


# TEST1152: Path finding returns the expected two-cap chain through an intermediate media type.
def test_1152_multi_step_path():
    graph = LiveCapFab()
    graph.add_cap(_make_test_cap("media:document;ext=pdf", "media:digitized", "extract", "Extract"))
    graph.add_cap(_make_test_cap("media:digitized", "media:summary-text", "summarize", "Summarize"))

    source = _media("media:document;ext=pdf")
    target = _media("media:summary-text")
    graph.set_bookends({source, target})
    paths = graph.find_paths_to_exact_target(source, target, False, 5, 10)

    assert len(paths) == 1
    assert paths[0].total_steps == 2
    assert paths[0].steps[0].title() == "Extract"
    assert paths[0].steps[1].title() == "Summarize"


# TEST1153: Repeated path searches return the same path order for the same graph and target.
def test_1153_deterministic_ordering():
    graph = LiveCapFab()
    graph.add_cap(_make_test_cap("media:document;ext=pdf", "media:digitized", "extract-a", "Extract A"))
    graph.add_cap(_make_test_cap("media:document;ext=pdf", "media:digitized", "extract-b", "Extract B"))

    source = _media("media:document;ext=pdf")
    target = _media("media:digitized")

    graph.set_bookends({source})

    paths1 = graph.find_paths_to_exact_target(source, target, False, 5, 10)
    paths2 = graph.find_paths_to_exact_target(source, target, False, 5, 10)

    assert len(paths1) == len(paths2)
    for p1, p2 in zip(paths1, paths2):
        u1 = p1.steps[0].cap_urn
        u2 = p2.steps[0].cap_urn
        assert u1.is_equivalent(u2), \
            f"determinism: first cap URN differs across runs: {u1} vs {u2}"


# TEST1154: Syncing from caps replaces the existing graph contents with the new cap set.
def test_1154_sync_from_caps():
    graph = LiveCapFab()
    caps = [
        _make_test_cap("media:document;ext=pdf", "media:digitized", "op1", "Op1"),
        _make_test_cap("media:digitized", "media:summary-text", "op2", "Op2"),
    ]
    graph.sync_from_caps(caps, _all_bookends(caps))

    assert len(graph._edges) == 2
    assert len(graph._nodes) == 3

    new_caps = [_make_test_cap("media:image", "media:digitized", "ocr", "OCR")]
    graph.sync_from_caps(new_caps, _all_bookends(new_caps))

    assert len(graph._edges) == 1
    assert len(graph._nodes) == 2


# =============================================================================
# Tests ported from Rust planner/live_cap_fab.rs (1111-1120)
# =============================================================================

# TEST1111: ForEach works for user-provided list sources not in the graph. This is the original bug — media:enc=utf8;ext=txt;list;text=prose is a user import source, not a cap output. Previously, no ForEach edge existed for it because insert_cardinality_transitions() only pre-computed edges for cap outputs. With dynamic synthesis, ForEach is available for ANY list source.
def test_1111_foreach_for_user_provided_list_source():
    graph = LiveCapFab()

    # Cap: text → decision (accepts singular enc=utf8)
    make_decision = _make_test_cap(
        "media:enc=utf8",
        "media:decision;enc=utf8;fmt=json;record",
        "make-decision",
        "Make Decision",
    )
    graph.sync_from_caps([make_decision], _all_bookends([make_decision]) | {_media("media:enc=utf8;ext=txt;list;text=prose")})

    # Source is a user-provided list that no cap outputs
    source = _media("media:enc=utf8;ext=txt;list;text=prose")
    target = _media("media:decision;enc=utf8;fmt=json;record")

    # User provides multiple files → is_sequence=True
    paths = graph.find_paths_to_exact_target(source, target, True, 10, 20)

    # Expected path: ForEach → make_decision
    # ForEach iterates over items, make_decision accepts media:enc=utf8
    path = next(
        (
            p
            for p in paths
            if len(p.steps) == 2
            and p.steps[0].step_type == StrandStepType.FOR_EACH
            and p.steps[1].step_type == StrandStepType.CAP
        ),
        None,
    )

    assert path is not None, (
        "Should find path: ForEach → make_decision. "
        "User-provided list source media:enc=utf8;ext=txt;list;text=prose must be iterable. "
        f"Found {len(paths)} paths: {[p.description for p in paths]}"
    )

    # Verify the ForEach step correctly derives item type from list source.
    # ForEach doesn't change the media URN — same type, different shape (is_sequence)
    assert path.steps[0].media_def.is_equivalent(source), \
        "ForEach media_def should be the same as source"


# TEST1112: Collect is not synthesized during path finding. Reaching a list target type requires the cap itself to output a list type.
def test_1112_no_collect_in_path_finding():
    graph = LiveCapFab()

    summarize = _make_test_cap(
        "media:enc=utf8",
        "media:enc=utf8;summary",
        "summarize",
        "Summarize",
    )
    graph.sync_from_caps([summarize], _all_bookends([summarize]))

    source = _media("media:enc=utf8")
    # enc=utf8;list;summary is a different semantic type — can't reach it
    # without a cap that outputs it or a Collect step (not synthesized)
    target = _media("media:enc=utf8;list;summary")

    paths = graph.find_paths_to_exact_target(source, target, False, 10, 20)
    assert paths == [], \
        "Should NOT find path to list type without a cap that produces it"


# TEST1113: Multi-cap path without Collect — Collect is not synthesized
def test_1113_multi_cap_path_no_collect():
    graph = LiveCapFab()

    disbind = _make_test_cap("media:document;ext=pdf", "media:enc=utf8;page", "disbind", "Disbind PDF")
    summarize = _make_test_cap(
        "media:enc=utf8;page",
        "media:enc=utf8;summary",
        "summarize",
        "Summarize Page",
    )
    graph.sync_from_caps([disbind, summarize], _all_bookends([disbind, summarize]))

    # Scalar path: pdf → disbind → enc=utf8;page → summarize → enc=utf8;summary
    source = _media("media:document;ext=pdf")
    target = _media("media:enc=utf8;summary")

    paths = graph.find_paths_to_exact_target(source, target, False, 10, 20)
    assert paths, "Should find direct cap path"
    assert paths[0].cap_step_count == 2, "Should have 2 cap steps"


# TEST1114: Graph stores only Cap edges after sync
def test_1114_graph_stores_only_cap_edges():
    graph = LiveCapFab()

    caps = [
        _make_test_cap("media:document;ext=pdf", "media:enc=utf8;page", "disbind", "Disbind"),
        _make_test_cap(
            "media:enc=utf8;page",
            "media:enc=utf8;summary",
            "summarize",
            "Summarize",
        ),
        _make_test_cap(
            "media:enc=utf8",
            "media:decision;enc=utf8;fmt=json;record",
            "decide",
            "Decide",
        ),
    ]

    graph.sync_from_caps(caps, _all_bookends(caps))

    # All stored edges must be Cap edges
    assert len(graph._edges) == 3, "Should have exactly 3 Cap edges"
    for edge in graph._edges:
        assert edge.is_cap(), (
            f"Stored edge {edge.edge_type} should be a Cap edge, "
            "not a cardinality transition"
        )


# TEST1115: ForEach is synthesized when is_sequence=true AND caps can consume items
def test_1115_dynamic_foreach_with_is_sequence():
    graph = LiveCapFab()

    # Need a cap that accepts the source type for ForEach to be synthesized
    cap = _make_test_cap(
        "media:enc=utf8",
        "media:enc=utf8;summary",
        "summarize",
        "Summarize",
    )
    graph.sync_from_caps([cap], _all_bookends([cap]))

    source = _media("media:enc=utf8")
    edges = graph._get_outgoing_edges(source, True)

    foreach_edge = next(
        ((e, s) for (e, s) in edges if e.edge_type == LiveMachinePlanEdgeType.FOR_EACH),
        None,
    )
    assert foreach_edge is not None, \
        "Should synthesize ForEach when is_sequence=true and caps exist"

    fe, next_is_seq = foreach_edge
    assert not next_is_seq, "ForEach should flip is_sequence to false"
    assert fe.from_spec.is_equivalent(source), "ForEach from_spec should be the source"
    assert fe.to_spec.is_equivalent(source), "ForEach to_spec should be the same URN"


# TEST1116: Collect is never synthesized during path finding
def test_1116_collect_never_synthesized():
    graph = LiveCapFab()

    source = _media("media:enc=utf8;page")

    # Neither scalar nor sequence should produce Collect
    edges_scalar = graph._get_outgoing_edges(source, False)
    collect_scalar = next(
        ((e, s) for (e, s) in edges_scalar if e.edge_type == LiveMachinePlanEdgeType.COLLECT),
        None,
    )
    assert collect_scalar is None, "Should NOT synthesize Collect for scalar"

    edges_seq = graph._get_outgoing_edges(source, True)
    collect_seq = next(
        ((e, s) for (e, s) in edges_seq if e.edge_type == LiveMachinePlanEdgeType.COLLECT),
        None,
    )
    assert collect_seq is None, "Should NOT synthesize Collect for sequence"


# TEST1117: ForEach is NOT synthesized when is_sequence=false
def test_1117_no_foreach_when_not_sequence():
    graph = LiveCapFab()

    # Even with caps that could consume, ForEach requires is_sequence=true
    cap = _make_test_cap(
        "media:enc=utf8",
        "media:enc=utf8;summary",
        "summarize",
        "Summarize",
    )
    graph.sync_from_caps([cap], _all_bookends([cap]))

    source = _media("media:enc=utf8")
    edges = graph._get_outgoing_edges(source, False)

    foreach_edge = next(
        ((e, s) for (e, s) in edges if e.edge_type == LiveMachinePlanEdgeType.FOR_EACH),
        None,
    )
    assert foreach_edge is None, "Should NOT synthesize ForEach when is_sequence=false"


# TEST1118: ForEach not synthesized without cap consumers even with is_sequence=true
def test_1118_no_foreach_without_cap_consumers():
    graph = LiveCapFab()

    source = _media("media:enc=utf8")
    # Empty graph — no caps to consume items
    edges = graph._get_outgoing_edges(source, True)

    foreach_edge = next(
        ((e, s) for (e, s) in edges if e.edge_type == LiveMachinePlanEdgeType.FOR_EACH),
        None,
    )
    assert foreach_edge is None, "Should NOT synthesize ForEach without cap consumers"


# TEST1119: Strand::knit returns a single-strand Machine via the new resolver. Smoke test the registry-threaded API end-to-end.
def test_1119_strand_knit_with_registry_returns_single_strand_machine():
    cap = _make_test_cap("media:document;ext=pdf", "media:enc=utf8;ext=txt;text=prose", "extract", "Extract")
    registry = FabricRegistry.new_for_test()
    registry.add_caps_to_cache([cap])

    cap_urn = CapUrn.from_string(
        'cap:extract;in="media:document;ext=pdf";out="media:enc=utf8;ext=txt;text=prose"'
    )
    strand = Strand(
        steps=[
            StrandStep(
                step_type=StrandStepType.CAP,
                from_spec=_media("media:document;ext=pdf"),
                to_spec=_media("media:enc=utf8;ext=txt;text=prose"),
                cap_urn=cap_urn,
                step_title="Extract",
                specificity_val=0,
                input_is_sequence=False,
                output_is_sequence=False,
                inputs=[CapInput(arg_urn=_media("media:document;ext=pdf"), source=ArgSourceRef.strand_input())],
            )
        ],
        source_media_urn=_media("media:document;ext=pdf"),
        target_media_urn=_media("media:enc=utf8;ext=txt;text=prose"),
        total_steps=1,
        cap_step_count=1,
        description="pdf to txt",
    )

    machine = strand.knit(registry)
    assert machine.strand_count() == 1
    assert len(machine.strands()[0].edges()) == 1

    # Same registry → to_machine_notation produces the same canonical form
    # as the explicit knit + serialize.
    direct = strand.to_machine_notation(registry)
    via_machine = machine.to_machine_notation()
    assert direct == via_machine


# TEST1120: Strand::knit fails hard when the cap is not in the registry — the planner produces strands referencing caps that must be present in the cap registry's cache for resolution to succeed.
def test_1120_strand_knit_unknown_cap_fails_hard():
    registry = FabricRegistry.new_for_test()
    # Note: no caps added to the registry.

    cap_urn = CapUrn.from_string(
        'cap:ghost;in="media:document;ext=pdf";out="media:enc=utf8;ext=txt;text=prose"'
    )
    strand = Strand(
        steps=[
            StrandStep(
                step_type=StrandStepType.CAP,
                from_spec=_media("media:document;ext=pdf"),
                to_spec=_media("media:enc=utf8;ext=txt;text=prose"),
                cap_urn=cap_urn,
                step_title="Ghost",
                specificity_val=0,
                input_is_sequence=False,
                output_is_sequence=False,
                inputs=[CapInput(arg_urn=_media("media:document;ext=pdf"), source=ArgSourceRef.strand_input())],
            )
        ],
        source_media_urn=_media("media:document;ext=pdf"),
        target_media_urn=_media("media:enc=utf8;ext=txt;text=prose"),
        total_steps=1,
        cap_step_count=1,
        description="ghost strand",
    )

    with pytest.raises(MachineAbstractionError) as exc_info:
        strand.knit(registry)
    assert isinstance(exc_info.value, UnknownCapError)


def _split_caps():
    """`split` takes text; its main output `head`, another output `rest`, a
    sequence output `parts`, and an output `same` that carries the input
    unchanged. And `count`, which takes `rest`."""
    split = _make_test_cap("media:enc=utf8;ext=txt;text=prose", "media:enc=utf8;head", "split", "Split")
    split.set_outputs([
        CapOutput("media:enc=utf8;head", "head", "the head"),
        CapOutput("media:enc=utf8;rest", "rest", "the rest"),
        CapOutput("media:enc=utf8;part", "parts", "the parts", is_sequence=True),
        CapOutput("media:enc=utf8;same", "same", "the input").carrying_input(),
    ])
    count = _make_test_cap("media:enc=utf8;rest", "media:integer;numeric", "count", "Count")
    return split, count


def _text_step(cap: Cap, output_urn, to: str) -> StrandStep:
    return StrandStep(
        step_type=StrandStepType.CAP,
        from_spec=_media(cap.urn.in_spec()),
        to_spec=_media(to),
        cap_urn=cap.urn,
        step_title=cap.title,
        output_urn=None if output_urn is None else _media(output_urn),
        inputs=[CapInput(arg_urn=_media(cap.urn.in_spec()), source=ArgSourceRef.strand_input())],
    )


def _strand(steps):
    return Strand(
        steps=steps,
        source_media_urn=_media("media:enc=utf8;ext=txt;text=prose"),
        target_media_urn=steps[-1].to_spec,
        total_steps=len(steps),
        cap_step_count=len(steps),
        description="split then count",
    )


# TEST12847: every output of a cap other than its main one is reachable by planning: the search has an edge from the cap's input to that output's own type, and a strand that reaches it records which output it took (by URN), with that output's cardinality. An output that carries the input has no type of its own and no edge; the main output's edge is the cap's.
def test_12847_a_caps_other_outputs_are_reachable_by_planning():
    split, count = _split_caps()
    graph = LiveCapFab()
    graph.add_cap(split)
    graph.add_cap(count)
    graph.set_bookends(_all_bookends([split, count]))
    assert graph.stats()[1] == 4, "split: head, rest, parts; count: one"

    text = _media("media:enc=utf8;ext=txt;text=prose")

    def only_step(target: str) -> StrandStep:
        paths = graph.find_paths_to_exact_target(text, _media(target), False, 3, 10)
        assert len(paths) == 1, f"one path to {target}"
        assert len(paths[0].steps) == 1
        return paths[0].steps[0]

    assert only_step("media:enc=utf8;head").output_urn is None

    rest = only_step("media:enc=utf8;rest")
    assert rest.cap_urn.is_equivalent(split.urn)
    assert str(rest.output_urn) == "media:enc=utf8;rest"
    assert rest.output_is_sequence is False
    assert str(rest.to_spec) == "media:enc=utf8;rest", "the output's own type, not the effect's"

    assert only_step("media:enc=utf8;part").output_is_sequence is True, "the output's own cardinality"

    assert graph.find_paths_to_exact_target(text, _media("media:enc=utf8;same"), False, 3, 10) == [], \
        "a carried output is reached by no edge"

    # Through another output and on: count is fed by split, by token.
    paths = graph.find_paths_to_exact_target(text, _media("media:integer;numeric"), False, 3, 10)
    assert len(paths) == 1
    steps = paths[0].steps
    assert len(steps) == 2
    assert steps[0].output_urn is not None
    assert steps[1].output_urn is None
    assert steps[1].inputs[0].source == ArgSourceRef.step(steps[0].token_id)


# TEST12848: a strand that takes another output of a cap knits into a machine whose step takes that output by its name; the notation says so and reads back as the same machine. A strand that takes an output its cap does not declare as another output — an unknown URN, or the main one — is refused, naming the outputs it could take.
def test_12848_a_strand_through_another_output_knits_into_a_machine():
    from capdag.machine import UnknownStrandOutputError, parse_machine

    split, count = _split_caps()
    registry = FabricRegistry.new_for_test()
    registry.add_caps_to_cache([split, count])

    first = _text_step(split, "media:enc=utf8;rest", "media:enc=utf8;rest")
    second = _text_step(count, None, "media:integer;numeric")
    second.inputs[0] = CapInput(arg_urn=second.inputs[0].arg_urn, source=ArgSourceRef.step(first.token_id))

    machine = _strand([first, second]).knit(registry)
    split_edge = next(edge for edge in machine.strands()[0].edges() if edge.cap_urn.is_equivalent(split.urn))
    assert len(split_edge.outputs) == 1
    assert split_edge.outputs[0].output_name == "rest"
    notation = machine.to_machine_notation()
    assert "rest=" in notation
    assert parse_machine(notation, registry).is_equivalent(machine), notation

    for wrong in ["media:enc=utf8;nowhere", "media:enc=utf8;head"]:
        with pytest.raises(UnknownStrandOutputError) as refused:
            _strand([_text_step(split, wrong, wrong)]).knit(registry)
        assert refused.value.output_urn == wrong
        assert refused.value.declared == ["media:enc=utf8;rest", "media:enc=utf8;part", "media:enc=utf8;same"]


# TEST12877: a sink is never a step of a path. A discard takes anything and produces nothing; with it in the graph, text reached `media:void`, which conforms to `media:`, and went on into a cap that takes anything — a path to the target through a value that never exists.
def test_12877_a_sink_is_never_a_step_of_a_path():
    from capdag.standard.caps import discard_cap

    discard = discard_cap()
    render = _make_test_cap("media:enc=utf8;ext=txt;text=prose", "media:ext=png;image", "render", "Render")
    thumbnail = _make_test_cap("media:", "media:ext=png;image", "thumbnail", "Thumbnail")
    graph = LiveCapFab()
    graph.add_cap(discard)
    graph.add_cap(render)
    graph.add_cap(thumbnail)
    graph.set_bookends(_all_bookends([render, thumbnail]))
    assert graph.stats()[1] == 2, "the sink adds no edge"

    paths = graph.find_paths_to_exact_target(
        _media("media:enc=utf8;ext=txt;text=prose"), _media("media:ext=png;image"), False, 4, 50
    )
    titles = [[step.title() for step in path.steps] for path in paths]
    # Render, thumbnail on the text itself, and a thumbnail of what was rendered.
    assert titles == [["Render"], ["Thumbnail"], ["Render", "Thumbnail"]]
    for path in paths:
        assert not any(step.to_spec.is_void() for step in path.steps), titles


# TEST8062: An abstract cap is a dispatch umbrella, backed by no cartridge, and
# never a runnable edge of the graph; the concrete cap of the same shape is one
def test_8062_abstract_cap_excluded_from_graph():
    umbrella = _make_test_cap("media:document", "media:enc=utf8;page;text=prose", "disbind", "Disbind")
    umbrella.is_abstract = True
    graph = LiveCapFab()
    before = graph.stats()
    graph.add_cap(umbrella)
    assert graph.stats() == before
    graph.add_cap(_make_test_cap("media:document;ext=pdf", "media:enc=utf8;page;text=prose", "disbind", "Disbind PDF"))
    assert graph.stats()[1] == before[1] + 1


_PAGED = "media:document;ext=pdf"
_PROSE = "media:enc=utf8;text=prose"
_PROSE_FILE = "media:enc=utf8;ext=txt;text=prose"


def _paged_graph(marked: bool = True) -> LiveCapFab:
    """A document taken apart into pages of prose, prose joined, documents merged,
    prose summed up, and prose written from a prompt, which says so when
    ``marked``."""
    write = _make_test_cap(_PROSE, _PROSE_FILE, "write", "Write")
    if marked:
        write.metadata["main_input"] = "instruction"
    graph = LiveCapFab()
    for cap in [
        _make_test_cap(_PAGED, _PROSE_FILE, "take-pages", "Pages", output_is_sequence=True),
        _make_test_cap(_PROSE, _PROSE_FILE, "join", "Join", input_is_sequence=True),
        _make_test_cap(_PAGED, _PAGED, "merge", "Merge", input_is_sequence=True),
        _make_test_cap(_PROSE, _PROSE_FILE, "sum-up", "Sum Up"),
        write,
    ]:
        graph.add_cap(cap)
    graph.set_bookends({_media(_PAGED), _media(_PROSE_FILE)})
    return graph


def _routes_to_prose(graph: LiveCapFab, source: str, is_sequence: bool = False) -> list:
    routes = graph.find_paths_to_exact_target(_media(source), _media(_PROSE_FILE), is_sequence, 6, 50)
    return [" > ".join(
        "ForEach" if step.step_type == StrandStepType.FOR_EACH else step.title() for step in route.steps
    ) for route in routes]


# TEST7497: One result for the whole of what was given comes before one for each
# part: a document's text, then the text of each page, then the summary of the
# document, then a summary of each page. Several documents are each taken whole
def test_7497_the_whole_comes_before_its_parts():
    graph = _paged_graph()
    assert _routes_to_prose(graph, _PAGED) == [
        "Pages > Join", "Pages", "Pages > Join > Sum Up", "Pages > ForEach > Sum Up",
    ]
    assert _routes_to_prose(graph, _PAGED, True)[:2] == ["ForEach > Pages > Join", "ForEach > Pages"]


# TEST7498: A route may end with one step that keeps the type and count in hand,
# making something else of the same form: a text's summary is a text. Nothing
# follows it, and no route uses a cap twice
def test_7498_a_last_step_may_keep_the_type_in_hand():
    graph = _paged_graph()
    assert _routes_to_prose(graph, _PROSE_FILE) == ["Sum Up"]
    for route in _routes_to_prose(graph, _PAGED, True):
        assert route.count("Join") <= 1 and route.count("Sum Up") <= 1, route
        assert "Sum Up >" not in route, route


# TEST7499: A cap that takes several values and gives one inside what it takes is
# no step where there is one value alone, in the routes to a target and in what a
# source can become; the parts a step made of it are joined, and so are the values
# given together
def test_7499_one_value_is_not_joined():
    table = "media:enc=utf8;ext=csv;fmt=csv"
    graph = LiveCapFab()
    graph.add_cap(_make_test_cap("media:enc=utf8", _PROSE_FILE, "join-any", "Join Any", input_is_sequence=True))
    graph.set_bookends({_media(table), _media(_PROSE_FILE)})
    assert _routes_to_prose(graph, table) == []
    assert _routes_to_prose(graph, table, True) == ["Join Any"]
    assert graph.get_reachable_targets(_media(table), False, 4) == []
    assert len(graph.get_reachable_targets(_media(table), True, 4)) == 1
    assert _routes_to_prose(_paged_graph(), _PAGED)[0] == "Pages > Join"


# TEST7500: A cap whose definition says that its main input is an instruction is in
# no route the planner finds; one that says nothing is
def test_7500_a_cap_given_an_instruction_is_no_step_of_the_planner():
    assert "Write" not in _routes_to_prose(_paged_graph(), _PROSE_FILE)
    assert "Write" in _routes_to_prose(_paged_graph(marked=False), _PROSE_FILE)
