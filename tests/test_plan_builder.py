"""Tests for plan builder argument requirement models."""

import json

import pytest

from capdag.cap.definition import Cap, CapArg, CapOutput, StdinSource
from capdag.fabric.registry import FabricRegistry
from capdag.media.spec import MediaValidation, ResolvedMediaDef
from capdag.planner.live_cap_fab import (
    StepToken,
    StepTokenError,
    StrandStep,
    StrandStepType,
)
from capdag.planner.plan_builder import (
    ArgumentInfo,
    ArgumentResolution,
    MachinePlanBuilder,
    ShapeValidation,
)
from capdag.urn.cap_urn import CapUrn
from capdag.urn.media_urn import MediaUrn


def _make_test_cap(op: str, in_spec: str, out_spec: str, title: str) -> Cap:
    urn = CapUrn.from_string(f'cap:{op};in="{in_spec}";out="{out_spec}"')
    cap = Cap.with_description(urn, title, ["test-command"], f"{title} cap")
    cap.add_arg(
        CapArg(
            media_urn=str(urn.in_spec()), name="input",
            required=True,
            sources=[StdinSource(str(urn.in_spec()))],
        )
    )
    cap.add_output(CapOutput(str(urn.out_spec()), "output", f"{title} output"))
    return cap


def _shape(urn: str, validation=None, schema=None) -> ResolvedMediaDef:
    """A resolved definition of ``urn`` with the given rules and schema."""
    return ResolvedMediaDef(media_urn=urn, media_type="text/plain", validation=validation, schema=schema)


# TEST765: rules with no constraint are no rules: a definition declaring empty validation and no schema leaves the argument unrestricted
def test_765_shape_validations_empty():
    validations = MachinePlanBuilder.shape_validations([_shape("media:integer", MediaValidation())])
    assert validations == [], "empty rules restrict nothing"


# TEST766: a definition's rules are the argument's one entry, named by the definition, its keys serialized as JSON fields
def test_766_shape_validations_with_constraints():
    validations = MachinePlanBuilder.shape_validations(
        [_shape("media:integer", MediaValidation(min=50.0, max=2000.0))]
    )
    assert len(validations) == 1
    assert validations[0].media_urn == "media:integer"
    rules = validations[0].validation
    assert rules is not None, "the rules are carried"
    assert rules["min"] == 50.0
    assert rules["max"] == 2000.0
    assert validations[0].schema is None


# TEST767: Tests ArgumentInfo struct serialization to JSON Verifies that argument metadata including resolution status and validation is correctly serialized
def test_767_argument_info_serialization():
    arg_info = ArgumentInfo(
        name="width",
        media_urn="media:integer",
        description="Width in pixels",
        resolution=ArgumentResolution.HAS_DEFAULT,
        default_value=200,
        is_required=False,
        is_sequence=False,
        validations=[ShapeValidation("media:integer", {"min": 50, "max": 2000})],
    )
    payload = json.dumps(arg_info.to_dict())
    assert '"name": "width"' in payload or '"name":"width"' in payload
    assert '"resolution": "has_default"' in payload or '"resolution":"has_default"' in payload
    assert '"default_value": 200' in payload or '"default_value":200' in payload
    assert json.loads(payload)["validations"] == [
        {"media_urn": "media:integer", "validation": {"min": 50, "max": 2000}, "schema": None}
    ]


# TEST8489: an argument whose type names a set of values carries the rules of each shape, each named by its definition, the schema among them; when one shape's definition declares no rules, that shape takes every value and the argument carries none
def test_8489_shape_validations_of_a_set_of_values():
    small = _shape("media:enc=utf8;size=small", MediaValidation(max_length=3))
    large = _shape("media:enc=utf8;size=large", schema={"type": "string", "minLength": 10})
    validations = MachinePlanBuilder.shape_validations([large, small])
    assert [v.media_urn for v in validations] == ["media:enc=utf8;size=large", "media:enc=utf8;size=small"]
    assert validations[0].schema == large.schema
    assert validations[0].validation is None
    assert validations[1].validation["max_length"] == 3
    any_size = _shape("media:enc=utf8;size=any")
    assert MachinePlanBuilder.shape_validations([small, any_size]) == []


