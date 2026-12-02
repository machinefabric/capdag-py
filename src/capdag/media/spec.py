"""MediaDef parsing and media URN resolution

This module provides:
- Media URN resolution (e.g., `media:string` → resolved media def)
- MediaDef parsing (canonical form: `text/plain; profile=https://...`)
- MediaDef for defining specs in cap definitions
- MediaValidation for validation rules inherent to media types

## Media URN Format
Media URNs are tagged URNs with "media" prefix, e.g., `media:string`
Built-in primitives are available without explicit declaration.

## MediaDef Format
Canonical form: `<media-type>; profile=<url>`
Example: `text/plain; profile=https://capdag.com/schema/str`
"""

import json
import re
from typing import TYPE_CHECKING, List, Optional, Any, Dict

from capdag.urn.media_urn import MediaUrn

if TYPE_CHECKING:
    from capdag.fabric.dim import DimRef


# =============================================================================
# PROFILE URLS (canonical /schema/ path)
# =============================================================================

# Base URL for capdag schemas
SCHEMA_BASE = "https://capdag.com/schema"


def get_profile_url(profile_name: str) -> str:
    """Get a profile URL for the given profile name

    Example:
        url = get_profile_url("str")  # Returns "https://capdag.com/schema/str"
    """
    return f"{SCHEMA_BASE}/{profile_name}"


# Profile URL for string type
PROFILE_STR = "https://capdag.com/schema/str"
# Profile URL for integer type
PROFILE_INT = "https://capdag.com/schema/int"
# Profile URL for number type
PROFILE_NUM = "https://capdag.com/schema/num"
# Profile URL for boolean type
PROFILE_BOOL = "https://capdag.com/schema/bool"
# Profile URL for JSON object type
PROFILE_OBJ = "https://capdag.com/schema/obj"
# Profile URL for string array type
PROFILE_STR_ARRAY = "https://capdag.com/schema/str-array"
# Profile URL for integer array type
PROFILE_INT_ARRAY = "https://capdag.com/schema/int-array"
# Profile URL for number array type
PROFILE_NUM_ARRAY = "https://capdag.com/schema/num-array"
# Profile URL for boolean array type
PROFILE_BOOL_ARRAY = "https://capdag.com/schema/bool-array"
# Profile URL for object array type
PROFILE_OBJ_ARRAY = "https://capdag.com/schema/obj-array"
# Profile URL for void (no input)
PROFILE_VOID = "https://capdag.com/schema/void"

# =============================================================================
# SEMANTIC CONTENT TYPE PROFILE URLS
# =============================================================================

# Profile URL for image data (png, jpg, gif, etc.)
PROFILE_IMAGE = "https://capdag.com/schema/image"
# Profile URL for audio data (wav, mp3, flac, etc.)
PROFILE_AUDIO = "https://capdag.com/schema/audio"
# Profile URL for video data (mp4, webm, mov, etc.)
PROFILE_VIDEO = "https://capdag.com/schema/video"
# Profile URL for generic text
PROFILE_TEXT = "https://capdag.com/schema/text"

# =============================================================================
# DOCUMENT TYPE PROFILE URLS (PRIMARY naming)
# =============================================================================

# Profile URL for PDF documents
PROFILE_PDF = "https://capdag.com/schema/pdf"
# Profile URL for EPUB documents
PROFILE_EPUB = "https://capdag.com/schema/epub"

# =============================================================================
# TEXT FORMAT TYPE PROFILE URLS (PRIMARY naming)
# =============================================================================

# Profile URL for Markdown text
PROFILE_MD = "https://capdag.com/schema/md"
# Profile URL for plain text
PROFILE_TXT = "https://capdag.com/schema/txt"
# Profile URL for reStructuredText
PROFILE_RST = "https://capdag.com/schema/rst"
# Profile URL for log files
PROFILE_LOG = "https://capdag.com/schema/log"
# Profile URL for HTML documents
PROFILE_HTML = "https://capdag.com/schema/html"
# Profile URL for XML documents
PROFILE_XML = "https://capdag.com/schema/xml"
# Profile URL for JSON data
PROFILE_JSON = "https://capdag.com/schema/json"
# Profile URL for YAML data
PROFILE_YAML = "https://capdag.com/schema/yaml"

