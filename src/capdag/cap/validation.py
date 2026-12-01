"""Cap validation infrastructure

This module provides input/output validation for caps using schemas.
It validates arguments and outputs against their declared media URNs and schemas.
"""

import json
from typing import List, Optional, Any
from dataclasses import dataclass


class ValidationError(Exception):
    """Base validation error"""
    pass


class MissingRequiredArgumentError(ValidationError):
    """Required argument missing"""
    def __init__(self, cap_urn: str, argument_name: str):
        super().__init__(f"Cap '{cap_urn}' requires argument '{argument_name}' but it was not provided")
        self.cap_urn = cap_urn
        self.argument_name = argument_name


class MediaDefRefusal:
    """Why one media definition refuses a value: the definition, and the
    schema errors (:class:`MediaDefSchemaRefusal`) or the validation rule
    (:class:`MediaDefRuleRefusal`) the value broke."""

    media_urn: str


@dataclass(frozen=True)
class MediaDefSchemaRefusal(MediaDefRefusal):
    """The value does not match the definition's JSON schema (its own, or
    its profile's)."""

    media_urn: str
    schema_errors: List[str]

    def __str__(self) -> str:
        return f"media def '{self.media_urn}' schema: {', '.join(self.schema_errors)}"


@dataclass(frozen=True)
class MediaDefRuleRefusal(MediaDefRefusal):
    """The value breaks one of the definition's validation rules."""

    media_urn: str
    validation_rule: str

    def __str__(self) -> str:
        return f"media def '{self.media_urn}' rule '{self.validation_rule}'"


def _join_refusals(refusals: List[MediaDefRefusal]) -> str:
    return "; ".join(str(refusal) for refusal in refusals)


def _value_text(value: Any) -> str:
    """A value as the reference writes it in a message: its JSON."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class InvalidArgumentTypeError(ValidationError):
    """The value given an argument is no value of its type: no definition of
    a shape of the argument's media URN takes it. ``refusals`` holds each
    definition's refusal, one for every shape."""

    def __init__(
        self,
        cap_urn: str,
        argument_name: str,
        expected_media_def: str,
        actual_value: Any,
        refusals: List[MediaDefRefusal],
    ):
        super().__init__(
            f"Cap '{cap_urn}' argument '{argument_name}' expects media '{expected_media_def}', "
            f"and the value {_value_text(actual_value)} is a value of none of its definitions: "
            f"{_join_refusals(refusals)}"
        )
        self.cap_urn = cap_urn
        self.argument_name = argument_name
        self.expected_media_def = expected_media_def
        self.actual_value = actual_value
        self.refusals = list(refusals)


class InvalidOutputTypeError(ValidationError):
    """The cap's output is no value of its type: no definition of a shape of
    the output's media URN takes it. ``refusals`` holds each definition's
    refusal, one for every shape."""

    def __init__(
        self,
        cap_urn: str,
        expected_media_def: str,
        actual_value: Any,
        refusals: List[MediaDefRefusal],
    ):
        super().__init__(
            f"Cap '{cap_urn}' output expects media '{expected_media_def}', and the value "
            f"{_value_text(actual_value)} is a value of none of its definitions: "
            f"{_join_refusals(refusals)}"
        )
        self.cap_urn = cap_urn
        self.expected_media_def = expected_media_def
        self.actual_value = actual_value
        self.refusals = list(refusals)


class InvalidMediaDefError(ValidationError):
    """A media URN the cap names could not be resolved to its definitions."""

    def __init__(self, cap_urn: str, field_name: str, error: str):
        super().__init__(f"Cap '{cap_urn}' has invalid media_def for '{field_name}': {error}")
        self.cap_urn = cap_urn
        self.field_name = field_name
        self.error = error


class UnresolvableMediaUrnError(ValidationError):
    """A media URN the cap names has a shape the registry holds no
    definition of (XV3): ``shape`` is that shape of the URN's base."""

    def __init__(self, cap_urn: str, media_urn: str, shape: str, location: str):
        super().__init__(
            f"Cap '{cap_urn}' references unresolvable media URN '{media_urn}' in {location}: "
            f"no definition is its shape '{shape}'"
        )
        self.cap_urn = cap_urn
        self.media_urn = media_urn
        self.shape = shape
        self.location = location


