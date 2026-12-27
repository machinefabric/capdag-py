"""Formal cap definition

This module defines the structure for formal cap definitions including
the cap URN, arguments, outputs, and metadata.
"""

import json
from typing import TYPE_CHECKING, Dict, List, Optional, Any, Tuple
from dataclasses import dataclass, field
from capdag.urn.cap_urn import CapUrn

if TYPE_CHECKING:
    from capdag.fabric.dim import DimRef


@dataclass
class ArgSource:
    """Source specification for argument input

    Each variant represents a different way to provide the argument:
    - stdin: via standard input with a media URN
    - position: positional argument (0-based)
    - cli_flag: named CLI flag
    """

    def to_dict(self) -> Dict[str, Any]:
        """Convert to JSON-serializable dict"""
        raise NotImplementedError("Subclasses must implement to_dict")

    def get_type(self) -> str:
        """Get the source type name"""
        raise NotImplementedError("Subclasses must implement get_type")


class StdinSource(ArgSource):
    """Argument provided via stdin"""

    def __init__(self, stdin: str):
        self.stdin = stdin

    def to_dict(self) -> Dict[str, Any]:
        return {"stdin": self.stdin}

    def get_type(self) -> str:
        return "stdin"

    def stdin_media_urn(self) -> str:
        return self.stdin

    def __eq__(self, other):
        return isinstance(other, StdinSource) and self.stdin == other.stdin


class PositionSource(ArgSource):
    """Argument at a specific position"""

    def __init__(self, position: int):
        self.position = position

    def to_dict(self) -> Dict[str, Any]:
        return {"position": self.position}

    def get_type(self) -> str:
        return "position"

    def position_value(self) -> int:
        return self.position

    def __eq__(self, other):
        return isinstance(other, PositionSource) and self.position == other.position


class CliFlagSource(ArgSource):
    """Argument via CLI flag"""

    def __init__(self, cli_flag: str):
        self.cli_flag = cli_flag

    def to_dict(self) -> Dict[str, Any]:
        return {"cli_flag": self.cli_flag}

    def get_type(self) -> str:
        return "cli_flag"

    def flag_name(self) -> str:
        return self.cli_flag

    def __eq__(self, other):
        return isinstance(other, CliFlagSource) and self.cli_flag == other.cli_flag


def arg_source_from_dict(data: Dict[str, Any]) -> ArgSource:
    """Parse ArgSource from dict"""
    if "stdin" in data:
        return StdinSource(data["stdin"])
    elif "position" in data:
        return PositionSource(data["position"])
    elif "cli_flag" in data:
        return CliFlagSource(data["cli_flag"])
    else:
        raise ValueError(f"Unknown arg source format: {data}")


def _refuse_unknown_keys(data: Dict[str, Any], known: frozenset, what: str) -> None:
    unknown = sorted(key for key in data if key not in known)
    if unknown:
        raise ValueError(
            f"{what} carries field(s) this capdag does not know: {', '.join(unknown)} — "
            "the definition comes from a fabric newer than this capdag; the contract is "
            + ", ".join(sorted(known))
        )


def _require_name(data: Dict[str, Any], what: str) -> None:
    """A definition without its name is not a definition this capdag reads:
    the name is how a machine says which arg or output it means."""
    if not isinstance(data.get("name"), str):
        raise ValueError(f"{what} is missing field `name`")