# =============================================================================
# CAPDAG OUTPUT PROFILE URLS
# =============================================================================

# Profile URL for model download output
PROFILE_CAPDAG_DOWNLOAD_OUTPUT = "https://capdag.com/schema/download-output"
# Profile URL for model load output
PROFILE_CAPDAG_LOAD_OUTPUT = "https://capdag.com/schema/load-output"
# Profile URL for model unload output
PROFILE_CAPDAG_UNLOAD_OUTPUT = "https://capdag.com/schema/unload-output"
# Profile URL for model list output
PROFILE_CAPDAG_LIST_OUTPUT = "https://capdag.com/schema/model-list"
# Profile URL for model status output
PROFILE_CAPDAG_STATUS_OUTPUT = "https://capdag.com/schema/status-output"
# Profile URL for model contents output
PROFILE_CAPDAG_CONTENTS_OUTPUT = "https://capdag.com/schema/contents-output"
# Profile URL for embeddings generate output
PROFILE_CAPDAG_GENERATE_OUTPUT = "https://capdag.com/schema/embeddings"
# Profile URL for questions array
PROFILE_CAPDAG_QUESTIONS_ARRAY = "https://capdag.com/schema/questions-array"


# =============================================================================
# MEDIA VALIDATION (for media definitions)
# =============================================================================