class MediaUrnUnavailableError(ValidationError):
    """A media URN the cap names is in the registry and its definition could
    not be had from it (XV3): its fetch was refused or got no answer."""

    def __init__(self, cap_urn: str, media_urn: str, location: str, error: str):
        super().__init__(
            f"Cap '{cap_urn}' references media URN '{media_urn}' in {location}, whose "
            f"definition could not be had from the registry: {error}"
        )
        self.cap_urn = cap_urn
        self.media_urn = media_urn
        self.location = location
        self.error = error


class TooManyArgumentsError(ValidationError):
    """Too many arguments"""
    def __init__(self, cap_urn: str, max_expected: int, actual_count: int):
        super().__init__(f"Cap '{cap_urn}' expects at most {max_expected} arguments but received {actual_count}")
        self.cap_urn = cap_urn
        self.max_expected = max_expected
        self.actual_count = actual_count


class InvalidCapSchemaError(ValidationError):
    """Invalid cap schema"""
    def __init__(self, cap_urn: str, issue: str):
        super().__init__(f"Cap '{cap_urn}' has invalid schema: {issue}")
        self.cap_urn = cap_urn
        self.issue = issue


# Reserved CLI flags that cannot be used
RESERVED_CLI_FLAGS = ["manifest", "--help", "--version", "-v", "-h"]


def is_valid_definition_name(name: str) -> bool:
    """Whether ``name`` can name an argument or an output (RULE17, RULE19):
    the lexical form of a notation alias, and none of the words notation
    reads as constants."""
    if name in ("", "true", "false", "null"):
        return False
    first, rest = name[0], name[1:]
    letters = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
    if first not in letters and first != "_":
        return False
    return all(c in letters or c in "0123456789_-" for c in rest)


def validate_cap_definition(cap) -> None:
    """Hold a whole definition to the definition rules (RULE1-RULE22): its
    arguments, then its outputs. A definition is held to them wherever it
    crosses from one program to another."""
    validate_cap_args(cap)
    validate_cap_outputs(cap)


def validate_cap_outputs(cap) -> None:
    """Enforce the rules on a cap's outputs.

    - RULE19: Output names: required, well-formed, unique
    - RULE20: No duplicate output media_urns
    - RULE21: Exactly one main output, matching out= (none when out= is media:void)
    - RULE22: What an output carries
    """
    from capdag.urn.media_urn import MediaUrn, MEDIA_VOID

    cap_urn = cap.urn_string()

    def refuse(issue: str) -> InvalidCapSchemaError:
        return InvalidCapSchemaError(cap_urn, issue)

    void_media = MediaUrn.from_string(MEDIA_VOID)
    try:
        out_media = MediaUrn.from_string(cap.urn.out_spec())
    except Exception as e:
        raise refuse(f"RULE21: Failed to parse out= spec: {e}")
    try:
        in_media = MediaUrn.from_string(cap.urn.in_spec())
    except Exception as e:
        raise refuse(f"RULE22: Failed to parse in= spec: {e}")
    out_is_void = out_media.is_equivalent(void_media)
    in_is_void = in_media.is_equivalent(void_media)
    outputs = cap.get_outputs()

    # RULE19: names
    named: List[Any] = []
    for output in outputs:
        if not output.name:
            raise refuse(f"RULE19: Output '{output.media_urn}' has no name")
        if not is_valid_definition_name(output.name):
            raise refuse(f"RULE19: Output name '{output.name}' is not a valid name")
        for seen in named:
            if seen.name == output.name:
                raise refuse(
                    f"RULE19: Outputs '{seen.media_urn}' and '{output.media_urn}' "
                    f"share the name '{output.name}'"
                )
        named.append(output)

    # RULE20: identities, compared as media URNs (tag order is not identity)
    identities = []
    for output in outputs:
        try:
            output_urn = MediaUrn.from_string(output.media_urn)
        except Exception as e:
            raise refuse(f"RULE20: Output media_urn '{output.media_urn}' is not a media URN: {e}")
        if any(seen.is_equivalent(output_urn) for seen in identities):
            raise refuse(f"RULE20: Duplicate output media_urn '{output.media_urn}'")
        identities.append(output_urn)

    # RULE21: the main output
    if out_is_void:
        if outputs:
            raise refuse(f"RULE21: out= is 'media:void' but {len(outputs)} output(s) are declared")
        return
    main = [index for index, identity in enumerate(identities) if identity.is_equivalent(out_media)]
    if len(main) != 1:
        raise refuse(
            f"RULE21: out= is '{cap.urn.out_spec()}' but {len(main)} outputs are "
            "equivalent to it; exactly one must be"
        )

    # RULE22: what an output carries
    for index, output in enumerate(outputs):
        if output.carries is None:
            continue
        if index == main[0]:
            raise refuse(f"RULE22: The main output '{output.media_urn}' declares carries")
        if in_is_void:
            raise refuse(
                f"RULE22: Output '{output.media_urn}' carries the input but the cap takes none"
            )


