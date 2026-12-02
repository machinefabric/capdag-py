"""Tests for media_def module

Full test coverage matching Rust reference implementation.
Tests media URN resolution, media definitions, and validation.
"""

import pytest
import tempfile
from pathlib import Path

from capdag.media.spec import (
    MediaDef,
    ResolvedMediaDef,
    resolve_media_urn,
    validate_media_defs_no_duplicates,
    MediaDefError,
    UnresolvableMediaUrn,
    DuplicateMediaUrn,
)
from capdag.media.registry import (
    FabricRegistry,
    StoredMediaDef,
    normalize_media_urn,
    NotFoundError,
)


# Helper to create a test registry
async def create_test_registry():
    """Create a registry for testing"""
    temp_dir = Path(tempfile.mkdtemp())
    cache_dir = temp_dir / "media"
    cache_dir.mkdir(parents=True, exist_ok=True)
    return FabricRegistry.new_for_test(cache_dir)


# =============================================================================
# Media URN resolution tests
# =============================================================================


# TEST88: Resolving a media URN seeded into the registry returns the seeded spec verbatim. A regression in the registry-resolution path would surface as a `None`-shaped result here, since there is no local-override fallback to mask it.
@pytest.mark.asyncio
async def test_088_resolve_seeded_spec():
    registry = await create_test_registry()
    registry.add_spec(StoredMediaDef(
        urn="media:enc=utf8",
        media_type="text/plain",
        title="Textable",
    ))
    [resolved] = await resolve_media_urn("media:enc=utf8", registry)
    assert resolved.media_type == "text/plain"
    assert resolved.profile_uri is None


# TEST89: A seeded record-shaped media def carries its schema and profile_uri intact through resolution. Catches a regression that dropped optional fields when copying into ResolvedMediaDef.
@pytest.mark.asyncio
async def test_089_resolve_seeded_record_spec():
    registry = await create_test_registry()
    schema = {
        "type": "object",
        "properties": {"name": {"type": "string"}},
    }
    registry.add_spec(StoredMediaDef(
        urn="media:enc=utf8;fmt=json;output-spec;record",
        media_type="application/json",
        title="Output Spec",
        profile_uri="https://example.com/schema/output",
        schema=schema,
    ))
    [resolved] = await resolve_media_urn("media:enc=utf8;fmt=json;output-spec;record", registry)
    assert resolved.media_type == "application/json"
    assert resolved.profile_uri == "https://example.com/schema/output"
    assert resolved.schema == schema


# TEST93: Resolving a URN that is neither in the registry cache nor available online fails hard. A regression that made the fail path silently return a stub `ResolvedMediaDef` would surface here as a missing error.
@pytest.mark.asyncio
async def test_093_resolve_unresolvable_fails_hard():
    registry = await create_test_registry()
    registry.set_offline(True)
    with pytest.raises(UnresolvableMediaUrn) as exc_info:
        await resolve_media_urn("media:completely-unknown-urn-not-in-registry", registry)
    assert exc_info.value.media_urn == "media:completely-unknown-urn-not-in-registry"
    assert exc_info.value.shape == "media:completely-unknown-urn-not-in-registry"


# =============================================================================
# MediaDef serialization tests
# =============================================================================


# TEST95: Test MediaDef serializes with required fields and skips None fields
def test_095_media_def_def_serialize():
    spec_def = MediaDef(
        urn="media:enc=utf8;fmt=json;test",
        media_type="application/json",
        title="Test Media",
        profile_uri="https://example.com/profile",
        schema=None,
        description=None,
        validation=None,
        metadata=None,
        extensions=[],
    )
    data = spec_def.to_dict()
    assert data["urn"] == "media:enc=utf8;fmt=json;test"
    assert data["media_type"] == "application/json"
    assert data["profile_uri"] == "https://example.com/profile"
    assert data["title"] == "Test Media"
    # None schema is skipped
    assert "schema" not in data
    # None description is also skipped
    assert "description" not in data


