"""Tests for schema_validation - mirroring capdag Rust tests

Tests use // TEST###: comments matching the Rust implementation for cross-tracking.
"""

import pytest
import tempfile
from pathlib import Path
from capdag import Cap, CapArg, CapOutput, CapUrn
from capdag.cap.definition import PositionSource
from capdag.media.spec import MediaDef
from capdag.cap.schema_validation import (
    SchemaValidator,
    ArgumentValidationError,
    OutputValidationError,
    SchemaCompilationError,
)
from capdag.media.registry import FabricRegistry
from capdag.urn.media_urn import MEDIA_STRING


@pytest.fixture
def registry():
    """A clean, in-memory FabricRegistry for tests to seed via ``add_spec``."""
    cache_dir = Path(tempfile.mkdtemp(prefix="capdag-fabric-"))
    return FabricRegistry.new_for_test(cache_dir)


# TEST163: Test argument schema validation succeeds with valid JSON matching schema
@pytest.mark.asyncio
async def test_163_argument_schema_validation_success(registry):
    validator = SchemaValidator()

    schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "age": {"type": "integer", "minimum": 0}
        },
        "required": ["name"]
    }

    # Create cap with media_defs containing the schema
    registry.add_spec(MediaDef(
        urn="media:user-data",
        media_type="application/json",
        title="User Data",
        profile_uri="https://example.com/schema/user-data",
        schema=schema,
    ).to_stored())

    arg = CapArg("media:user-data", "arg1", True, [PositionSource(0)])

    valid_value = {"name": "John", "age": 30}
    # Should succeed without raising
    await validator.validate_argument(arg, valid_value, registry)


# TEST164: Test argument schema validation fails with JSON missing required fields
@pytest.mark.asyncio
async def test_164_argument_schema_validation_failure(registry):
    validator = SchemaValidator()

    schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string"}
        },
        "required": ["name"]
    }

    # Create cap with media_defs containing the schema
    registry.add_spec(MediaDef(
        urn="media:user-data",
        media_type="application/json",
        title="User Data",
        profile_uri="https://example.com/schema/user-data",
        schema=schema,
    ).to_stored())

    arg = CapArg("media:user-data", "arg1", True, [PositionSource(0)])

    invalid_value = {"age": 30}  # Missing required "name"

    with pytest.raises(ArgumentValidationError) as exc_info:
        await validator.validate_argument(arg, invalid_value, registry)

    assert "name" in exc_info.value.details.lower() or "required" in exc_info.value.details.lower()


# TEST165: Test output schema validation succeeds with valid JSON matching schema
@pytest.mark.asyncio
async def test_165_output_schema_validation_success(registry):
    validator = SchemaValidator()

    schema = {
        "type": "object",
        "properties": {
            "result": {"type": "string"},
            "timestamp": {"type": "string", "format": "date-time"}
        },
        "required": ["result"]
    }

    # Create cap with media_defs containing the schema
    registry.add_spec(MediaDef(
        urn="media:query-result",
        media_type="application/json",
        title="Query Result",
        profile_uri="https://example.com/schema/query-result",
        schema=schema,
    ).to_stored())

    output = CapOutput("media:query-result", "output", "Query result")

    valid_value = {"result": "success", "timestamp": "2023-01-01T00:00:00Z"}
    # Should succeed without raising
    await validator.validate_output(output, valid_value, registry)


# TEST166: Test validation skipped when resolved media def has no schema
@pytest.mark.asyncio
async def test_166_skip_validation_without_schema(registry):
    """A spec resolves but has no schema → validate_argument is a no-op.

    Mirrors the Rust ``test166_skip_validation_without_schema``: a media
    spec without a ``schema`` field is a successful resolution and
    yields no validation, distinct from the unresolvable case.
    """
    validator = SchemaValidator()

    # Seed a spec for MEDIA_STRING with NO schema. Resolve succeeds,
    # validate_argument has nothing to validate against, returns cleanly.
    registry.add_spec(MediaDef(
        urn=MEDIA_STRING,
        media_type="text/plain",
        title="String",
        profile_uri="https://capdag.com/schema/string",
    ).to_stored())

    arg = CapArg(MEDIA_STRING, "arg1", True, [PositionSource(0)])

    # Should succeed — spec has no schema, so validation is a no-op.
    await validator.validate_argument(arg, "any string value", registry)