def _number_text(value) -> str:
    """A bound as a rule names it: a whole number without a decimal point,
    any other in plain decimal digits."""
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    from decimal import Decimal

    text = format(Decimal(repr(float(value))), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


class ByteSignature:
    """Bytes a file holds at ``offset`` and, with a ``stride``, again at every
    ``offset + k·stride`` (the MPEG transport stream's sync byte at every
    188-byte packet: ``hex="47"``, ``offset=0``, ``stride=188``)."""

    def __init__(self, hex: str, offset: int, stride: Optional[int] = None):
        #: The bytes, written as lower-case hexadecimal digits, two per byte.
        self.hex = hex
        #: Where the first of them stands.
        self.offset = offset
        #: How far apart they repeat; None, they stand once, at ``offset``.
        self.stride = stride

    def signature_bytes(self) -> bytes:
        """The signature's bytes. Raises ``ValueError`` naming the field and
        what is wrong when ``hex`` is no bytes (an even number of lower-case
        hexadecimal digits, at least two), ``offset`` is no whole number from 0
        or ``stride`` is no positive whole number: a defect in the media
        definition."""
        if not isinstance(self.hex, str) or not re.fullmatch(r"(?:[0-9a-f]{2})+", self.hex):
            raise ValueError(f"signature.hex '{self.hex}' is no bytes: an even number of hex digits, lower case")
        if isinstance(self.offset, bool) or not isinstance(self.offset, int) or self.offset < 0:
            raise ValueError(f"signature.offset '{self.offset}' is no offset: a whole number, 0 or more")
        if self.stride is not None and (isinstance(self.stride, bool) or not isinstance(self.stride, int) or self.stride < 1):
            raise ValueError(f"signature.stride '{self.stride}' is no stride: a positive whole number")
        return bytes.fromhex(self.hex)

    def held_by(self, content: bytes) -> bool:
        """Whether ``content``, the bytes read of a file, holds the signature:
        its bytes at ``offset`` and, with a stride, at every
        ``offset + k·stride`` whose whole signature ``content`` holds. Bytes
        shorter than ``offset`` and the signature do not hold it."""
        data = self.signature_bytes()
        if len(content) < self.offset + len(data):
            return False
        if self.stride is None:
            return content[self.offset:self.offset + len(data)] == data
        start = self.offset
        while start + len(data) <= len(content):
            if content[start:start + len(data)] != data:
                return False
            start += self.stride
        return True

    def describe(self) -> str:
        """How the rule is named where a value breaks it."""
        if self.stride is None:
            return f"signature '{self.hex}' at {self.offset}"
        return f"signature '{self.hex}' at {self.offset} every {self.stride}"

    def to_dict(self) -> Dict:
        result: Dict[str, Any] = {"hex": self.hex, "offset": self.offset}
        if self.stride is not None:
            result["stride"] = self.stride
        return result

    @classmethod
    def from_dict(cls, data: Dict) -> "ByteSignature":
        """Parse from dict; a key a signature does not have, and a missing
        ``hex`` or ``offset``, is a ValueError naming it. A ``stride`` of None
        is no stride."""
        unknown = sorted(set(data) - {"hex", "offset", "stride"})
        if unknown:
            raise ValueError(f"a signature has no field '{unknown[0]}'")
        for required in ("hex", "offset"):
            if required not in data:
                raise ValueError(f"missing field `{required}`")
        return cls(hex=data["hex"], offset=data["offset"], stride=data.get("stride"))

    def __eq__(self, other) -> bool:
        return (
            isinstance(other, ByteSignature)
            and self.hex == other.hex
            and self.offset == other.offset
            and self.stride == other.stride
        )


class MediaValidation:
    """Validation rules for media types

    These rules are inherent to the semantic media type and are defined
    in the media def, not on individual arguments or outputs.
    """

    def __init__(
        self,
        min: Optional[float] = None,
        max: Optional[float] = None,
        min_length: Optional[int] = None,
        max_length: Optional[int] = None,
        pattern: Optional[str] = None,
        allowed_values: Optional[List[str]] = None,
        signature: Optional[ByteSignature] = None,
    ):
        self.min = min
        self.max = max
        self.min_length = min_length
        self.max_length = max_length
        self.pattern = pattern
        self.allowed_values = allowed_values
        #: Bytes a file of the type holds at a fixed place, judged on a file's
        #: raw bytes whatever their encoding.
        self.signature = signature

    def violation(self, value: Any) -> Optional[str]:
        """The first of these rules ``value`` breaks, described, or None when
        it breaks none. Raises ``ValueError`` when a rule itself cannot be
        applied (a pattern that is not a regular expression): a defect in the
        media definition, not in the value.

        A rule applies to the values it is about and passes the rest: ``min``
        and ``max`` to numbers, the length rules to strings and arrays,
        ``pattern`` and ``allowed_values`` to strings. A ``signature`` holds a
        string by its UTF-8 bytes, and no other value bears one. This is the
        one
        decision of whether a value satisfies a media definition's validation
        — what an argument value is held to at run time and what a constant
        written in a machine is held to when the machine is resolved.
        """
        is_number = isinstance(value, (int, float)) and not isinstance(value, bool)
        if is_number:
            if self.min is not None and value < self.min:
                return f"minimum value {_number_text(self.min)}"
            if self.max is not None and value > self.max:
                return f"maximum value {_number_text(self.max)}"
        # Length, for strings and arrays. A string's length is its bytes, as
        # every implementation measures it.
        length = None
        kind = ""
        if isinstance(value, str):
            length = len(value.encode("utf-8"))
        elif isinstance(value, (list, tuple)):
            length, kind = len(value), "array "
        if length is not None:
            if self.min_length is not None and length < self.min_length:
                return f"minimum {kind}length {self.min_length}"
            if self.max_length is not None and length > self.max_length:
                return f"maximum {kind}length {self.max_length}"
        if self.pattern is not None and isinstance(value, str):
            try:
                compiled = re.compile(self.pattern)
            except re.error as error:
                raise ValueError(f"Invalid regex pattern '{self.pattern}': {error}") from error
            if compiled.search(value) is None:
                return f"pattern '{self.pattern}'"
        if self.allowed_values is not None and isinstance(value, str):
            if value not in self.allowed_values:
                quoted = ", ".join(json.dumps(each, ensure_ascii=False) for each in self.allowed_values)
                return f"allowed values: [{quoted}]"
        if self.signature is not None:
            held = isinstance(value, str) and self.signature.held_by(value.encode("utf-8"))
            if not held:
                return self.signature.describe()
        return None

    def is_empty(self) -> bool:
        """Check if all validation fields are empty/None"""
        return (
            self.min is None
            and self.max is None
            and self.min_length is None
            and self.max_length is None
            and self.pattern is None
            and self.allowed_values is None
            and self.signature is None
        )

    @staticmethod
    def numeric_range(min: Optional[float], max: Optional[float]) -> "MediaValidation":
        """Create validation with min/max numeric constraints"""
        return MediaValidation(min=min, max=max)

    @staticmethod
    def string_length(
        min_length: Optional[int], max_length: Optional[int]
    ) -> "MediaValidation":
        """Create validation with string length constraints"""
        return MediaValidation(min_length=min_length, max_length=max_length)

    @staticmethod
    def with_pattern(pattern: str) -> "MediaValidation":
        """Create validation with pattern"""
        return MediaValidation(pattern=pattern)

    @staticmethod
    def with_allowed_values(values: List[str]) -> "MediaValidation":
        """Create validation with allowed values"""
        return MediaValidation(allowed_values=values)

    def to_dict(self) -> Dict:
        """Convert to dict for JSON serialization"""
        result = {}
        if self.min is not None:
            result["min"] = self.min
        if self.max is not None:
            result["max"] = self.max
        if self.min_length is not None:
            result["min_length"] = self.min_length
        if self.max_length is not None:
            result["max_length"] = self.max_length
        if self.pattern is not None:
            result["pattern"] = self.pattern
        if self.allowed_values is not None:
            result["allowed_values"] = self.allowed_values
        if self.signature is not None:
            result["signature"] = self.signature.to_dict()
        return result

    @classmethod
    def from_dict(cls, data: Dict) -> "MediaValidation":
        """Parse from dict"""
        return cls(
            min=data.get("min"),
            max=data.get("max"),
            min_length=data.get("min_length"),
            max_length=data.get("max_length"),
            pattern=data.get("pattern"),
            allowed_values=data.get("allowed_values"),
            signature=ByteSignature.from_dict(data["signature"]) if data.get("signature") is not None else None,
        )

    def __eq__(self, other) -> bool:
        if not isinstance(other, MediaValidation):
            return False
        return (
            self.min == other.min
            and self.max == other.max
            and self.min_length == other.min_length
            and self.max_length == other.max_length
            and self.pattern == other.pattern
            and self.allowed_values == other.allowed_values
            and self.signature == other.signature
        )


# =============================================================================
# MEDIA DEFINITION DEFINITION (for cap definitions)
# =============================================================================


class MediaDef:
    """Media definition - can be string (compact) or object (rich)

    Used in the `media_defs` map of a cap definition.

    Media definition for inline media_defs in cap definitions.

    This is the same structure as media def JSON files in the registry.
    Each media def has a unique URN that identifies it.
    """

    def __init__(
        self,
        urn: str,
        media_type: str,
        title: str,
        profile_uri: Optional[str] = None,
        schema: Optional[Any] = None,
        description: Optional[str] = None,
        documentation: Optional[str] = None,
        validation: Optional[MediaValidation] = None,
        metadata: Optional[Any] = None,
        extensions: Optional[List[str]] = None,
        dims: Optional[List["DimRef"]] = None,
    ):
        """Create a new media definition

        Args:
            urn: The media URN identifier (e.g., "media:binary;document;ext=pdf")
            media_type: The MIME media type (e.g., "application/json", "text/plain")
            title: Human-readable title for the media type (required)
            profile_uri: Optional profile URI for schema reference
            schema: Optional local JSON Schema for validation
            description: Optional short plain-text description of the media type
            documentation: Optional long-form markdown documentation. Rendered in
                media info panels, the cap navigator, capdag-dot-com, and anywhere
                else a rich-text explanation of the media def is useful. Only
                what is specific to this media def: what the dims it was built
                from mean is documented with each dim (see ``dims``).
            validation: Optional validation rules for this media type
            metadata: Optional metadata (arbitrary key-value pairs for display/categorization)
            extensions: File extensions for storing this media type (e.g., ["pdf"], ["jpg", "jpeg"])
            dims: The dims this media def was built from, and the value chosen
                from each (``DimRef`` entries), in the order its source
                references them. Each dim is published on its own
                (``FabricRegistry.get_dim``); a reader shows its documentation
                beside ``documentation``. Empty when built from no dim.
        """
        self.urn = urn
        self.media_type = media_type
        self.title = title
        self.profile_uri = profile_uri
        self.schema = schema
        self.description = description
        self.documentation = documentation
        self.validation = validation
        self.metadata = metadata
        self.extensions = extensions or []
        self.dims: List["DimRef"] = list(dims or [])

    def to_stored(self) -> "StoredMediaDef":
        """Convert this MediaDef into a StoredMediaDef for registry seeding."""
        from capdag.media.registry import StoredMediaDef

        return StoredMediaDef(
            urn=self.urn,
            media_type=self.media_type,
            title=self.title,
            profile_uri=self.profile_uri,
            schema=self.schema,
            description=self.description,
            documentation=self.documentation,
            validation=self.validation,
            metadata=self.metadata,
            extensions=self.extensions,
            dims=list(self.dims),
        )

    def get_documentation(self) -> Optional[str]:
        """Get the long-form markdown documentation, if any."""
        return self.documentation

    def set_documentation(self, documentation: str) -> None:
        """Set the long-form markdown documentation."""
        self.documentation = documentation

    def clear_documentation(self) -> None:
        """Clear the long-form markdown documentation."""
        self.documentation = None

    def to_dict(self) -> Dict:
        """Convert to dict for JSON serialization"""
        result = {
            "urn": self.urn,
            "media_type": self.media_type,
            "title": self.title,
        }
        if self.profile_uri is not None:
            result["profile_uri"] = self.profile_uri
        if self.schema is not None:
            result["schema"] = self.schema
        if self.description is not None:
            result["description"] = self.description
        if self.documentation is not None:
            result["documentation"] = self.documentation
        if self.dims:
            result["dims"] = [r.to_dict() for r in self.dims]
        if self.validation is not None:
            result["validation"] = self.validation.to_dict()
        if self.metadata is not None:
            result["metadata"] = self.metadata
        if self.extensions:
            result["extensions"] = self.extensions
        return result

    @classmethod
    def from_dict(cls, data: Dict) -> "MediaDef":
        """Parse from dict"""
        from capdag.fabric.dim import dim_refs_from_list

        validation = None
        if "validation" in data:
            validation = MediaValidation.from_dict(data["validation"])

        return cls(
            dims=dim_refs_from_list(data.get("dims", []), f"media def '{data['urn']}'"),
            urn=data["urn"],
            media_type=data["media_type"],
            title=data["title"],
            profile_uri=data.get("profile_uri"),
            schema=data.get("schema"),
            description=data.get("description"),
            documentation=data.get("documentation"),
            validation=validation,
            metadata=data.get("metadata"),
            extensions=data.get("extensions", []),
        )

    def __eq__(self, other) -> bool:
        if not isinstance(other, MediaDef):
            return False
        return (
            self.urn == other.urn
            and self.media_type == other.media_type
            and self.title == other.title
            and self.profile_uri == other.profile_uri
            and self.schema == other.schema
            and self.description == other.description
            and self.documentation == other.documentation
            and self.validation == other.validation
            and self.metadata == other.metadata
            and self.extensions == other.extensions
            and self.dims == other.dims
        )


# =============================================================================
# RESOLVED MEDIA DEFINITION
# =============================================================================


class ResolvedMediaDef:
    """A published media definition, as a lookup of a media URN gives it
    (:func:`resolve_media_urn` gives one for each shape of the URN's base).
    """

    def __init__(
        self,
        media_urn: str,
        media_type: str,
        profile_uri: Optional[str] = None,
        schema: Optional[Any] = None,
        title: Optional[str] = None,
        description: Optional[str] = None,
        documentation: Optional[str] = None,
        validation: Optional[MediaValidation] = None,
        metadata: Optional[Any] = None,
        extensions: Optional[List[str]] = None,
        dims: Optional[List["DimRef"]] = None,
    ):
        """Create a resolved media def

        Args:
            media_urn: The URN of the definition: the shape it was resolved for
            media_type: The MIME media type (e.g., "application/json", "text/plain")
            profile_uri: Optional profile URI
            schema: Optional local JSON Schema for validation
            title: Display-friendly title for the media type
            description: Optional short plain-text description of the media type
            documentation: Optional long-form markdown documentation. Only
                what is specific to the media def.
            validation: Optional validation rules from the media definition
            metadata: Optional metadata (arbitrary key-value pairs for display/categorization)
            extensions: File extensions for storing this media type (e.g., ["pdf"], ["jpg", "jpeg"])
            dims: The dims the media def was built from, and the value chosen
                from each.
        """
        self.media_urn = media_urn
        self.media_type = media_type
        self.profile_uri = profile_uri
        self.schema = schema
        self.title = title
        self.description = description
        self.documentation = documentation
        self.validation = validation
        self.metadata = metadata
        self.extensions = extensions or []
        self.dims: List["DimRef"] = list(dims or [])

    @classmethod
    def from_stored(cls, stored) -> "ResolvedMediaDef":
        """The definition a registry holds (a ``StoredMediaDef``), as a lookup
        gives it: named by the definition's own URN."""
        return cls(
            media_urn=stored.urn,
            media_type=stored.media_type,
            profile_uri=stored.profile_uri,
            schema=stored.schema,
            title=stored.title,
            description=stored.description,
            documentation=stored.documentation,
            validation=(
                MediaValidation.from_dict(stored.validation)
                if stored.validation
                else None
            ),
            metadata=stored.metadata,
            extensions=stored.extensions,
            dims=list(stored.dims),
        )

    def _parse_media_urn(self) -> MediaUrn:
        """Parse the media URN, raising if invalid (should never happen for resolved specs)"""
        return MediaUrn.from_string(self.media_urn)

    def is_record(self) -> bool:
        """Check if this represents a record structure (key-value pairs).
        This indicates internal structure with named fields, regardless of representation format.
        """
        return self._parse_media_urn().is_record()

    def is_opaque(self) -> bool:
        """Check if this has no recognized internal structure.
        Returns True if the "record" marker tag is NOT present.
        """
        return self._parse_media_urn().is_opaque()

    def is_scalar(self) -> bool:
        """Check if this represents a scalar value (single item, not a list).
        This indicates a single value, not a collection.
        """
        return self._parse_media_urn().is_scalar()

    def is_list(self) -> bool:
        """Check if this represents a list/array structure.
        This indicates an ordered collection of values (zero or more items).
        """
        return self._parse_media_urn().is_list()

    def is_structured(self) -> bool:
        """Check if this represents structured data (record or list).
        Structured data has recognized internal organization.
        Note: This does NOT check for the explicit `json` tag - use is_json() for that.
        """
        return self.is_record() or self.is_list()

    def is_json(self) -> bool:
        """Check if this represents JSON representation specifically.
        Returns true if the "json" marker tag is present in the source media URN.
        Note: This only checks for explicit JSON format marker.
        For checking if data is structured (map/list), use is_structured().
        """
        return self._parse_media_urn().is_json()

    def is_image(self) -> bool:
        """Check if this represents image data.
        Returns true if the "image" marker tag is present in the source media URN.
        """
        return self._parse_media_urn().is_image()

    def is_audio(self) -> bool:
        """Check if this represents audio data.
        Returns true if the "audio" marker tag is present in the source media URN.
        """
        return self._parse_media_urn().is_audio()

    def is_video(self) -> bool:
        """Check if this represents video data.
        Returns true if the "video" marker tag is present in the source media URN.
        """
        return self._parse_media_urn().is_video()

    def is_numeric(self) -> bool:
        """Check if this represents numeric data.
        Returns true if the "numeric" marker tag is present in the source media URN.
        """
        return self._parse_media_urn().is_numeric()

    def is_bool(self) -> bool:
        """Check if this represents boolean data.
        Returns true if the "bool" marker tag is present in the source media URN.
        """
        return self._parse_media_urn().is_bool()

    def __eq__(self, other) -> bool:
        if not isinstance(other, ResolvedMediaDef):
            return False
        return (
            self.media_urn == other.media_urn
            and self.media_type == other.media_type
            and self.profile_uri == other.profile_uri
            and self.schema == other.schema
            and self.title == other.title
            and self.description == other.description
            and self.validation == other.validation
            and self.metadata == other.metadata
            and self.extensions == other.extensions
        )


# =============================================================================
# MEDIA URN RESOLUTION
# =============================================================================


class MediaDefError(Exception):
    """Base exception for media def errors"""
    pass


class UnresolvableMediaUrn(MediaDefError):
    """The registry holds no definition of ``shape``, a shape of the base of
    ``media_urn``; ``error`` is the registry's account."""

    def __init__(self, media_urn: str, shape: str, error: Exception):
        super().__init__(
            f"media URN '{media_urn}' has no definition of its shape '{shape}': {error}"
        )
        self.media_urn = media_urn
        self.shape = shape
        self.error = error


class MalformedMediaUrn(MediaDefError):
    """The media URN does not parse."""

    def __init__(self, media_urn: str, error: Exception):
        super().__init__(f"media URN '{media_urn}' does not parse: {error}")
        self.media_urn = media_urn
        self.error = error


class MediaDefUnavailable(MediaDefError):
    """The registry holds the media def and it could not be had from it: its
    fetch was refused or got no answer. ``error`` is the registry's account."""

    def __init__(self, media_urn: str, error: Exception):
        super().__init__(f"media URN '{media_urn}' could not be had from the registry: {error}")
        self.media_urn = media_urn
        self.error = error


class DuplicateMediaUrn(MediaDefError):
    """Duplicate media URN in media_defs array"""
    pass


async def resolve_media_urn(
    media_urn: str,
    registry: "capdag.fabric.registry.FabricRegistry",
) -> List[ResolvedMediaDef]:
    """Resolve a media URN a cap names to the definitions it is held with: the
    definition of each shape of its base, in the shapes' order.

    This is the single resolution path for every lookup of a cap's media URN.
    The base sets aside every tag that lets its key be absent (``!k``, ``?k``,
    ``k=a|b|!``), and a base naming a set of values at a key names one kind
    for each value, so ``media:enc=utf8;text=prose|pip-requirements;!ext``
    resolves to the prose definition and the pip requirements definition, and
    a URN naming one kind to its one definition. Each ``ResolvedMediaDef``
    carries its definition's URN. A value of the URN is a value of some one of
    them.

    The definitions come from the registry's in-memory and disk cache, or are
    fetched from the registry (blocked by its offline flag if set).

    Raises:
        UnresolvableMediaUrn: naming the shape the registry holds no
            definition of.
        MediaDefUnavailable: why a definition it holds could not be fetched.
        MalformedMediaUrn: the URN does not parse.
    """
    from capdag.fabric.registry import FabricRegistryError, NotFoundError

    try:
        parsed = MediaUrn.from_string(media_urn)
    except Exception as e:
        raise MalformedMediaUrn(media_urn, e) from e
    definitions: List[ResolvedMediaDef] = []
    for shape in parsed.reference_base().splits():
        shape_text = shape.to_string()
        try:
            stored = await registry.get_media_def(shape_text)
        except NotFoundError as e:
            raise UnresolvableMediaUrn(media_urn, shape_text, e) from e
        except FabricRegistryError as e:
            raise MediaDefUnavailable(media_urn, e) from e
        definitions.append(ResolvedMediaDef.from_stored(stored))
    return definitions


def validate_media_defs_no_duplicates(media_defs: List[MediaDef]) -> None:
    """Validate that media_defs array has no duplicate URNs.

    Args:
        media_defs: The media_defs array to validate

    Raises:
        DuplicateMediaUrn: If any URN appears more than once
    """
    seen = set()
    for spec in media_defs:
        if spec.urn in seen:
            raise DuplicateMediaUrn(spec.urn)
        seen.add(spec.urn)