# TEST96: Test deserializing MediaDef from JSON object
def test_096_media_def_def_deserialize():
    data = {
        "urn": "media:enc=utf8;fmt=json;test",
        "media_type": "application/json",
        "title": "Test"
    }
    spec_def = MediaDef.from_dict(data)
    assert spec_def.urn == "media:enc=utf8;fmt=json;test"
    assert spec_def.media_type == "application/json"
    assert spec_def.title == "Test"
    assert spec_def.profile_uri is None


# =============================================================================
# Duplicate URN validation tests
# =============================================================================


# TEST97: Test duplicate URN validation catches duplicates
def test_097_validate_no_duplicate_urns_catches_duplicates():
    media_defs = [
        MediaDef(
            urn="media:dup;enc=utf8;fmt=json",
            media_type="application/json",
            title="First",
        ),
        MediaDef(
            urn="media:dup;enc=utf8;fmt=json",
            media_type="application/json",
            title="Second",
        ),  # duplicate
    ]
    with pytest.raises(DuplicateMediaUrn) as exc_info:
        validate_media_defs_no_duplicates(media_defs)
    assert "media:dup;enc=utf8;fmt=json" in str(exc_info.value)


# TEST98: Test duplicate URN validation passes for unique URNs
def test_098_validate_no_duplicate_urns_passes_for_unique():
    media_defs = [
        MediaDef(
            urn="media:enc=utf8;first;fmt=json",
            media_type="application/json",
            title="First",
        ),
        MediaDef(
            urn="media:enc=utf8;fmt=json;second",
            media_type="application/json",
            title="Second",
        ),
    ]
    # Should not raise
    validate_media_defs_no_duplicates(media_defs)


# =============================================================================
# ResolvedMediaDef tests
# =============================================================================


# TEST99: The identity media (`media:`) carries no encoding, no record marker, and no format. The old is_binary() delegate is gone (binary/text is no longer a distinction); a media is text-representable iff it declares enc=.
def test_099_resolved_is_binary():
    resolved = ResolvedMediaDef(
        media_urn="media:",
        media_type="application/octet-stream",
        profile_uri=None,
        schema=None,
        title=None,
        description=None,
        documentation=None,
        validation=None,
        metadata=None,
        extensions=[],
    )
    assert resolved._parse_media_urn().get_tag("enc") is None
    assert not resolved.is_record()
    assert not resolved.is_json()


# TEST100: Test ResolvedMediaDef is_record returns true when record marker is present
def test_100_resolved_is_record():
    resolved = ResolvedMediaDef(
        media_urn="media:enc=utf8;record",
        media_type="application/json",
        profile_uri=None,
        schema=None,
        title=None,
        description=None,
        validation=None,
        metadata=None,
        extensions=[],
    )
    assert resolved.is_record()
    assert resolved.is_scalar()  # record without list marker is scalar cardinality
    assert not resolved.is_list()


# TEST101: Test ResolvedMediaDef is_scalar returns true when list marker is absent
def test_101_resolved_is_scalar():
    resolved = ResolvedMediaDef(
        media_urn="media:enc=utf8",
        media_type="text/plain",
        profile_uri=None,
        schema=None,
        title=None,
        description=None,
        validation=None,
        metadata=None,
        extensions=[],
    )
    assert resolved.is_scalar()
    assert not resolved.is_record()
    assert not resolved.is_list()


# TEST102: Test ResolvedMediaDef is_list returns true when list marker is present
def test_102_resolved_is_list():
    resolved = ResolvedMediaDef(
        media_urn="media:enc=utf8;list",
        media_type="application/json",
        profile_uri=None,
        schema=None,
        title=None,
        description=None,
        validation=None,
        metadata=None,
        extensions=[],
    )
    assert resolved.is_list()
    assert not resolved.is_record()
    assert not resolved.is_scalar()


# TEST103: Test ResolvedMediaDef is_json returns true when json tag is present
def test_103_resolved_is_json():
    resolved = ResolvedMediaDef(
        media_urn="media:enc=utf8;fmt=json;record",
        media_type="application/json",
        profile_uri=None,
        schema=None,
        title=None,
        description=None,
        validation=None,
        metadata=None,
        extensions=[],
    )
    assert resolved.is_json()
    assert resolved.is_record()