@dataclass
class CapArg:
    """Cap argument definition"""

    media_urn: str
    # The label a machine selects this arg by. Required, and unique among the
    # cap's args (RULE17). A label only: the arg is identified by ``media_urn``.
    name: str
    required: bool
    sources: List[ArgSource]
    arg_description: Optional[str] = None
    default_value: Optional[Any] = None
    metadata: Optional[Dict[str, Any]] = None
    is_sequence: bool = False
    # Consumed WITHOUT a length promise: the cap processes items as they
    # arrive and may be wired live to an unbounded producer. Orthogonal to
    # ``is_sequence`` (cardinality), not part of the URN. Only the main input
    # may stream (RULE14).
    streaming: bool = False
    # The media type a value bound to this arg must conform to, when that is
    # not the arg's own URN: two args may then accept one type and stay two
    # args. An arg with a stdin source says what it accepts there, and
    # declares none (RULE18).
    accepts: Optional[str] = None

    @classmethod
    def with_full_definition(
        cls,
        media_urn: str,
        name: str,
        required: bool,
        sources: List[ArgSource],
        arg_description: Optional[str] = None,
        default_value: Optional[Any] = None,
        metadata: Optional[Any] = None,
        is_sequence: bool = False,
        streaming: bool = False,
    ) -> "CapArg":
        """Create a CapArg with all fields set"""
        return cls(
            media_urn=media_urn,
            name=name,
            required=required,
            sources=sources,
            arg_description=arg_description,
            default_value=default_value,
            metadata=metadata,
            is_sequence=is_sequence,
            streaming=streaming,
        )

    def get_media_urn(self) -> str:
        """Get the media URN"""
        return self.media_urn

    def get_name(self) -> str:
        """The label a machine selects this arg by."""
        return self.name

    def accepting(self, accepts: str) -> "CapArg":
        """This arg, declaring the type it accepts (see ``accepts``). The arg
        it is made from is not changed."""
        from dataclasses import replace

        return replace(self, accepts=accepts)

    def has_stdin_source(self) -> bool:
        """Whether this arg declares a stdin source: it is then the cap's
        main input (RULE3, RULE15)."""
        return any(isinstance(source, StdinSource) for source in self.sources)

    def accepted_urn(self) -> str:
        """The media URN a value bound to this arg must conform to: its
        stdin source's URN when it declares one (the main input), else what
        it says it accepts, else its own media URN. This is what matching
        reads. It is not what the stream is delivered under — that is
        ``stream_urn``, which for an arg with ``accepts`` is its own URN, so
        two args accepting one type stay distinct on the wire.
        """
        for source in self.sources:
            if isinstance(source, StdinSource):
                return source.stdin
        if self.accepts is not None:
            return self.accepts
        return self.media_urn

    def get_metadata(self) -> Optional[Any]:
        """Get the metadata"""
        return self.metadata

    def set_metadata(self, metadata: Any):
        """Set the metadata"""
        self.metadata = metadata

    def clear_metadata(self):
        """Clear the metadata"""
        self.metadata = None

    def stream_urn(self) -> str:
        """The media URN the runtime demuxes this arg's input stream by: its
        ``Stdin`` source URN if it declares one, otherwise its declared slot
        media URN. A cap need not declare any ``Stdin`` source at all — a
        producer-fed arg may be delivered by its declared URN — so this never
        assumes a stdin source exists.
        """
        for source in self.sources:
            if isinstance(source, StdinSource):
                return source.stdin
        return self.media_urn

    def is_main_input(self, in_spec: "MediaUrn") -> bool:
        """Whether this arg is the cap's MAIN input relative to ``in_spec``
        (the cap URN's ``in=`` value): it declares a ``Stdin`` source whose
        URN is ``in=``. The main input is always the value piped in on
        stdin (like a Unix command's stdin), so the main arg always declares
        a ``Stdin`` source carrying ``in=``. Its DECLARED slot URN may differ
        from that stdin URN (e.g. a ``file-path`` slot whose piped content is
        a ``pdf-stream``) — the stdin URN, not the slot URN, is ``in=``. The
        main input may ALSO be delivered by position/cli-flag, but stdin is
        the defining route. Compared by tagged-URN equivalence, never as
        strings.
        """
        from capdag.urn.media_urn import MediaUrn

        for source in self.sources:
            if not isinstance(source, StdinSource):
                continue
            try:
                stdin_urn = MediaUrn.from_string(source.stdin)
                if stdin_urn.is_equivalent(in_spec):
                    return True
            except Exception:
                continue
        return False

    def to_dict(self) -> Dict[str, Any]:
        """Convert to JSON-serializable dict"""
        result = {
            "media_urn": self.media_urn,
            "name": self.name,
        }
        if self.accepts is not None:
            result["accepts"] = self.accepts
        result["required"] = self.required
        result["sources"] = [s.to_dict() for s in self.sources]
        if self.arg_description is not None:
            result["arg_description"] = self.arg_description
        if self.default_value is not None:
            result["default_value"] = self.default_value
        if self.metadata is not None:
            result["metadata"] = self.metadata
        # Emitted even when False, as the reference does: the manifest is
        # compared across implementations and omitting it made Python's bytes
        # differ from Rust's for the identical cap.
        result["is_sequence"] = self.is_sequence
        result["streaming"] = self.streaming
        return result

    #: The definition's keys — what every capdag mirror's CapArg carries.
    KNOWN_KEYS = frozenset({
        "media_urn", "name", "accepts", "required", "sources", "arg_description",
        "default_value", "metadata", "is_sequence", "streaming",
    })

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CapArg":
        """Parse from dict. Unknown keys are REFUSED: a key this type does not
        know is a fabric NEWER than this capdag — a contract this build cannot
        honour. Dropping it would let a cartridge advertise a contract the
        fabric never made. (matches Rust ``deny_unknown_fields``)"""
        _refuse_unknown_keys(data, cls.KNOWN_KEYS, "cap argument")
        _require_name(data, "cap argument")
        return cls(
            media_urn=data["media_urn"],
            name=data["name"],
            required=data["required"],
            sources=[arg_source_from_dict(s) for s in data["sources"]],
            arg_description=data.get("arg_description"),
            default_value=data.get("default_value"),
            metadata=data.get("metadata"),
            is_sequence=data.get("is_sequence", False),
            streaming=data.get("streaming", False),
            accepts=data.get("accepts"),
        )