# TEST991: Tests duplicate detection identifies caps with identical URNs Verifies that check_for_duplicate_caps() returns an error when multiple caps share the same cap_urn
def test_991_detects_duplicate_cap_urns():
    caps = [
        _make_test_cap("disbind", "media:document;ext=pdf", "media:disbound-pages;enc=utf8;list", "Disbind PDF"),
        _make_test_cap("disbind", "media:document;ext=pdf", "media:disbound-pages;enc=utf8;list", "Disbind PDF Again"),
    ]

    try:
        MachinePlanBuilder.check_for_duplicate_caps(caps)
        assert False, "Expected duplicate cap URN detection"
    except ValueError as exc:
        message = str(exc)
        assert "Duplicate cap_urn detected" in message
        assert "disbind" in message
        assert "media:document;ext=pdf" in message


# TEST880: Tests duplicate detection passes for caps with unique URN combinations Verifies that check_for_duplicate_caps() correctly accepts caps with different op/in/out combinations
def test_880_no_duplicates_with_unique_caps():
    caps = [
        _make_test_cap("extract-metadata", "media:document;ext=pdf", "media:enc=utf8;file-metadata;record", "Extract Metadata"),
        _make_test_cap("extract-outline", "media:document;ext=pdf", "media:document-outline;enc=utf8;record", "Extract Outline"),
        _make_test_cap("disbind", "media:document;ext=pdf", "media:disbound-pages;enc=utf8;list", "Disbind PDF"),
    ]

    assert MachinePlanBuilder.check_for_duplicate_caps(caps) == 3


# TEST992: Tests caps with different operations but same input/output types are not duplicates Verifies that only the complete URN (including op) is used for duplicate detection
def test_992_different_ops_same_types_not_duplicates():
    caps = [
        _make_test_cap("disbind", "media:document;ext=pdf", "media:disbound-pages;enc=utf8;list", "Disbind"),
        _make_test_cap("grind", "media:document;ext=pdf", "media:disbound-pages;enc=utf8;list", "Grind"),
    ]

    assert MachinePlanBuilder.check_for_duplicate_caps(caps) == 2


# TEST993: Tests caps with same operation but different input types are not duplicates Verifies that input type differences distinguish caps with the same operation name
def test_993_same_op_different_input_types_not_duplicates():
    caps = [
        _make_test_cap("extract-metadata", "media:document;ext=pdf", "media:enc=utf8;file-metadata;record", "Extract PDF Metadata"),
        _make_test_cap("extract-metadata", "media:enc=utf8;ext=txt;text=prose", "media:enc=utf8;file-metadata;record", "Extract TXT Metadata"),
    ]

    assert MachinePlanBuilder.check_for_duplicate_caps(caps) == 2


# TEST1019: an argument whose one definition declares neither rules nor a schema is unrestricted: it carries no validations
def test_1019_shape_validations_none():
    validations = MachinePlanBuilder.shape_validations([_shape("media:integer")])
    assert validations == [], "a definition with no rules restricts nothing"


# TEST1462: An unidentified step is not a state the program can hold. StepToken is the type that makes it so - minting is the only way to create one and parse, the sole path back from text, refuses an empty id
def test_1462_a_step_token_cannot_be_empty():
    with pytest.raises(StepTokenError):
        StepToken.parse("")

    # Decoding is the one boundary where a strand arrives as data rather than
    # being constructed, so it is the one place the illegal state could enter.
    with pytest.raises(StepTokenError):
        StrandStep(
            step_type=StrandStepType.FOR_EACH,
            from_spec=MediaUrn.from_string("media:ext=txt;text=prose"),
            to_spec=MediaUrn.from_string("media:ext=txt;text=prose"),
            token_id="",
        )

    # A minted token survives the round trip through its text unchanged.
    minted = StepToken.mint()
    assert StepToken.parse(str(minted)) == minted