# TEST104: Test ResolvedMediaDef text-representability is carried by the enc= tag
def test_104_resolved_is_text():
    resolved = ResolvedMediaDef(
        media_urn="media:enc=utf8",
        media_type="text/plain",
        profile_uri=None,
        schema=None,
        title=None,
        description=None,
        validation=None,
        metadata=None,
        extensions=[],
    )
    assert resolved._parse_media_urn().exact_value("enc") == "utf8"
    assert not resolved.is_json()


# =============================================================================
# Metadata propagation tests
# =============================================================================


# TEST105: Test metadata propagates from media def def to resolved media def
@pytest.mark.asyncio
async def test_105_metadata_propagation():
    registry = await create_test_registry()
    registry.add_spec(StoredMediaDef(
        urn="media:custom-setting",
        media_type="text/plain",
        title="Custom Setting",
        profile_uri="https://example.com/schema",
        description="A custom setting",
        metadata={
            "category_key": "interface",
            "ui_type": "SETTING_UI_TYPE_CHECKBOX",
        },
    ))

    [resolved] = await resolve_media_urn("media:custom-setting", registry)
    assert resolved.metadata is not None
    assert resolved.metadata.get("category_key") == "interface"
    assert resolved.metadata.get("ui_type") == "SETTING_UI_TYPE_CHECKBOX"


# TEST106: Test metadata and validation can coexist in media definition
@pytest.mark.asyncio
async def test_106_metadata_with_validation():
    registry = await create_test_registry()
    registry.add_spec(StoredMediaDef(
        urn="media:bounded-number;numeric",
        media_type="text/plain",
        title="Bounded Number",
        profile_uri="https://example.com/schema",
        validation={"min": 0.0, "max": 100.0},
        metadata={
            "category_key": "inference",
            "ui_type": "SETTING_UI_TYPE_SLIDER",
        },
    ))

    [resolved] = await resolve_media_urn("media:bounded-number;numeric", registry)

    # Verify validation
    assert resolved.validation is not None
    assert resolved.validation.min == 0.0
    assert resolved.validation.max == 100.0

    # Verify metadata
    assert resolved.metadata is not None
    assert resolved.metadata.get("category_key") == "inference"


# =============================================================================
# Extension field tests
# =============================================================================


# TEST107: Test extensions field propagates from media def def to resolved
@pytest.mark.asyncio
async def test_107_extensions_propagation():
    registry = await create_test_registry()
    registry.add_spec(StoredMediaDef(
        urn="media:custom-pdf",
        media_type="application/pdf",
        title="PDF Document",
        profile_uri="https://capdag.com/schema/pdf",
        description="A PDF document",
        extensions=["pdf"],
    ))

    [resolved] = await resolve_media_urn("media:custom-pdf", registry)
    assert resolved.extensions == ["pdf"]


# TEST892: Test extensions serializes/deserializes correctly in MediaDef
def test_892_extensions_serialization():
    spec_def = MediaDef(
        urn="media:json-data",
        media_type="application/json",
        title="JSON Data",
        profile_uri="https://example.com/profile",
        schema=None,
        description=None,
        validation=None,
        metadata=None,
        extensions=["json"],
    )
    data = spec_def.to_dict()
    assert data["extensions"] == ["json"]

    # Deserialize and verify
    parsed = MediaDef.from_dict(data)
    assert parsed.extensions == ["json"]


# TEST893: Test extensions can coexist with metadata and validation
@pytest.mark.asyncio
async def test_893_extensions_with_metadata_and_validation():
    registry = await create_test_registry()
    registry.add_spec(StoredMediaDef(
        urn="media:custom-output;enc=utf8;fmt=json",
        media_type="application/json",
        title="Custom Output",
        profile_uri="https://example.com/schema",
        validation={"min_length": 1, "max_length": 1000},
        metadata={"category": "output"},
        extensions=["json"],
    ))

    [resolved] = await resolve_media_urn("media:custom-output;enc=utf8;fmt=json", registry)

    # Verify all fields are present
    assert resolved.validation is not None
    assert resolved.metadata is not None
    assert resolved.extensions == ["json"]