#: What an output carries when it carries the main input's type unchanged.
OUTPUT_CARRIES_INPUT = "input"


@dataclass
class CapOutput:
    """Output definition"""

    media_urn: str
    # The label a machine takes this output by. Required, and unique among
    # the cap's outputs (RULE19). A label only: the output is identified by
    # ``media_urn``.
    name: str
    output_description: str
    metadata: Optional[Dict[str, Any]] = None
    is_sequence: bool = False
    # MAY be emitted without a length promise (unbounded). A non-streaming
    # consumer downstream is fed the bounded whole after this cap ends; the
    # runtime refuses an unbounded emission from an output that did not
    # declare this.
    streaming: bool = False
    # The cap may end without producing this output. What needs it is then
    # skipped.
    optional: bool = False
    # What the output carries when that is not its own ``media_urn``:
    # ``OUTPUT_CARRIES_INPUT`` or None. Only an output other than the main
    # one, of a cap that takes an input, may declare it (RULE22).
    carries: Optional[str] = None

    @classmethod
    def with_full_definition(
        cls,
        media_urn: str,
        name: str,
        output_description: str,
        metadata: Optional[Any] = None,
        is_sequence: bool = False,
        streaming: bool = False,
    ) -> "CapOutput":
        """Create a CapOutput with all fields set"""
        return cls(
            media_urn=media_urn,
            name=name,
            output_description=output_description,
            metadata=metadata,
            is_sequence=is_sequence,
            streaming=streaming,
        )

    def get_media_urn(self) -> str:
        """Get the media URN"""
        return self.media_urn

    def get_name(self) -> str:
        """The label a machine selects this output by."""
        return self.name

    def as_optional(self, optional: bool) -> "CapOutput":
        """This output, declared optional or not. The output it is made from
        is not changed."""
        from dataclasses import replace

        return replace(self, optional=optional)

    def carrying_input(self) -> "CapOutput":
        """This output, declared to carry the main input's type unchanged."""
        from dataclasses import replace

        return replace(self, carries=OUTPUT_CARRIES_INPUT)

    def get_metadata(self) -> Optional[Any]:
        """Get the metadata"""
        return self.metadata

    def set_metadata(self, metadata: Any):
        """Set the metadata"""
        self.metadata = metadata

    def clear_metadata(self):
        """Clear the metadata"""
        self.metadata = None

    def to_dict(self) -> Dict[str, Any]:
        """Convert to JSON-serializable dict"""
        result = {
            "media_urn": self.media_urn,
            "name": self.name,
            "output_description": self.output_description,
            # Emitted even when False — see CapArg.to_dict.
            "optional": self.optional,
        }
        if self.carries is not None:
            result["carries"] = self.carries
        if self.metadata is not None:
            result["metadata"] = self.metadata
        result["is_sequence"] = self.is_sequence
        result["streaming"] = self.streaming
        return result

    #: The definition's keys — what every capdag mirror's CapOutput carries.
    KNOWN_KEYS = frozenset({
        "media_urn", "name", "output_description", "optional", "carries", "metadata",
        "is_sequence", "streaming",
    })

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "CapOutput":
        """Parse from dict, refusing unknown keys for the same reason as
        ``CapArg.from_dict``: an unknown key is a newer fabric."""
        _refuse_unknown_keys(data, cls.KNOWN_KEYS, "cap output")
        _require_name(data, "cap output")
        carries = data.get("carries")
        if carries is not None and carries != OUTPUT_CARRIES_INPUT:
            raise ValueError(
                f"cap output carries {carries!r}: an output carries its own type, or "
                f"{OUTPUT_CARRIES_INPUT!r}"
            )
        return cls(
            media_urn=data["media_urn"],
            name=data["name"],
            output_description=data["output_description"],
            metadata=data.get("metadata"),
            is_sequence=data.get("is_sequence", False),
            streaming=data.get("streaming", False),
            optional=bool(data.get("optional", False)),
            carries=carries,
        )