def validate_cap_args(cap) -> None:
    """Enforce structural rules on a cap's argument definitions.

    Every rule is raised under the number the reference raises it under
    (capdag docs/10-validation-rules.md): a number names one rule.

    - RULE1: No duplicate media_urns
    - RULE2: sources must not be empty
    - RULE3: At most one arg declares a stdin source
    - RULE4: No arg may specify same source type more than once
    - RULE5: No two args may have same position
    - RULE6: Positions must be sequential (0-based, no gaps)
    - RULE7: No arg may have both position and cli_flag
    - RULE9: No two args may have same cli_flag
    - RULE10: Reserved cli_flags cannot be used
    - RULE14: Only the main input argument may declare streaming=true
    - RULE15: The main input matches in= (void input declares no stdin; any
      other declares one, equivalent to in=)
    - RULE17: Argument names: required, well-formed, unique
    - RULE18: ``accepts`` only without a stdin source
    """
    from capdag.cap.definition import PositionSource, CliFlagSource, StdinSource

    cap_urn = cap.urn_string()
    args = cap.get_args()

    # RULE1: No duplicate media_urns
    media_urns = set()
    for arg in args:
        if arg.media_urn in media_urns:
            raise InvalidCapSchemaError(cap_urn, f"RULE1: Duplicate media_urn '{arg.media_urn}'")
        media_urns.add(arg.media_urn)

    # RULE2: sources must not be empty
    for arg in args:
        if not arg.sources:
            raise InvalidCapSchemaError(cap_urn, f"RULE2: Argument '{arg.media_urn}' has empty sources")

    # Collect data for cross-arg validation
    stdin_urns = []
    positions = []
    cli_flags = []

    for arg in args:
        source_types = set()
        has_position = False
        has_cli_flag = False

        for source in arg.sources:
            source_type = type(source).__name__

            # RULE4: No arg may specify same source type more than once
            if source_type in source_types:
                raise InvalidCapSchemaError(
                    cap_urn,
                    f"RULE4: Argument '{arg.media_urn}' has duplicate source type '{source_type}'"
                )
            source_types.add(source_type)

            if isinstance(source, StdinSource):
                stdin_urns.append(source.stdin)
            elif isinstance(source, PositionSource):
                has_position = True
                positions.append((source.position, arg.media_urn))
            elif isinstance(source, CliFlagSource):
                has_cli_flag = True
                cli_flags.append((source.cli_flag, arg.media_urn))

                # RULE10: Reserved cli_flags
                if source.cli_flag in RESERVED_CLI_FLAGS:
                    raise InvalidCapSchemaError(
                        cap_urn,
                        f"RULE10: Argument '{arg.media_urn}' uses reserved cli_flag '{source.cli_flag}'"
                    )

        # RULE7: No arg may have both position and cli_flag
        if has_position and has_cli_flag:
            raise InvalidCapSchemaError(
                cap_urn,
                f"RULE7: Argument '{arg.media_urn}' has both position and cli_flag sources"
            )

    # RULE3: At most one arg declares a stdin source. ``stdin`` is a command
    # line's one piped input, and the arg that declares it is the main input.
    stdin_args = [arg.media_urn for arg in args if arg.has_stdin_source()]
    if len(stdin_args) > 1:
        raise InvalidCapSchemaError(
            cap_urn,
            f"RULE3: Arguments '{stdin_args[0]}' and '{stdin_args[1]}' both declare a stdin "
            "source; a cap has one main input"
        )

    # RULE17: names
    named: List[Any] = []
    for arg in args:
        if not arg.name:
            raise InvalidCapSchemaError(cap_urn, f"RULE17: Argument '{arg.media_urn}' has no name")
        if not is_valid_definition_name(arg.name):
            raise InvalidCapSchemaError(
                cap_urn, f"RULE17: Argument name '{arg.name}' is not a valid name"
            )
        for seen in named:
            if seen.name == arg.name:
                raise InvalidCapSchemaError(
                    cap_urn,
                    f"RULE17: Arguments '{seen.media_urn}' and '{arg.media_urn}' share the "
                    f"name '{arg.name}'"
                )
        named.append(arg)

    # RULE18: an arg says what it accepts in one place.
    for arg in args:
        if arg.accepts is not None and arg.has_stdin_source():
            raise InvalidCapSchemaError(
                cap_urn,
                f"RULE18: Argument '{arg.media_urn}' declares both a stdin source and accepts"
            )

    # RULE15: The main input matches in=. If in= is media:void, no arg may
    # have a stdin source (the cap takes no data-flow input). Otherwise
    # exactly one does (RULE3 caps it at one), and its URN is in=.
    from capdag.urn.media_urn import MediaUrn, MEDIA_VOID
    try:
        in_media = MediaUrn.from_string(cap.urn.in_spec())
    except Exception as e:
        raise InvalidCapSchemaError(cap_urn, f"RULE15: Failed to parse in= spec: {e}")
    void_media = MediaUrn.from_string(MEDIA_VOID)
    is_void_input = in_media.is_equivalent(void_media)
    if is_void_input and len(stdin_urns) > 0:
        raise InvalidCapSchemaError(
            cap_urn,
            f"RULE15: in= is 'media:void' but {len(stdin_urns)} arg(s) declare a stdin source"
        )
    if not is_void_input:
        # The stdin arg IS the main input, so its URN is ``in=`` — compared
        # as tagged URNs, never as strings.
        def is_in(stdin: str) -> bool:
            try:
                return MediaUrn.from_string(stdin).is_equivalent(in_media)
            except Exception:
                return False

        if not any(is_in(stdin) for stdin in stdin_urns):
            raise InvalidCapSchemaError(
                cap_urn,
                f"RULE15: in= is '{cap.urn.in_spec()}' but no arg declares a stdin source "
                "equivalent to it"
            )

    # RULE14: Only the main input may stream. ``streaming: true`` declares
    # that an argument is consumed without a length promise — a feed. Side
    # arguments (options, model specs, prompts alongside the main input) are
    # values the runtime demuxes whole; a feed there has no meaning and would
    # let an unbounded stream reach a collector that must refuse it (L16).
    for arg in cap.args:
        if arg.streaming and not arg.is_main_input(in_media):
            raise InvalidCapSchemaError(
                cap_urn,
                f"RULE14: Argument '{arg.media_urn}' declares streaming=true but is not"
                f" the main input (no stdin source equivalent to in='{cap.urn.in_spec()}')"
                " — only the main input may be consumed without a length promise"
            )

    # RULE5: No two args may have same position
    position_set = set()
    for position, media_urn in positions:
        if position in position_set:
            raise InvalidCapSchemaError(
                cap_urn,
                f"RULE5: Duplicate position {position} in argument '{media_urn}'"
            )
        position_set.add(position)

    # RULE6: Positions must be sequential (0-based, no gaps)
    if positions:
        sorted_positions = sorted(positions, key=lambda x: x[0])
        for i, (position, _) in enumerate(sorted_positions):
            if position != i:
                raise InvalidCapSchemaError(
                    cap_urn,
                    f"RULE6: Position gap - expected {i} but found {position}"
                )

    # RULE9: No two args may have same cli_flag
    flag_set = set()
    for flag, media_urn in cli_flags:
        if flag in flag_set:
            raise InvalidCapSchemaError(
                cap_urn,
                f"RULE9: Duplicate cli_flag '{flag}' in argument '{media_urn}'"
            )
        flag_set.add(flag)