# TEST894: Test multiple extensions in a media def
@pytest.mark.asyncio
async def test_894_multiple_extensions():
    registry = await create_test_registry()
    registry.add_spec(StoredMediaDef(
        urn="media:ext=jpeg;image",
        media_type="image/jpeg",
        title="JPEG Image",
        profile_uri="https://capdag.com/schema/jpeg",
        description="JPEG image data",
        extensions=["jpg", "jpeg"],
    ))

    [resolved] = await resolve_media_urn("media:ext=jpeg;image", registry)
    assert resolved.extensions == ["jpg", "jpeg"]
    assert len(resolved.extensions) == 2


# =============================================================================
# Media URN Registry tests (607-610, 614-617)
# =============================================================================


# TEST607: file_media_for_extension answers no file type for an extension no
# definition of the manifest declares
@pytest.mark.asyncio
async def test_607_file_media_for_an_unknown_extension_is_none():
    registry = FabricRegistry.new_for_test(Path(tempfile.mkdtemp()) / "media")
    registry.add_spec(StoredMediaDef(
        urn="media:document;ext=pdf",
        media_type="application/pdf",
        title="PDF Document",
        extensions=["pdf"],
    ))
    defs = await registry.file_media_for_extension("zzzzunknown")
    assert defs == [], f"no definition declares .zzzzunknown, got {[d.urn for d in defs]}"


# TEST608: file_media_for_extension answers the file media definitions that
# list the extension, whatever its case
@pytest.mark.asyncio
async def test_608_file_media_for_extension_lists_the_declaring_definitions():
    registry = FabricRegistry.new_for_test(Path(tempfile.mkdtemp()) / "media")
    registry.add_spec(StoredMediaDef(
        urn="media:document;ext=pdf",
        media_type="application/pdf",
        title="PDF Document",
        extensions=["pdf"],
    ))
    lower = [d.urn for d in await registry.file_media_for_extension("pdf")]
    assert lower == ["media:document;ext=pdf"]
    upper = [d.urn for d in await registry.file_media_for_extension("PDF")]
    assert lower == upper


# TEST609: a definition that lists an extension but carries no `ext=`
# file-type tag is content, not a file type: it is never a file type of the
# extension, even when it is cached
@pytest.mark.asyncio
async def test_609_content_types_that_list_an_extension_are_no_file_types():
    registry = FabricRegistry.new_for_test(Path(tempfile.mkdtemp()) / "media")
    registry.add_spec(StoredMediaDef(
        urn="media:download-result;enc=utf8;fmt=json;record",
        media_type="application/json",
        title="Model Download Result",
        extensions=["json"],
    ))
    registry.add_spec(StoredMediaDef(
        urn="media:enc=utf8;ext=json;fmt=json",
        media_type="application/json",
        title="JSON File",
        extensions=["json"],
    ))
    urns = [d.urn for d in await registry.file_media_for_extension("json")]
    assert urns == ["media:enc=utf8;ext=json;fmt=json"]


# TEST610: get_cached_media_def answers NotFound for a media def the manifest
# does not name, and the def for a known one
def test_610_get_cached_spec():
    registry = FabricRegistry.new_for_test(Path(tempfile.mkdtemp()) / "media")

    # Unknown spec
    with pytest.raises(NotFoundError):
        registry.get_cached_media_def("media:nonexistent;xyzzy")

    # Add a spec and verify we can retrieve it
    spec = StoredMediaDef(
        urn="media:enc=utf8;spec;test",
        media_type="text/plain",
        title="Test Spec",
    )
    normalized = normalize_media_urn(spec.urn)
    registry.cached_specs[normalized] = spec

    retrieved = registry.get_cached_media_def("media:enc=utf8;spec;test")
    assert retrieved is not None, "Should find spec by URN"
    assert retrieved.title == "Test Spec"