@dataclass
class RegisteredBy:
    """Registration attribution — who registered a capability and when"""
    username: str
    registered_at: str


_ALIAS_CHARACTERS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789._-")


def _is_lowercase_alias_name(name) -> bool:
    """RULE13's test of one alias as written: a non-empty string holding only
    ``a``-``z``, ``0``-``9``, ``.``, ``_`` and ``-``. An alias is a name, not a
    tagged URN, and is never lowered, so one with an upper-case letter fails."""
    return isinstance(name, str) and name != "" and all(c in _ALIAS_CHARACTERS for c in name)


class Cap:
    """Formal cap definition

    A cap definition includes:
    - URN with tags (including `op`, `in`, `out`)
    - Arguments, each named, with media URN references
    - Outputs, each named, one of them the main one (the cap URN's `out=`)
    - Optional metadata
    """

    def __init__(self, urn: CapUrn, title: str, aliases: List[str]):
        # A string is a sequence too: given as the aliases it would be taken
        # for a list of one-letter names here and written out as a string in
        # the manifest, where every other implementation writes a list.
        if not isinstance(aliases, list) or not all(isinstance(alias, str) for alias in aliases):
            raise TypeError(
                f"a cap's aliases are a list of names, not {aliases!r}"
            )
        self.urn = urn
        self.version: int = 0
        self.title = title
        # Globally-unique names selecting this cap in both CLIs (replaces the
        # former non-unique `command`). At least one; uniqueness enforced at publish.
        self.aliases: List[str] = aliases
        # Generic-input dispatch umbrella flag (never backed by a cartridge,
        # never a runnable graph edge). Absent in the wire form => False.
        self.is_abstract: bool = False
        self.cap_description: Optional[str] = None
        # Only what is specific to this cap: what the dims it was built from
        # mean is documented with each dim (see ``dims``).
        self.documentation: Optional[str] = None
        # The dims this cap was built from, and the value chosen from each,
        # in the order its source references them (``DimRef`` entries). Each
        # dim is published on its own (``FabricRegistry.get_dim``) with its
        # documentation and each value's; a reader shows that beside
        # ``documentation``. Empty when the cap was built from no dim.
        # Descriptive only: matching and dispatch never read it.
        self.dims: List["DimRef"] = []
        self.args: List[CapArg] = []
        # Every output the cap declares. Exactly one is the main one, whose
        # media URN is the cap URN's ``out=``; a cap whose ``out=`` is
        # ``media:void`` declares none (RULE21).
        self.outputs: List[CapOutput] = []
        self.metadata: Dict[str, str] = {}
        self._metadata_json: Optional[Any] = None
        self._registered_by: Optional["RegisteredBy"] = None
        self.supported_model_types: List[str] = []

    def takes_instruction(self) -> bool:
        """Whether the cap's main input is an instruction and not a text to work on
        (``metadata.main_input``, whose one value is ``instruction``): text
        generated from a prompt. The planner takes no such cap as a step by
        itself; a machine that names it runs it. A cap that says nothing works on
        what it is given."""
        return self.metadata.get("main_input") == "instruction"

    @classmethod
    def with_description(cls, urn: CapUrn, title: str, aliases: List[str], description: str) -> "Cap":
        """Create a Cap with a description"""
        cap = cls(urn, title, aliases)
        cap.cap_description = description
        return cap

    @classmethod
    def with_metadata(cls, urn: CapUrn, title: str, aliases: List[str], metadata: Dict[str, str]) -> "Cap":
        """Create a Cap with metadata"""
        cap = cls(urn, title, aliases)
        cap.metadata = metadata
        return cap

    @classmethod
    def with_args(
        cls, urn: CapUrn, title: str, aliases: List[str], args: List[CapArg]
    ) -> "Cap":
        """Create a Cap with arguments"""
        cap = cls(urn, title, aliases)
        cap.args = args
        return cap

    @classmethod
    def with_full_definition(
        cls,
        urn: CapUrn,
        title: str,
        cap_description: Optional[str],
        metadata: Dict[str, str],
        aliases: List[str],
        args: List[CapArg],
        outputs: Optional[List[CapOutput]] = None,
        metadata_json: Optional[Any] = None,
        documentation: Optional[str] = None,
    ) -> "Cap":
        """Create a Cap with all fields set"""
        cap = cls(urn, title, aliases)
        cap.cap_description = cap_description
        cap.documentation = documentation
        cap.metadata = metadata
        cap.args = args
        cap.outputs = list(outputs or [])
        cap._metadata_json = metadata_json
        return cap

    def urn_string(self) -> str:
        """Get the URN as a string"""
        return self.urn.to_string()

    def model_spec_arg(self) -> Optional[CapArg]:
        """The cap's model-spec argument: the one whose media URN conforms to
        ``MEDIA_MODEL_SPEC``, or ``None`` when the cap takes no model spec. A cap
        that declares two raises ``ValueError`` naming it."""
        from capdag.urn.media_urn import MEDIA_MODEL_SPEC, MediaUrn

        model_spec = MediaUrn.from_string(MEDIA_MODEL_SPEC)
        found: Optional[CapArg] = None
        for arg in self.args:
            if not MediaUrn.from_string(arg.media_urn).conforms_to(model_spec):
                continue
            if found is not None:
                raise ValueError(
                    f"cap '{self.urn}' declares two model-spec arguments, "
                    f"'{found.media_urn}' and '{arg.media_urn}'"
                )
            found = arg
        return found

    def default_model_spec(self) -> Optional[str]:
        """The model a run of this cap uses when none is named: its model-spec
        argument's ``default_value``, the value a run applies. ``None`` when the
        cap takes no model spec, or its model-spec argument declares no
        default."""
        arg = self.model_spec_arg()
        if arg is None or arg.default_value is None:
            return None
        if not isinstance(arg.default_value, str):
            raise ValueError(
                f"cap '{self.urn}' model-spec argument '{arg.media_urn}' declares a default that is not a string"
            )
        return arg.default_value

    def get_args(self) -> List[CapArg]:
        """Get all arguments"""
        return self.args

    def add_arg(self, arg: CapArg):
        """Add an argument"""
        self.args.append(arg)

    def get_outputs(self) -> List[CapOutput]:
        """Every output the cap declares."""
        return self.outputs

    def main_output(self) -> Optional[CapOutput]:
        """The main output: the one whose media URN is the cap URN's
        ``out=``, by tagged-URN equivalence. None for a cap whose ``out=`` is
        ``media:void``, which declares none (RULE21)."""
        return self.output_by_urn(self.urn.out_spec())

    def output_by_urn(self, media_urn: str) -> Optional[CapOutput]:
        """The output a media URN identifies, by tagged-URN equivalence."""
        from capdag.urn.media_urn import MediaUrn

        try:
            wanted = MediaUrn.from_string(media_urn)
        except Exception:
            return None
        for output in self.outputs:
            try:
                if MediaUrn.from_string(output.media_urn).is_equivalent(wanted):
                    return output
            except Exception:
                continue
        return None

    def output_named(self, name: str) -> Optional[CapOutput]:
        """The output a machine names (``name = node``)."""
        return next((output for output in self.outputs if output.name == name), None)

    def arg_named(self, name: str) -> Optional[CapArg]:
        """The argument a machine names (``name = source``)."""
        return next((arg for arg in self.args if arg.name == name), None)

    def set_outputs(self, outputs: List[CapOutput]):
        """Replace the outputs this cap declares."""
        self.outputs = list(outputs)

    def add_output(self, output: CapOutput):
        """Declare one more output."""
        self.outputs.append(output)

    def get_aliases(self) -> List[str]:
        """Get the cap's aliases (globally-unique selection names)."""
        return self.aliases

    def primary_alias(self) -> str:
        """The first alias, for single-name display. A cap always has one."""
        return self.aliases[0] if self.aliases else ""

    def has_alias(self, name: str) -> bool:
        """Whether name is one of this cap's aliases (exact match)."""
        return name in self.aliases

    def set_description(self, description: str):
        """Set the capability description"""
        self.cap_description = description

    def get_documentation(self) -> Optional[str]:
        """Get the documentation string"""
        return self.documentation

    def set_documentation(self, documentation: str) -> None:
        """Set the documentation string"""
        self.documentation = documentation

    def clear_documentation(self) -> None:
        """Clear the documentation string"""
        self.documentation = None

    def has_metadata(self, key: str) -> bool:
        """Check if metadata key exists"""
        return key in self.metadata

    def get_metadata(self, key: str) -> Optional[str]:
        """Get metadata value"""
        return self.metadata.get(key)

    def set_metadata(self, key: str, value: str):
        """Set metadata value"""
        self.metadata[key] = value

    def remove_metadata(self, key: str) -> Optional[str]:
        """Remove a metadata value. Returns the removed value or None."""
        return self.metadata.pop(key, None)

    def get_metadata_json(self) -> Optional[Any]:
        """Get the metadata JSON"""
        return self._metadata_json

    def set_metadata_json(self, metadata_json: Any):
        """Set the metadata JSON"""
        self._metadata_json = metadata_json

    def clear_metadata_json(self):
        """Clear the metadata JSON"""
        self._metadata_json = None

    def get_registered_by(self) -> Optional["RegisteredBy"]:
        """Get the registration attribution"""
        return self._registered_by

    def set_registered_by(self, registered_by: "RegisteredBy"):
        """Set the registration attribution"""
        self._registered_by = registered_by

    def clear_registered_by(self):
        """Clear the registration attribution"""
        self._registered_by = None

    def accepts_request(self, request_str: str) -> bool:
        """Whether this cap, as a candidate, can serve the request
        (``CapUrn.is_dispatchable``)."""
        request = CapUrn.from_string(request_str)
        return self.urn.is_dispatchable(request)

    def is_more_specific_than(self, other: "Cap", request: str) -> bool:
        """Check if this cap is more specific than another for a given request.
        Both caps must accept the request; then compares specificity.
        """
        if not self.accepts_request(request) or not other.accepts_request(request):
            return False
        return self.urn.is_more_specific_than(other.urn)

    def accepts_stdin(self) -> bool:
        """Check if this cap accepts stdin input"""
        return self.get_stdin_media_urn() is not None

    def get_stdin_media_urn(self) -> Optional[str]:
        """Get stdin media URN if any arg uses stdin source"""
        for arg in self.args:
            for source in arg.sources:
                if isinstance(source, StdinSource):
                    return source.stdin_media_urn()
        return None

    def main_input_arg(self) -> Optional["CapArg"]:
        """The cap's main input argument — the arg whose stdin source is
        equivalent to the URN's ``in=`` — or None for a void-input cap."""
        from capdag.urn.media_urn import MediaUrn

        try:
            in_spec = MediaUrn.from_string(self.urn.in_spec())
        except Exception:
            return None
        return next((arg for arg in self.args if arg.is_main_input(in_spec)), None)

    def streaming_shape(self) -> Tuple[bool, bool]:
        """Streaming contract of this cap's primary data path:
        ``(input_streams, output_streams)`` — whether the main input is
        consumed without a length promise and whether the output may be
        emitted without one. Orthogonal to ``sequence_shape``. The executor's
        hop rule reads it: a streaming producer into a non-streaming consumer
        is a chain boundary."""
        main_input = self.main_input_arg()
        input_streams = main_input.streaming if main_input is not None else False
        main_output = self.main_output()
        output_streams = main_output.streaming if main_output is not None else False
        return input_streams, output_streams

    def sequence_shape(self) -> Tuple[bool, bool]:
        """Cardinality shape of this cap's primary data path:
        ``(input_is_sequence, output_is_sequence)``.

        ``input_is_sequence`` is the ``is_sequence`` flag of the arg whose
        ``Stdin`` source matches the cap URN's ``in=`` spec. Argument
        declaration order has no semantics. ``output_is_sequence`` is the
        output's ``is_sequence`` flag.

        This is THE single definition of cap cardinality. Path search
        (``planner.live_cap_fab``), editor realization, and notation
        resolution (``machine.resolve``) all read it here so they can never
        diverge — the distinction that decides whether a ForEach is
        synthesized.
        """
        from capdag.urn.media_urn import MEDIA_VOID, MediaUrn

        in_spec = MediaUrn.from_string(self.urn.in_spec())
        void_media = MediaUrn.from_string(MEDIA_VOID)
        input_is_sequence = False
        if not in_spec.is_equivalent(void_media):
            main_input = next(
                (arg for arg in self.args if arg.is_main_input(in_spec)),
                None,
            )
            if main_input is None:
                raise ValueError(
                    "cap registry invariant: every non-void cap declares its main input"
                )
            input_is_sequence = main_input.is_sequence
        main_output = self.main_output()
        output_is_sequence = main_output.is_sequence if main_output is not None else False
        return input_is_sequence, output_is_sequence

    def needs_foreach(self, source_is_sequence: bool) -> bool:
        """Whether a data position of cardinality ``source_is_sequence`` feeding
        this cap's primary input requires a ForEach (per-item map) to be
        inserted before it.

        The one rule, shared by every planner/resolver path: a sequence
        feeding a scalar-input cap must be mapped. The media URN does not
        change — ForEach is a shape transition, not a type transition.
        """
        input_is_sequence, _output_is_sequence = self.sequence_shape()
        return source_is_sequence and not input_is_sequence

    def to_dict(self) -> Dict[str, Any]:
        """Convert to JSON-serializable dict"""
        result: Dict[str, Any] = {
            "urn": self.urn.to_string(),
            "title": self.title,
            "aliases": self.aliases,
        }

        if self.is_abstract:
            result["abstract"] = True

        if self.version != 0:
            result["version"] = self.version

        if self.cap_description is not None:
            result["cap_description"] = self.cap_description

        if self.documentation is not None:
            result["documentation"] = self.documentation

        # Emitted only when the cap was built from some dim; absent => none,
        # exactly as the registry publishes it.
        if self.dims:
            result["dims"] = [r.to_dict() for r in self.dims]

        if self.args:
            result["args"] = [arg.to_dict() for arg in self.args]

        if self.outputs:
            result["outputs"] = [output.to_dict() for output in self.outputs]

        if self.metadata:
            result["metadata"] = self.metadata

        if self._metadata_json is not None:
            result["metadata_json"] = self._metadata_json

        if self._registered_by is not None:
            result["registered_by"] = {
                "username": self._registered_by.username,
                "registered_at": self._registered_by.registered_at,
            }

        if self.supported_model_types:
            result["supported_model_types"] = self.supported_model_types

        return result

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Cap":
        """Parse from dict"""
        urn = CapUrn.from_string(data["urn"])
        aliases = data.get("aliases") or []
        if not aliases:
            raise ValueError(
                f"cap {urn.to_string()!r} must declare at least one alias "
                "(the 'aliases' field is required and non-empty)"
            )
        # RULE13: each alias is a name as written, never lowered.
        for alias in aliases:
            if not _is_lowercase_alias_name(alias):
                raise ValueError(
                    f"RULE13: Capability '{urn.to_string()}' has alias '{alias}', "
                    "which is not lowercase [a-z0-9._-]+"
                )
        cap = cls(urn, data["title"], aliases)
        cap.is_abstract = bool(data.get("abstract", False))

        if "cap_description" in data:
            cap.cap_description = data["cap_description"]

        if "documentation" in data:
            cap.documentation = data["documentation"]

        if "dims" in data:
            # Imported here: capdag.fabric's package imports the registry,
            # which imports this module.
            from capdag.fabric.dim import check_dim_refs, dim_refs_from_list

            cap.dims = dim_refs_from_list(data["dims"], f"cap '{urn.to_string()}'")
            # A dim is named at most once: a definition cannot have been built
            # with two values of one dim.
            try:
                check_dim_refs(cap.dims)
            except ValueError as e:
                raise ValueError(f"cap '{urn.to_string()}' dims: {e}") from e

        if "args" in data:
            cap.args = [CapArg.from_dict(a) for a in data["args"]]

        if data.get("outputs"):
            cap.outputs = [CapOutput.from_dict(o) for o in data["outputs"]]

        if "metadata" in data:
            cap.metadata = data["metadata"]

        if "metadata_json" in data:
            cap._metadata_json = data["metadata_json"]

        if "registered_by" in data:
            rb = data["registered_by"]
            cap._registered_by = RegisteredBy(
                username=rb["username"],
                registered_at=rb["registered_at"],
            )

        cap.version = int(data.get("version", 0))
        cap.supported_model_types = data.get("supported_model_types", [])

        return cap

    def __eq__(self, other):
        if not isinstance(other, Cap):
            return False
        return (
            self.urn == other.urn
            and self.title == other.title
            and sorted(self.aliases) == sorted(other.aliases)
            and self.is_abstract == other.is_abstract
        )