class InputValidator:
    """Holds the values given a cap's arguments to their types, with the
    profile schemas of ``schema_registry`` and the media definitions of
    ``fabric_registry``."""

    def __init__(self, schema_registry, fabric_registry):
        self.schema_registry = schema_registry
        self.fabric_registry = fabric_registry

    async def validate_positional_arguments(self, cap, arguments: List[Any]) -> None:
        """Hold positional arguments to the cap's positional argument
        definitions: no more values than positions, every required argument
        given, and each value given a value of its argument's type."""
        from capdag.cap.definition import PositionSource

        cap_urn = cap.urn_string()
        positional_args = [
            (arg, source.position)
            for arg in cap.get_args()
            for source in arg.sources
            if isinstance(source, PositionSource)
        ]
        positional_args.sort(key=lambda x: x[1])

        if len(arguments) > len(positional_args):
            raise TooManyArgumentsError(cap_urn, len(positional_args), len(arguments))

        for index, (arg_def, _) in enumerate(positional_args):
            if index >= len(arguments):
                if arg_def.required:
                    raise MissingRequiredArgumentError(cap_urn, arg_def.media_urn)
                continue
            value = arguments[index]
            if value is None and arg_def.required:
                raise MissingRequiredArgumentError(cap_urn, arg_def.media_urn)
            await self._validate_single_argument(cap, arg_def, value)

    async def _validate_single_argument(self, cap, arg_def, value: Any) -> None:
        """Hold ``value`` to the argument's media URN: the URN resolves to the
        definition of each shape of its base, and the value is the
        argument's when some one of them takes it (:func:`_definition_refusal`).
        A value none takes is refused once, with each definition's refusal."""
        from capdag.media.spec import MediaDefError, resolve_media_urn

        cap_urn = cap.urn_string()
        try:
            definitions = await resolve_media_urn(arg_def.media_urn, self.fabric_registry)
        except MediaDefError as e:
            raise InvalidMediaDefError(cap_urn, arg_def.media_urn, str(e)) from e
        refusals = _refusals_of_every_definition(self.schema_registry, cap_urn, definitions, value)
        if refusals is not None:
            raise InvalidArgumentTypeError(
                cap_urn, arg_def.media_urn, arg_def.media_urn, value, refusals
            )