# TEST618: Verify profile schema registry creation succeeds with temp cache
def test_618_registry_creation():
    cache_dir = Path(tempfile.mkdtemp()) / "media"
    registry = FabricRegistry.new_for_test(cache_dir)
    assert registry.cache_dir.exists()


# TEST615 (deleted): exercised the private `_cache_key` method that
# does not exist on the unified FabricRegistry. The on-disk cache key
# scheme is an implementation detail of the persistence layer; no
# user-observable behavior depends on a particular hashing strategy.


# TEST616: Verify StoredMediaDef converts to MediaDef preserving all fields
def test_616_stored_media_def_to_def():
    spec = StoredMediaDef(
        urn="media:document;ext=pdf",
        media_type="application/pdf",
        title="PDF Document",
        profile_uri="https://capdag.com/schema/pdf",
        description="PDF document data",
        extensions=["pdf"],
    )

    d = spec.to_dict()
    assert d["urn"] == "media:document;ext=pdf"
    assert d["media_type"] == "application/pdf"
    assert d["title"] == "PDF Document"
    assert d["description"] == "PDF document data"
    assert d["extensions"] == ["pdf"]


# TEST617: Verify normalize_media_urn produces consistent non-empty results
def test_617_normalize_media_urn():
    urn1 = normalize_media_urn("media:string")
    urn2 = normalize_media_urn("media:string")
    assert urn1
    assert urn2


# =============================================================================
# Documentation propagation / round-trip / lifecycle tests
# =============================================================================


# TEST288: Documentation propagates from MediaDef through resolve_media_urn into ResolvedMediaDef. This is the resolution path used by every consumer that asks the registry for a media def — info panels, the cap navigator, the UI — so a regression here makes the new field invisible everywhere.
@pytest.mark.asyncio
async def test_288_media_documentation_propagates_through_resolve():
    registry = await create_test_registry()
    body = "## Markdown body\n\nWith `code` and a [link](https://example.com)."
    registry.add_spec(StoredMediaDef(
        urn="media:doc-test;enc=utf8",
        media_type="text/plain",
        title="Documented",
        description="short desc",
        documentation=body,
    ))

    [resolved] = await resolve_media_urn("media:doc-test;enc=utf8", registry)
    assert resolved.documentation == body, \
        "documentation must propagate from MediaDef into ResolvedMediaDef"
    # The short description must remain distinct from the long
    # documentation body — they are different fields with different
    # semantics, and the resolver must not collapse one into the other.
    assert resolved.description == "short desc"


# TEST289: MediaDef serializes documentation only when present and round-trips losslessly. Mirrors TEST1127/1128 for the cap side.
def test_289_media_def_def_documentation_round_trip():
    body = "Body with newline\nand backslash \\"
    with_doc = MediaDef(
        urn="media:rt-test",
        media_type="text/plain",
        title="Round Trip",
        documentation=body,
    )
    data = with_doc.to_dict()
    assert "documentation" in data
    parsed = MediaDef.from_dict(data)
    assert parsed.documentation == body

    without_doc = MediaDef(
        urn="media:rt-test-2",
        media_type="text/plain",
        title="No Doc",
        documentation=None,
    )
    data2 = without_doc.to_dict()
    assert "documentation" not in data2, \
        f"documentation must be omitted from MediaDef JSON when None, got: {data2}"


# TEST1133: MediaDef set/clear lifecycle for documentation. Catches a regression where the setter or clearer accidentally writes to or reads from `description` (the short field) instead of `documentation` (the long markdown body).
def test_1133_media_def_def_documentation_lifecycle():
    spec = MediaDef(
        urn="media:doc-test",
        media_type="text/plain",
        title="Doc Test",
        description="short",
        documentation=None,
    )
    assert spec.get_documentation() is None
    assert spec.description == "short"

    spec.set_documentation("body")
    assert spec.get_documentation() == "body"
    # setter must not touch description
    assert spec.description == "short"

    spec.clear_documentation()
    assert spec.get_documentation() is None
    # clearer must not touch description
    assert spec.description == "short"