# TEST167: Test validation fails hard when media URN cannot be resolved from any source
@pytest.mark.asyncio
async def test_167_unresolvable_media_urn_fails_hard(registry):
    """An unresolvable media URN is a real problem — fail hard.

    Caps' referenced media URNs land in the registry as part of the
    atomic cap fetch, so a missing spec at validation time is an
    invariant violation. Surfacing the failure is the only honest
    behaviour.
    """
    validator = SchemaValidator()

    arg = CapArg(
        "media:completely-unknown-urn-that-does-not-exist", "arg1",
        True,
        [PositionSource(0)],
    )

    with pytest.raises(Exception):
        await validator.validate_argument(arg, "test", registry)


# Additional comprehensive schema validation tests


# TEST6344: Schema validation with nested object schemas
@pytest.mark.asyncio
async def test_6344_nested_object_schema_validation(registry):
    validator = SchemaValidator()

    schema = {
        "type": "object",
        "properties": {
            "user": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "email": {"type": "string", "format": "email"}
                },
                "required": ["name", "email"]
            },
            "timestamp": {"type": "integer"}
        },
        "required": ["user"]
    }

    registry.add_spec(MediaDef(
        urn="media:user-event",
        media_type="application/json",
        title="User Event",
        schema=schema,
    ).to_stored())

    arg = CapArg("media:user-event", "arg1", True, [PositionSource(0)])

    # Valid nested object
    valid_value = {
        "user": {
            "name": "Alice",
            "email": "alice@example.com"
        },
        "timestamp": 1234567890
    }
    await validator.validate_argument(arg, valid_value, registry)

    # Invalid nested object (missing email)
    invalid_value = {
        "user": {
            "name": "Alice"
        },
        "timestamp": 1234567890
    }

    with pytest.raises(ArgumentValidationError):
        await validator.validate_argument(arg, invalid_value, registry)


# TEST6348: Schema validation with array schemas including minItems and item constraints
@pytest.mark.asyncio
async def test_6348_array_schema_validation(registry):
    validator = SchemaValidator()

    schema = {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "id": {"type": "integer"},
                "name": {"type": "string"}
            },
            "required": ["id"]
        },
        "minItems": 1
    }

    registry.add_spec(MediaDef(
        urn="media:item-list",
        media_type="application/json",
        title="Item List",
        schema=schema,
    ).to_stored())

    arg = CapArg("media:item-list", "arg1", True, [PositionSource(0)])

    # Valid array
    valid_value = [
        {"id": 1, "name": "Item 1"},
        {"id": 2, "name": "Item 2"}
    ]
    await validator.validate_argument(arg, valid_value, registry)

    # Invalid array (empty - violates minItems)
    with pytest.raises(ArgumentValidationError):
        await validator.validate_argument(arg, [], registry)

    # Invalid array (item missing required id)
    with pytest.raises(ArgumentValidationError):
        await validator.validate_argument(arg, [{"name": "Item 1"}], registry)


# TEST6352: Schema validation with type constraints (integer, number, boolean)
@pytest.mark.asyncio
async def test_6352_type_constraint_validation(registry):
    validator = SchemaValidator()

    schema = {
        "type": "object",
        "properties": {
            "count": {"type": "integer"},
            "price": {"type": "number"},
            "active": {"type": "boolean"}
        },
        "required": ["count"]
    }

    registry.add_spec(MediaDef(
        urn="media:product",
        media_type="application/json",
        title="Product",
        schema=schema,
    ).to_stored())

    arg = CapArg("media:product", "arg1", True, [PositionSource(0)])

    # Valid types
    valid_value = {"count": 5, "price": 9.99, "active": True}
    await validator.validate_argument(arg, valid_value, registry)

    # Invalid type (count is string instead of integer)
    invalid_value = {"count": "five"}
    with pytest.raises(ArgumentValidationError):
        await validator.validate_argument(arg, invalid_value, registry)


# TEST6356: Schema validation with multiple arguments validates each independently
@pytest.mark.asyncio
async def test_6356_validate_multiple_arguments(registry):
    validator = SchemaValidator()

    schema1 = {
        "type": "string",
        "minLength": 1
    }

    schema2 = {
        "type": "integer",
        "minimum": 0,
        "maximum": 100
    }

    registry.add_spec(MediaDef(
        urn="media:name",
        media_type="text/plain",
        title="Name",
        schema=schema1,
    ).to_stored())
    registry.add_spec(MediaDef(
        urn="media:score",
        media_type="application/json",
        title="Score",
        schema=schema2,
    ).to_stored())

    # Build a cap carrying the two positional arguments. The
    # validator drives off cap.get_args() and the registry — there
    # is no separate "arg list" parameter to validate against.
    arg1 = CapArg("media:name", "arg1", True, [PositionSource(0)])
    arg2 = CapArg("media:score", "arg2", True, [PositionSource(1)])
    cap = Cap.with_args(
        CapUrn.from_string('cap:in="media:void";multi-arg-test;out="media:void"'),
        "Multi-arg test",
        ["test"],
        [arg1, arg2],
    )

    # Valid arguments
    await validator.validate_arguments(cap, ["John", 85], registry)

    # Invalid first argument (empty string fails minLength=1).
    with pytest.raises(ArgumentValidationError):
        await validator.validate_arguments(cap, ["", 85], registry)

    # Invalid second argument (150 exceeds maximum=100).
    with pytest.raises(ArgumentValidationError):
        await validator.validate_arguments(cap, ["John", 150], registry)


