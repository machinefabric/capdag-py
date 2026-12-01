"""JSON Schema validation for capability arguments and outputs

Provides validation of JSON data against JSON Schema Draft-07.
Schemas are embedded in cap definitions or resolved from registry.
"""

import json
from typing import Dict, Any, Optional

from jsonschema import Draft7Validator


class SchemaValidationError(Exception):
    """Schema validation error"""
    pass


class SchemaCompilationError(SchemaValidationError):
    """Schema compilation failed"""
    def __init__(self, msg: str):
        super().__init__(f"Schema compilation failed: {msg}")


class ArgumentValidationError(SchemaValidationError):
    """Argument validation failed"""
    def __init__(self, argument: str, details: str):
        super().__init__(f"Validation failed for argument '{argument}': {details}")
        self.argument = argument
        self.details = details


class OutputValidationError(SchemaValidationError):
    """Output validation failed"""
    def __init__(self, details: str):
        super().__init__(f"Validation failed for output: {details}")
        self.details = details


class MediaUrnNotResolvedError(SchemaValidationError):
    """Media URN could not be resolved"""
    def __init__(self, media_urn: str, error: str):
        super().__init__(f"Media URN '{media_urn}' could not be resolved: {error}")
        self.media_urn = media_urn
        self.error = error


def schema_violations(schema: Any, value: Any) -> list:
    """Compile an inline JSON Schema and hold a value to it, returning what
    it breaks, described (empty when it breaks nothing). This is the one
    reading of a media definition's schema: what an argument value and an
    output are held to at run time, and what a constant written in a machine
    is held to when the machine is resolved."""
    try:
        Draft7Validator.check_schema(schema)
        validator = Draft7Validator(schema)
    except Exception as error:
        return [f"Failed to compile schema: {error}"]
    violations = []
    for error in validator.iter_errors(value):
        where = "/".join(str(part) for part in error.absolute_path) or "(root)"
        violations.append(f"{where}: {error.message}")
    return violations


class SchemaValidator:
    """Schema validator with caching for performance"""

    def __init__(self):
        self.schema_cache: Dict[str, Any] = {}

    def _schema_refusal(self, value: Any, schema: Dict[str, Any]) -> Optional[str]:
        """Why ``schema`` refuses ``value``, one line for each of its errors:
        None when it takes it."""
        schema_key = json.dumps(schema, sort_keys=True)

        if schema_key not in self.schema_cache:
            try:
                Draft7Validator.check_schema(schema)
                self.schema_cache[schema_key] = Draft7Validator(schema)
            except Exception as e:
                raise SchemaCompilationError(str(e))

        errors = list(self.schema_cache[schema_key].iter_errors(value))
        if not errors:
            return None
        return "\n".join(f"  - {e.message}" for e in errors)

    async def _shape_refusals(self, media_urn: str, value: Any, registry) -> Optional[str]:
        """Why no definition ``media_urn`` resolves to takes ``value``, each
        refusal naming its definition: None when one takes it."""
        from capdag.media.spec import MediaDefError, resolve_media_urn

        try:
            definitions = await resolve_media_urn(media_urn, registry)
        except MediaDefError as e:
            raise MediaUrnNotResolvedError(media_urn, str(e)) from e
        refusals = []
        for definition in definitions:
            if definition.schema is None:
                return None
            details = self._schema_refusal(value, definition.schema)
            if details is None:
                return None
            refusals.append(f"media def '{definition.media_urn}':\n{details}")
        return "\n".join(refusals)

    async def validate_argument(self, arg_def, value: Any, registry) -> None:
        """Validate a single argument against the schemas its media URN
        resolves to: the definition of each shape of its base. The value
        passes when one of them takes it; a definition declaring no schema
        takes every value.

        The cap's referenced media URNs land in the registry as part of the
        atomic cap fetch, so a resolution failure here is a real problem:
        it is raised (``MediaUrnNotResolvedError``), never skipped.
        """
        details = await self._shape_refusals(arg_def.media_urn, value, registry)
        if details is not None:
            raise ArgumentValidationError(arg_def.media_urn, details)

    async def validate_output(self, output_def, value: Any, registry) -> None:
        """Validate output against the schemas its media URN resolves to, as
        an argument is validated."""
        details = await self._shape_refusals(output_def.media_urn, value, registry)
        if details is not None:
            raise OutputValidationError(details)

    async def validate_arguments(self, cap, arguments: list, registry) -> None:
        """Validate all positional arguments for a capability against the
        schemas resolved through the unified ``FabricRegistry``."""
        from capdag.cap.definition import PositionSource

        args = cap.get_args()

        # Get positional args sorted by position
        positional_args = []
        for arg in args:
            for source in arg.sources:
                if isinstance(source, PositionSource):
                    positional_args.append((arg, source.position))
                    break

        positional_args.sort(key=lambda x: x[1])

        for arg_def, position in positional_args:
            if position < len(arguments):
                await self.validate_argument(arg_def, arguments[position], registry)