# =============================================================================
# Resolve custom media defs from the registry
# =============================================================================


# TEST6282: Test resolving a custom media URN from a registry-seeded media def
@pytest.mark.asyncio
async def test_6282_resolve_custom_media_def():
    registry = await create_test_registry()
    registry.add_spec(StoredMediaDef(
        urn="media:custom-spec;enc=utf8;fmt=json",
        media_type="application/json",
        title="Custom Spec",
        profile_uri="https://example.com/schema",
    ))
    [resolved] = await resolve_media_urn("media:custom-spec;enc=utf8;fmt=json", registry)
    assert resolved.media_urn == "media:custom-spec;enc=utf8;fmt=json"
    assert resolved.media_type == "application/json"
    assert resolved.profile_uri == "https://example.com/schema"
    assert resolved.schema is None


# TEST6283: Test resolving a custom record media def carrying a schema from a
# registry-seeded media def
@pytest.mark.asyncio
async def test_6283_resolve_custom_with_schema():
    registry = await create_test_registry()
    schema = {
        "type": "object",
        "properties": {"name": {"type": "string"}},
    }
    registry.add_spec(StoredMediaDef(
        urn="media:enc=utf8;fmt=json;output-spec;record",
        media_type="application/json",
        title="Output Spec",
        profile_uri="https://example.com/schema/output",
        schema=schema,
    ))
    [resolved] = await resolve_media_urn("media:enc=utf8;fmt=json;output-spec;record", registry)
    assert resolved.media_urn == "media:enc=utf8;fmt=json;output-spec;record"
    assert resolved.media_type == "application/json"
    assert resolved.profile_uri == "https://example.com/schema/output"
    assert resolved.schema is not None
    assert resolved.schema["type"] == "object"


# TESTs 895-897 (deleted): asserted that a freshly-created
# `FabricRegistry.new_for_test()` was pre-populated with every
# concrete-file-format spec in the standard library. The unified
# registry deliberately starts empty in test mode — there is no
# bundled standard catalog — so these assertions belong in the
# publisher (capfab) regression suite, not the cap library. They
# were deleted from the Rust and Go mirrors for the same reason;
# this Python deletion brings the mirror back into parity.


# TEST12835: the one decision of whether a value breaks a media definition's
# validation. A rule applies to the values it is about and passes the rest:
# min and max to numbers, the length rules to strings and arrays, pattern and
# allowed values to strings. The first rule broken is named; a pattern that is
# no regular expression is a defect of the definition, not of the value.
def test_12835_a_value_is_held_to_the_rules_that_are_about_it():
    import pytest
    from capdag.media.spec import MediaValidation

    range_of = MediaValidation(min=1, max=365)
    assert range_of.violation(1) is None
    assert range_of.violation(365.0) is None
    assert range_of.violation(0) == "minimum value 1"
    assert range_of.violation(365.5) == "maximum value 365"
    assert range_of.violation(0.5) == "minimum value 1"
    assert range_of.violation(366) == "maximum value 365"
    # A bound is named as a number is written: a whole one without a point.
    assert MediaValidation(min=1.0).violation(0) == "minimum value 1"
    assert MediaValidation(max=0.5).violation(1) == "maximum value 0.5"
    # A range says nothing of what is not a number — a truth value included.
    assert range_of.violation("0") is None
    assert range_of.violation([0]) is None
    assert range_of.violation(None) is None
    assert range_of.violation(False) is None

    length = MediaValidation(min_length=2, max_length=3)
    assert length.violation("ab") is None
    assert length.violation("abc") is None
    assert length.violation("a") == "minimum length 2"
    assert length.violation("abcd") == "maximum length 3"
    # A string's length is its bytes.
    assert length.violation("éé") == "maximum length 3"
    # An array has a length too, and the rule says which it measured.
    assert length.violation(["a", "b"]) is None
    assert length.violation(["a"]) == "minimum array length 2"
    assert length.violation([1, 2, 3, 4]) == "maximum array length 3"
    # A number has none.
    assert length.violation(12345) is None

    pattern = MediaValidation(pattern="^[a-z]+$")
    assert pattern.violation("abc") is None
    assert pattern.violation("abc1") == "pattern '^[a-z]+$'"
    assert pattern.violation(1) is None, "a pattern is about strings"
    # A pattern is searched for, not anchored unless it says so.
    assert MediaValidation(pattern="b").violation("abc") is None
    with pytest.raises(ValueError, match=r"Invalid regex pattern '\('"):
        MediaValidation(pattern="(").violation("x")
    # The defect is the definition's only when the rule is applied.
    assert MediaValidation(pattern="(").violation(1) is None

    allowed = MediaValidation(allowed_values=["mean", "median"])
    assert allowed.violation("median") is None
    assert allowed.violation("mode") == 'allowed values: ["mean", "median"]'
    assert allowed.violation(3) is None, "allowed values are about strings"
    # A list that allows nothing is a rule that refuses every string.
    assert MediaValidation(allowed_values=[]).violation("mean") == "allowed values: []"

    # The first rule broken is the one named: the range before the length,
    # the length before the pattern, the pattern before the allowed values.
    every = MediaValidation(min_length=3, pattern="^x", allowed_values=["xyz"])
    assert every.violation("ab") == "minimum length 3"
    assert every.violation("abc") == "pattern '^x'"
    assert every.violation("xab") == 'allowed values: ["xyz"]'
    assert every.violation("xyz") is None
    # No rule, nothing broken.
    assert MediaValidation().violation("anything") is None