class OutputValidator:
    """Holds a cap's output to its type, with the profile schemas of
    ``schema_registry`` and the media definitions of ``fabric_registry``."""

    def __init__(self, schema_registry, fabric_registry):
        self.schema_registry = schema_registry
        self.fabric_registry = fabric_registry

    async def validate_output(self, cap, output: Any) -> None:
        """Hold ``output`` to the cap's main output's media URN, as an
        argument's value is held to its URN: it is the output's when the
        definition of some shape of the URN's base takes it."""
        from capdag.media.spec import MediaDefError, resolve_media_urn

        cap_urn = cap.urn_string()
        output_def = cap.main_output()
        if output_def is None:
            raise InvalidCapSchemaError(cap_urn, "No output definition specified")
        try:
            definitions = await resolve_media_urn(output_def.media_urn, self.fabric_registry)
        except MediaDefError as e:
            raise InvalidMediaDefError(cap_urn, "output", str(e)) from e
        refusals = _refusals_of_every_definition(self.schema_registry, cap_urn, definitions, output)
        if refusals is not None:
            raise InvalidOutputTypeError(cap_urn, output_def.media_urn, output, refusals)


def _refusals_of_every_definition(
    schema_registry, cap_urn: str, definitions, value: Any
) -> Optional[List[MediaDefRefusal]]:
    """Each definition's refusal of ``value``, when every one of
    ``definitions`` refuses it; None when one takes it. Every definition is
    judged, so a definition whose rules are malformed is the cap's error
    (``InvalidCapSchemaError``, naming it) whichever definition takes the
    value."""
    refusals = [
        _definition_refusal(schema_registry, cap_urn, definition, value)
        for definition in definitions
    ]
    if any(refusal is None for refusal in refusals):
        return None
    return refusals


def _definition_refusal(
    schema_registry, cap_urn: str, definition, value: Any
) -> Optional[MediaDefRefusal]:
    """Why ``definition`` refuses ``value``: None when it takes it. The value
    is held to the definition's JSON schema (its own, or else its
    profile's), then to its validation rules; a definition with neither
    takes every value."""
    from capdag.cap.schema_validation import schema_violations

    if definition.schema is not None:
        schema_errors = schema_violations(definition.schema, value) or None
    elif definition.profile_uri is not None:
        schema_errors = schema_registry.validate(definition.profile_uri, value)
    else:
        schema_errors = None
    if schema_errors is not None:
        return MediaDefSchemaRefusal(definition.media_urn, schema_errors)
    if definition.validation is None:
        return None
    # The decision is the media definition's (``MediaValidation.violation``).
    try:
        rule = definition.validation.violation(value)
    except ValueError as issue:
        raise InvalidCapSchemaError(
            cap_urn, f"{issue} in media def '{definition.media_urn}'"
        ) from issue
    if rule is None:
        return None
    return MediaDefRuleRefusal(definition.media_urn, rule)