# TEST6360: Output validation surfaces schema violation details
@pytest.mark.asyncio
async def test_6360_output_validation_with_details(registry):
    validator = SchemaValidator()

    schema = {
        "type": "object",
        "properties": {
            "status": {"type": "string", "enum": ["success", "failure"]},
            "data": {"type": "object"}
        },
        "required": ["status"]
    }

    registry.add_spec(MediaDef(
        urn="media:response",
        media_type="application/json",
        title="Response",
        schema=schema,
    ).to_stored())

    output = CapOutput("media:response", "output", "Response")

    # Invalid output (wrong enum value)
    invalid_value = {"status": "pending"}

    with pytest.raises(OutputValidationError) as exc_info:
        await validator.validate_output(output, invalid_value, registry)

    # Error should contain validation details
    assert exc_info.value.details


# TEST6314: Complex nested schema validation
@pytest.mark.asyncio
async def test_6314_complex_nested_schema_validation(registry):
    validator = SchemaValidator()

    schema = {
        "type": "object",
        "properties": {
            "user": {
                "type": "object",
                "properties": {
                    "profile": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "settings": {
                                "type": "object",
                                "properties": {
                                    "theme": {"type": "string"},
                                    "notifications": {"type": "boolean"}
                                }
                            }
                        },
                        "required": ["name"]
                    },
                    "permissions": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["read", "write", "admin"]}
                    }
                },
                "required": ["profile", "permissions"]
            }
        },
        "required": ["user"]
    }

    registry.add_spec(MediaDef(
        urn="media:user-data;enc=utf8;record",
        media_type="application/json",
        title="User Data",
        schema=schema,
    ).to_stored())

    arg = CapArg("media:user-data;enc=utf8;record", "arg1", True, [PositionSource(0)])

    valid = {
        "user": {
            "profile": {"name": "John Doe", "settings": {"theme": "dark", "notifications": True}},
            "permissions": ["read", "write"]
        }
    }
    await validator.validate_argument(arg, valid, registry)

    # Invalid: permission outside the enum.
    invalid = {
        "user": {
            "profile": {"name": "John Doe"},
            "permissions": ["read", "invalid_permission"]
        }
    }
    with pytest.raises(ArgumentValidationError):
        await validator.validate_argument(arg, invalid, registry)


# TEST6317: Media urn resolution with registry
@pytest.mark.asyncio
async def test_6317_media_urn_resolution_with_registry():
    from capdag.media.spec import resolve_media_urn

    registry = FabricRegistry.new_for_test(Path(tempfile.mkdtemp(prefix="capdag-fabric-")))
    for urn, mt in [
        ("media:enc=utf8", "text/plain"),
        ("media:integer;numeric", "text/plain"),
        ("media:enc=utf8;fmt=json;record", "application/json"),
    ]:
        registry.add_spec(MediaDef(
            urn=urn,
            media_type=mt,
            title=urn,
        ).to_stored())

    [resolved] = await resolve_media_urn("media:enc=utf8", registry)
    assert resolved.media_type == "text/plain"
    [json_resolved] = await resolve_media_urn("media:enc=utf8;fmt=json;record", registry)
    assert json_resolved.media_type == "application/json"


# TEST8491: schema validation runs on the jsonschema the package declares: the
# validator is jsonschema's own, never a stand-in for a missing install, and
# the package's dependencies pin jsonschema to one exact release.
def test_8491_jsonschema_is_a_declared_dependency():
    import re
    import tomllib

    import jsonschema

    from capdag.cap import schema_validation

    assert schema_validation.Draft7Validator is jsonschema.Draft7Validator
    assert not hasattr(schema_validation, "JSONSCHEMA_AVAILABLE")
    assert schema_validation.schema_violations({"type": "integer"}, "seven"), "a real schema refuses"

    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    dependencies = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["dependencies"]
    declared = [d for d in dependencies if re.match(r"jsonschema\b", d)]
    assert len(declared) == 1 and re.fullmatch(r"jsonschema==\d+\.\d+\.\d+", declared[0]), declared