# TEST1970: a media def's `dims` survive from the registry body through StoredMediaDef to MediaDef and back, in order; a media def built from no dim carries no `dims` key; an entry with a key this capdag does not know is refused.
def test_1970_media_def_dims_survive_and_refuse_unknown_keys():
    import json

    from capdag.fabric.dim import DimRef

    body = (
        '{"urn":"media:document;ext=pdf","version":2,"media_type":"application/pdf",'
        '"title":"PDF Document","documentation":"Only about PDFs.",'
        '"dims":[{"dim":"file-type","value":"pdf"},{"dim":"medium","value":"document"}],'
        '"extensions":["pdf"]}'
    )
    stored = StoredMediaDef.from_dict(json.loads(body))
    expected = [DimRef("file-type", "pdf"), DimRef("medium", "document")]
    assert stored.dims == expected
    definition = MediaDef.from_dict(stored.to_dict())
    assert definition.dims == expected
    assert definition.to_stored().dims == expected
    encoded = definition.to_dict()
    assert encoded["dims"] == [
        {"dim": "file-type", "value": "pdf"},
        {"dim": "medium", "value": "document"},
    ]
    back = MediaDef.from_dict(json.loads(json.dumps(encoded)))
    assert back.dims == expected

    bare = MediaDef("media:void", "application/x-void", "Void")
    assert "dims" not in bare.to_dict()
    assert "dims" not in bare.to_stored().to_dict()

    extra = body.replace('"value":"pdf"}', '"value":"pdf","title":"PDF"}')
    with pytest.raises(ValueError, match="title"):
        StoredMediaDef.from_dict(json.loads(extra))


# TEST7242: A resolved media definition's kind predicates read the marker: !x and ?x are not x
def test_7242_media_def_kind_predicates_read_the_marker():
    def resolved(urn):
        return ResolvedMediaDef(media_urn=urn, media_type="application/octet-stream", extensions=[])

    predicates = {
        "image": ResolvedMediaDef.is_image,
        "audio": ResolvedMediaDef.is_audio,
        "video": ResolvedMediaDef.is_video,
        "numeric": ResolvedMediaDef.is_numeric,
        "bool": ResolvedMediaDef.is_bool,
        "record": ResolvedMediaDef.is_record,
        "list": ResolvedMediaDef.is_list,
    }
    for marker, predicate in predicates.items():
        assert predicate(resolved(f"media:{marker}")), f"media:{marker}"
        assert not predicate(resolved(f"media:!{marker}")), f"media:!{marker}"
        assert not predicate(resolved(f"media:?{marker}")), f"media:?{marker}"