class CapValidator:
    """Holds a cap definition to what its arguments and outputs can be."""

    @staticmethod
    async def validate_cap(cap, registry) -> None:
        """Validate a cap definition itself: no required argument with a
        default, positions and CLI flags each used once, and every
        argument's media URN and its main output's resolving through the
        registry."""
        from capdag.cap.definition import CliFlagSource, PositionSource
        from capdag.media.spec import MediaDefError, resolve_media_urn

        cap_urn = cap.urn_string()
        args = cap.get_args()

        for arg in args:
            if arg.required and arg.default_value is not None:
                raise InvalidCapSchemaError(
                    cap_urn, f"Required argument '{arg.media_urn}' cannot have a default value"
                )

        positions = set()
        for arg in args:
            for source in arg.sources:
                if isinstance(source, PositionSource):
                    if source.position in positions:
                        raise InvalidCapSchemaError(
                            cap_urn,
                            f"Duplicate argument position {source.position} for argument "
                            f"'{arg.media_urn}'",
                        )
                    positions.add(source.position)

        cli_flags = set()
        for arg in args:
            for source in arg.sources:
                if isinstance(source, CliFlagSource) and source.cli_flag:
                    if source.cli_flag in cli_flags:
                        raise InvalidCapSchemaError(
                            cap_urn,
                            f"Duplicate CLI flag '{source.cli_flag}' for argument '{arg.media_urn}'",
                        )
                    cli_flags.add(source.cli_flag)

        for arg in args:
            try:
                await resolve_media_urn(arg.media_urn, registry)
            except MediaDefError as e:
                raise InvalidMediaDefError(cap_urn, arg.media_urn, str(e)) from e

        output = cap.main_output()
        if output is not None:
            try:
                await resolve_media_urn(output.media_urn, registry)
            except MediaDefError as e:
                raise InvalidMediaDefError(cap_urn, "output", str(e)) from e


async def validate_media_urn_references(cap, registry) -> None:
    """XV3: every media URN a cap names resolves: its ``in`` and ``out``
    tags, every argument's media URN and the URN it accepts, and every
    output's media URN. A URN resolves to the definition of each shape of its
    base (:func:`capdag.media.spec.resolve_media_urn`); one with a shape the
    registry holds no definition of is ``UnresolvableMediaUrnError``, naming
    the shape.

    The definitions come from the registry's in-memory and disk cache, or are
    fetched from the registry (blocked by its offline flag if set)."""
    from capdag.media.spec import (
        MediaDefError,
        MediaDefUnavailable,
        UnresolvableMediaUrn,
        resolve_media_urn,
    )

    cap_urn = cap.urn_string()
    urns_to_check = []
    in_spec = cap.urn.in_spec()
    if in_spec != "*":
        urns_to_check.append(("in tag", in_spec))
    out_spec = cap.urn.out_spec()
    if out_spec != "*":
        urns_to_check.append(("out tag", out_spec))
    for arg in cap.get_args():
        urns_to_check.append((f"argument '{arg.name}'", arg.media_urn))
        if arg.accepted_urn() != arg.media_urn:
            urns_to_check.append((f"what argument '{arg.name}' accepts", arg.accepted_urn()))
    for output in cap.get_outputs():
        urns_to_check.append((f"output '{output.name}'", output.media_urn))

    # Each media URN resolves to the definition of each shape of its base.
    for location, media_urn in urns_to_check:
        try:
            await resolve_media_urn(media_urn, registry)
        except UnresolvableMediaUrn as e:
            raise UnresolvableMediaUrnError(cap_urn, media_urn, e.shape, location) from e
        except MediaDefUnavailable as e:
            raise MediaUrnUnavailableError(cap_urn, media_urn, location, str(e.error)) from e
        except MediaDefError as e:
            raise InvalidMediaDefError(cap_urn, location, str(e)) from e
