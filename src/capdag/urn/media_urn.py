"""Media URN - Data type specification using tagged URN format

Media URNs use the tagged URN format with "media" prefix to describe
data types. They replace the old spec ID system (e.g., `media:string`).

Format: `media:<type>[;subtype=<subtype>][;v=<version>][;profile=<url>][;...]`

Examples:
- `media:string`
- `media:object`
- `media:application;subtype=json;profile="https://example.com/schema"`
- `media:image;subtype=png`

Media URNs are just tagged URNs with the "media" prefix. Comparison and
matching use standard tagged URN semantics.
"""

from typing import List, Optional
from tagged_urn import Constraint, TaggedUrn, TaggedUrnBuilder, TaggedUrnError, exact_value

from capdag import _formal


# =============================================================================
# STANDARD MEDIA URN CONSTANTS
# =============================================================================

# Primitive types - URNs must match base.toml definitions
# Media URN for void (no input/output) - no coercion tags
MEDIA_VOID = "media:void"
# Media URN for string type — any UTF-8 string (enc=utf8): prose, code, markup or a
# textual serialization alike. Scalar by default (no list marker).
MEDIA_STRING = "media:enc=utf8"
# Media URN for plain text — UTF-8 text written to be read. What a cap that
# reads text as language (summarizing, classifying, embedding, prompting a
# model) takes; every prose file type, document page, digitized text and image
# description conforms to it, and source code, markup and serialized data do not.
MEDIA_PLAIN_TEXT = "media:enc=utf8;text=prose"
# Media URN for integer type — numeric (math ops valid), scalar by default
MEDIA_INTEGER = "media:integer;numeric"
# Media URN for number type — numeric, scalar by default
MEDIA_NUMBER = "media:numeric"
# Media URN for boolean type - uses "bool" not "boolean" per base.toml
MEDIA_BOOLEAN = "media:bool"
# Media URN for a generic record/object type — internal key-value structure, no content-format claim
MEDIA_OBJECT = "media:record"
# Media URN for the top type — the most general media type (no constraints)
MEDIA_IDENTITY = "media:"

# List types - URNs must match base.toml definitions
# Media URN for untyped list - ordered sequence of opaque byte sequences
MEDIA_LIST = "media:list"
# Media URN for string list type — ordered sequence of bare UTF-8 text values
MEDIA_STRING_LIST = "media:enc=utf8;list"
# Media URN for integer list type — numeric with list marker
MEDIA_INTEGER_LIST = "media:integer;list;numeric"
# Media URN for number list type - one number per line
MEDIA_NUMBER_LIST = "media:list;numeric"
# Media URN for boolean list type - one boolean per line
MEDIA_BOOLEAN_LIST = "media:bool;list"
# Media URN for object list type - list marker, record (each item has structure)
MEDIA_OBJECT_LIST = "media:list;record"

# Semantic media types for specialized content
# Media URN for PNG image data
MEDIA_PNG = "media:ext=png;image"
# Media URN for JPEG image data
MEDIA_JPEG = "media:ext=jpeg;image"
# Media URN for GIF image data
MEDIA_GIF = "media:ext=gif;image"
# Media URN for BMP image data
MEDIA_BMP = "media:ext=bmp;image"
# Media URN for TIFF image data
MEDIA_TIFF = "media:ext=tiff;image"
# Media URN for WebP image data
MEDIA_WEBP = "media:ext=webp;image"
# The mediums. Each is the type every format of that medium conforms to
# (`media:ext=png;image` is a `media:image`), and what an abstract cap over
# per-format caps declares.
# Media URN for an image in any format (png, jpeg, webp, etc.)
MEDIA_IMAGE = "media:image"
# Media URN for audio in any format (wav, mp3, flac, raw frames, etc.)
MEDIA_AUDIO = "media:audio"
# Media URN for a document in any format (pdf, docx, epub, etc.)
MEDIA_DOCUMENT = "media:document"
# Media URN for WAV audio data
MEDIA_WAV = "media:audio;ext=wav"
# Media URN for MP3 audio data
MEDIA_MP3 = "media:audio;ext=mp3"
# Media URN for FLAC audio data
MEDIA_FLAC = "media:audio;ext=flac"
# Media URN for OGG audio data
MEDIA_OGG = "media:audio;ext=ogg"
# Media URN for AAC audio data
MEDIA_AAC = "media:audio;ext=aac"
# Media URN for M4A audio data
MEDIA_M4A = "media:audio;ext=m4a"
# Media URN for AIFF audio data
MEDIA_AIFF = "media:audio;ext=aiff"
# Media URN for Opus audio data
MEDIA_OPUS = "media:audio;ext=opus"
# Media URN for a video in any container (mp4, webm, mov, etc.)
MEDIA_VIDEO = "media:video"
# Media URN for MP4 video data
MEDIA_MP4 = "media:ext=mp4;video"
# Media URN for MOV video data
MEDIA_MOV = "media:ext=mov;video"
# Media URN for WebM video data
MEDIA_WEBM = "media:ext=webm;video"
# Media URN for MKV video data
MEDIA_MKV = "media:ext=mkv;video"

# Semantic AI input types - distinguished by their purpose/context
# Document types (PRIMARY naming - type IS the format)
# Media URN for PDF documents
MEDIA_PDF = "media:document;ext=pdf"
# Media URN for EPUB documents
MEDIA_EPUB = "media:document;ext=epub"

# Text format types (PRIMARY naming - type IS the format)
# Media URN for Markdown text
MEDIA_MD = "media:enc=utf8;ext=md;text=prose"
# Media URN for plain text
MEDIA_TXT = "media:enc=utf8;ext=txt;text=prose"
# Media URN for reStructuredText
MEDIA_RST = "media:enc=utf8;ext=rst;text=prose"
# Media URN for log files
MEDIA_LOG = "media:enc=utf8;ext=log;text=prose"
# Media URN for HTML documents
MEDIA_HTML = "media:enc=utf8;ext=html"
# Media URN for XML documents
MEDIA_XML = "media:enc=utf8;ext=xml"
# Media URN for JSON data - has record marker (structured key-value)
MEDIA_JSON = "media:enc=utf8;fmt=json;record"
# Media URN for JSON with schema constraint (input for structured queries)
MEDIA_JSON_SCHEMA = "media:enc=utf8;fmt=json;json-schema;record"
# Media URN for YAML data - has record marker (structured key-value)
MEDIA_YAML = "media:enc=utf8;fmt=yaml;record"

# Format-specific variants for JSON, YAML, CSV
MEDIA_JSON_VALUE = "media:enc=utf8;fmt=json"
MEDIA_JSON_RECORD = "media:enc=utf8;fmt=json;record"
MEDIA_JSON_LIST = "media:enc=utf8;fmt=json;list"
MEDIA_JSON_LIST_RECORD = "media:enc=utf8;fmt=json;list;record"
MEDIA_YAML_VALUE = "media:enc=utf8;fmt=yaml"
MEDIA_YAML_RECORD = "media:enc=utf8;fmt=yaml;record"
MEDIA_YAML_LIST = "media:enc=utf8;fmt=yaml;list"
MEDIA_YAML_LIST_RECORD = "media:enc=utf8;fmt=yaml;list;record"
MEDIA_CSV = "media:enc=utf8;fmt=csv;list;record"
MEDIA_CSV_LIST = "media:enc=utf8;fmt=csv;list;record"

# File path type — for arguments that represent filesystem paths.
# There is a single media URN; cardinality (single file vs many) lives on
# `is_sequence`, not on URN tags.
MEDIA_FILE_PATH = "media:enc=utf8;file-path"

# Media URN for a single page of prose extracted from a document, as content
MEDIA_TEXTABLE_PAGE = "media:enc=utf8;page;text=prose"

# Semantic text input types - distinguished by their purpose/context
# Media URN for model spec (provider:model format, HuggingFace name, etc.)
# Generic, backend-agnostic — used by modelcartridge for download/status/path operations.
MEDIA_MODEL_SPEC = "media:enc=utf8;model-spec"

# Backend + use-case specific model-spec variants.
# Each inference cap declares the variant matching its backend and purpose,
# so slot values can target a specific cartridge+task without ambiguity.

# GGUF backend
# GGUF vision model spec (e.g. moondream2)
MEDIA_MODEL_SPEC_GGUF_VISION = "media:enc=utf8;gguf;model-spec;tokenizer-embedded-gguf;vision"
# GGUF LLM model spec (e.g. Mistral-7B)
MEDIA_MODEL_SPEC_GGUF_LLM = "media:enc=utf8;gguf;llm;model-spec;tokenizer-embedded-gguf"
# GGUF embeddings model spec (e.g. nomic-embed)
MEDIA_MODEL_SPEC_GGUF_EMBEDDINGS = "media:embeddings;enc=utf8;gguf;model-spec;tokenizer-embedded-gguf"

# MLX backend
# MLX vision model spec (e.g. Qwen3-VL)
MEDIA_MODEL_SPEC_MLX_VISION = "media:enc=utf8;mlx;model-spec;vision"
# MLX LLM model spec (e.g. Llama-3.2-3B)
MEDIA_MODEL_SPEC_MLX_LLM = "media:enc=utf8;llm;mlx;model-spec"
# MLX embeddings model spec (e.g. all-MiniLM-L6-v2)
MEDIA_MODEL_SPEC_MLX_EMBEDDINGS = "media:embeddings;enc=utf8;mlx;model-spec"

# Candle backend
# Candle vision model spec (e.g. BLIP)
MEDIA_MODEL_SPEC_CANDLE_VISION = "media:candle;enc=utf8;model-spec;repo-safetensors;tokenizer-unified;vision"
# Candle text embeddings model spec (e.g. BERT)
MEDIA_MODEL_SPEC_CANDLE_EMBEDDINGS = "media:candle;embeddings;enc=utf8;model-spec;repo-safetensors;tokenizer-unified"
# Candle image embeddings model spec (e.g. CLIP)
MEDIA_MODEL_SPEC_CANDLE_IMAGE_EMBEDDINGS = "media:candle;enc=utf8;image-embeddings;model-spec"
# Candle transcription model spec (e.g. Whisper)
MEDIA_MODEL_SPEC_CANDLE_TRANSCRIPTION = "media:candle;enc=utf8;model-spec;repo-safetensors;tokenizer-unified;transcription"
# Media URN for MLX model path
MEDIA_MLX_MODEL_PATH = "media:enc=utf8;mlx-model-path"
# Media URN for model repository (input for list-models) - matches CATALOG
MEDIA_MODEL_REPO = "media:enc=utf8;fmt=json;model-repo;record"
# Media URN for HuggingFace token (secret)
MEDIA_HF_TOKEN = "media:enc=utf8;hf-token;secret"
# Media URN for model architecture list - JSON record
MEDIA_MODEL_ARCH_LIST = "media:enc=utf8;fmt=json;model-arch-list;record"
# Media URN for model search request - JSON record
MEDIA_MODEL_SEARCH_REQUEST = "media:enc=utf8;fmt=json;model-search-request;record"
# Media URN for model search response - JSON record
MEDIA_MODEL_SEARCH_RESPONSE = "media:enc=utf8;fmt=json;model-search-response;record"
# Media URN for model filter resolution - JSON record
MEDIA_MODEL_FILTER_RESOLUTION = "media:enc=utf8;fmt=json;model-filter-resolution;record"

# CAPDAG output types - all record structures (JSON objects)
# Media URN for model dimension output - matches CATALOG
MEDIA_MODEL_DIM = "media:integer;model-dim;numeric"
# Media URN for model download output - record structure
MEDIA_DOWNLOAD_OUTPUT = "media:download-result;enc=utf8;fmt=json;record"
# Media URN for model list output - record structure
MEDIA_LIST_OUTPUT = "media:enc=utf8;fmt=json;model-list;record"
# Media URN for model status output - record structure
MEDIA_STATUS_OUTPUT = "media:enc=utf8;fmt=json;model-status;record"
# Media URN for model contents output - record structure
MEDIA_CONTENTS_OUTPUT = "media:enc=utf8;fmt=json;model-contents;record"
# Media URN for model availability output - record structure
MEDIA_AVAILABILITY_OUTPUT = "media:enc=utf8;fmt=json;model-availability;record"
# Media URN for model path output - record structure
MEDIA_PATH_OUTPUT = "media:enc=utf8;fmt=json;model-path;record"
# Media URN for embedding vector output - record structure
MEDIA_EMBEDDING_VECTOR = "media:embedding-vector;enc=utf8;fmt=json;record"
# Media URN for a vision model's description of an image, as content: prose
# (`text=prose`, so every cap that reads text as language accepts it) whose
# kind is `text-kind=image-description`. No file type carries a text kind.
MEDIA_IMAGE_DESCRIPTION = "media:enc=utf8;text=prose;text-kind=image-description"
# Media URN for a transcript - the JSON record a transcription produces
MEDIA_TRANSCRIPT_OUTPUT = "media:enc=utf8;fmt=json;record;transcript"
# Media URN for decision output (Make Decision) - matches CATALOG
MEDIA_DECISION = "media:decision;enc=utf8;fmt=json;record"

# Semantic-judgment record — the shared output envelope of the
# semantic-primitive cap family (docs/semantic-primitives.md, law P2).
MEDIA_SEMANTIC_JUDGMENT = "media:enc=utf8;fmt=json;record;semantic-judgment"
# Media URN for adapter selection output - JSON record
MEDIA_ADAPTER_SELECTION = "media:adapter-selection;enc=utf8;fmt=json;record"

# Fabric registry lookup wire types (consumed/produced by cap:lookup-cap;fabric
# and cap:lookup-media-def;fabric, both implemented by fetchcartridge).
MEDIA_CAP_URN = "media:cap-urn;enc=utf8"
MEDIA_MEDIA_URN = "media:enc=utf8;media-urn"
MEDIA_CAP_DEFINITION = "media:cap-definition;enc=utf8;fmt=json;record"
MEDIA_MEDIA_DEFINITION = "media:enc=utf8;fmt=json;media-definition;record"
MEDIA_FABRIC_DEFVER = "media:defver;enc=utf8"


# Helper functions to build media URNs. The extension is carried on
# the keyed `ext=<value>` axis so that `MediaUrn.extension()` (which
# looks up the `ext` tag) resolves correctly.
def file_media_urn_for_ext(ext: str) -> str:
    """Helper to build a bare file media URN for a given extension — a file of
    the given type with no content-format or encoding claim (e.g. media:document;ext=pdf)."""
    return f"media:ext={ext}"


# The file extensions whose content is prose — text written to be read rather
# than code, markup or data to be parsed. A UTF-8 file of one of these types
# carries `text=prose`, as the fabric's `text` dim declares (a `.txt` is prose
# by presumption; its bytes may prove it pip requirements instead).
PLAIN_TEXT_EXTENSIONS = ("txt", "md", "rst", "asciidoc", "org", "log")


def text_media_urn_for_ext(ext: str) -> str:
    """Helper to build a UTF-8 text file media URN for a given extension
    (media:enc=utf8;ext=html; a prose type is plain text besides:
    media:enc=utf8;ext=md;text=prose)."""
    if ext in PLAIN_TEXT_EXTENSIONS:
        return f"media:enc=utf8;ext={ext};text=prose"
    return f"media:enc=utf8;ext={ext}"


def image_media_urn_for_ext(ext: str) -> str:
    """Helper to build image media URN with extension"""
    return f"media:ext={ext};image"


def audio_media_urn_for_ext(ext: str) -> str:
    """Helper to build audio media URN with extension"""
    return f"media:audio;ext={ext}"


# =============================================================================
# MEDIA URN TYPE
# =============================================================================

class MediaUrnError(Exception):
    """Base exception for media URN errors"""
    pass


class MediaUrnPrefixError(MediaUrnError):
    """A tagged URN whose prefix is not ``media``."""
    pass


class MediaUrn:
    """A media URN representing a data type specification

    Media URNs are tagged URNs with the "media" prefix. They describe data
    types using tags like `type`, `subtype`, `v` (version), and `profile`.

    This is a newtype wrapper around `TaggedUrn` that enforces the "media"
    prefix and provides convenient accessors for common tags.
    """

    PREFIX = "media"

    def __init__(self, urn: TaggedUrn):
        """Create a new MediaUrn from a TaggedUrn.

        Raises MediaUrnError if:
        - The TaggedUrn doesn't have the "media" prefix.
        - The ``void`` marker tag is combined with any other tag.
          ``media:void`` is the type-theoretic unit ``()`` and admits
          no refinements; reasons or labels belong on cap-tags or
          args, not as media URN tags. Only the marker is atomic:
          ``media:!void;…`` and ``media:?void;…`` do not say void.
        """
        if urn.get_prefix() != self.PREFIX:
            raise MediaUrnPrefixError(
                f"Invalid prefix: expected '{self.PREFIX}', got '{urn.get_prefix()}'"
            )
        if urn.has_marker_tag("void") and len(urn.tags) > 1:
            extras = sorted(k for k in urn.tags if k != "void")
            raise MediaUrnError(
                "media:void is atomic and cannot be refined; got extra tag(s): "
                f"{', '.join(extras)}. Move why/how this void is used into "
                "cap-tags or args, not the media URN."
            )
        self._urn = urn

    @classmethod
    def from_string(cls, s: str) -> "MediaUrn":
        """Create a MediaUrn from a string representation

        The string must be a valid tagged URN with the "media" prefix.
        Whitespace and empty input validation is handled by TaggedUrn.from_string.
        """
        urn = TaggedUrn.from_string(s)
        return cls(urn)

    def inner(self) -> TaggedUrn:
        """Get the inner TaggedUrn"""
        return self._urn

    def get_tag(self, key: str) -> Optional[Constraint]:
        """The constraint this media writes for ``key``, or None when it does
        not mention it."""
        return self._urn.get_tag(key)

    def exact_value(self, key: str) -> Optional[str]:
        """The exact value this media writes for ``key`` (``key=value``); None
        when it does not mention the key or constrains it in another form."""
        return exact_value(self._urn.get_tag(key))

    def has_tag(self, key: str, value: str) -> bool:
        """Whether this media writes the exact value ``value`` for ``key``."""
        return self._urn.has_tag(key, value)

    def with_tag(self, key: str, constraint: Constraint) -> "MediaUrn":
        """A new MediaUrn with a tag added or replaced; the key must be an
        identifier and the constraint one a URN can write."""
        new_urn = self._urn.with_tag(key, constraint)
        return MediaUrn(new_urn)

    def without_tag(self, key: str) -> "MediaUrn":
        """Create a new MediaUrn without a specific tag"""
        new_urn = self._urn.without_tag(key)
        return MediaUrn(new_urn)

    def reference_base(self) -> "MediaUrn":
        """The base of this URN written as a reference: the URN without every
        tag that lets its key be absent (``!k``, ``?k``, ``k?=v``,
        ``k=a|b|!``). Such a tag does not name only values — ``!k`` says the
        dim has none, ``?k`` leaves it open — so it refines a published type
        rather than naming another: ``media:enc=utf8;fmt=json;!ext`` and
        ``media:enc=utf8;fmt=json;?list;?record`` both have the base
        ``media:enc=utf8;fmt=json``. Which tags go is decided from the parsed
        constraint by tagged-urn's model (``TaggedUrn.admits_absence``).

        The base is what the reference's shapes are cut from, not a
        definition: the reference resolves to the published definition of
        each of the base's :meth:`splits`, so a base naming a set of values
        (``media:enc=utf8;text=prose|pip-requirements``) resolves to one
        definition for each value."""
        base = self._urn
        for key in self._urn.tags:
            if self._urn.admits_absence(key):
                base = base.without_tag(key)
        return MediaUrn(base)

    @staticmethod
    def least_upper_bound(urns: "List[MediaUrn]") -> "MediaUrn":
        """The most specific media type every one of ``urns`` conforms to: their
        common denominator, as a gather's element type or the meeting point
        where branches of different media converge.

        Made by tagged-urn's proved model (``TaggedUrn.least_upper_bound``):
        key by key, the bound allows exactly the states some input allows, and
        a key some input allows every state of is left out.

        - [media:document;ext=pdf, media:ext=png;image] -> media:ext=pdf|png
        - [media:ext=png, media:ext!=pdf] -> media:ext!=pdf (one holds the other)
        - [media:enc=utf8;fmt=json;list, media:enc=utf8;fmt=json] -> media:enc=utf8;fmt=json
        - no inputs -> media:
        """
        from tagged_urn import TaggedUrn

        return MediaUrn(TaggedUrn.least_upper_bound("media", [u._urn for u in urns]))

    def splits(self) -> "List[MediaUrn]":
        """The shapes this media type may have: at every key it writes,
        absence apart from presence, and each value of a finite set apart from
        the others; a key allowing every value but some stays whole. Read
        complete, the parts hold exactly what this type holds.

        - media:enc=utf8;fmt=json;?list -> media:enc=utf8;fmt=json;!list, media:enc=utf8;fmt=json;list
        - media:ext=jpeg|png;image -> media:ext=jpeg;image, media:ext=png;image
        """
        return [MediaUrn._from_formal(part) for part in _formal.splits(self._urn.formal)]

    def ends_on(self, bookends: "List[MediaUrn]") -> "Optional[List[MediaUrn]]":
        """The bookends a node of this type ends on: for each of its parts
        (:meth:`splits`), the first of ``bookends`` that is the same as the part
        read complete; None when some part is none of them. A route reaching a
        node that ends on bookends may give a file of any of them."""
        ends = _formal.ends_on([b._urn.formal for b in bookends], self._urn.formal)
        if ends is None:
            return None
        return [MediaUrn._from_formal(end) for end in ends]

    def holds_file(self, bookends: "List[MediaUrn]") -> bool:
        """Whether some file type of ``bookends``, read complete, is inside this
        type, read open: a target one is inside is reached only by what a route
        gives. Decided by the proved model (``CapDAG.Exec.targetHoldsFile``)."""
        return _formal.target_holds_file([b._urn.formal for b in bookends], self._urn.formal)

    @staticmethod
    def _from_formal(formal) -> "MediaUrn":
        """A media URN the generated model gave back for media URNs it was
        handed."""
        return MediaUrn(TaggedUrn.from_formal(formal))

    def tags_to_string(self) -> str:
        """Serialize just the tags portion (without "media:" prefix)

        Returns tags in canonical form with proper quoting and sorting.
        """
        return self._urn.tags_to_string()

    def to_string(self) -> str:
        """Get the canonical string representation"""
        return self._urn.to_string()

    def conforms_to(self, pattern: "MediaUrn") -> bool:
        """Check if this media URN (instance) satisfies the pattern's constraints.

        An instance conforms to a pattern when the instance has all tags
        required by the pattern. Missing tags in the pattern are wildcards.
        Equivalent to pattern.accepts(self).
        """
        return self._urn.conforms_to(pattern._urn)

    def accepts(self, instance: "MediaUrn") -> bool:
        """Check if this media URN (pattern) accepts the given instance.

        A pattern accepts an instance when the instance has all tags
        required by the pattern. Missing tags in the pattern are wildcards.
        Equivalent to instance.conforms_to(self).
        """
        return self._urn.accepts(instance._urn)

    def meets(self, other: "MediaUrn") -> bool:
        """Whether this media type and ``other`` COULD describe the same value:
        not a guarantee (``conforms_to``), and not excluded. ``media:ext`` meets
        ``media:document;ext=pdf``; ``media:document;ext=pdf`` does not meet ``media:ext=png``."""
        return self._urn.meets(other._urn)

    def satisfies(self, pattern: "MediaUrn") -> bool:
        """Whether a VALUE whose media this is satisfies the type ``pattern``.

        ``conforms_to`` compares two types, and a type that does not mention a
        key says nothing about it. A value that exists is complete: the tags it
        does not have, it does not have. Use this where the left side is the
        media of actual data — a stream that arrived, an output that was
        produced."""
        return self._urn.satisfies(pattern._urn)

    def within_complete(self, output: "MediaUrn") -> bool:
        """Whether this media URN, read complete, lies inside ``output`` read
        complete: both sides say everything they hold, so a tag ``output`` does
        not mention is one it does not give. A label stated for an output other
        than a cap's main one is held to this: ``media:enc=utf8;fmt=json;record``
        is not inside ``media:enc=utf8;fmt=json``, and is inside
        ``media:enc=utf8;fmt=json;?record``. Decided by the proved model
        (``CapDAG.Exec.withinComplete``)."""
        return _formal.within_complete(self._urn.formal, output._urn.formal)

    def may_satisfy(self, pattern: "MediaUrn") -> bool:
        """Whether a value whose media this is COULD satisfy ``pattern``."""
        return self._urn.may_satisfy(pattern._urn)

    def is_comparable(self, other: "MediaUrn") -> bool:
        """Check if two media URNs are comparable in the order-theoretic sense.

        Two URNs are comparable if either one accepts (subsumes) the other.
        This is the symmetric closure of the accepts relation.
        Use for discovery/validation: are they on the same specialization chain?
        """
        return self.accepts(other) or other.accepts(self)

    def is_equivalent(self, other: "MediaUrn") -> bool:
        """Check if two media URNs are equivalent in the order-theoretic sense.

        Two URNs are equivalent if each accepts (subsumes) the other.
        This means they have the same tag set (order-independent equality).
        Use for exact stream matching.
        """
        return self.accepts(other) and other.accepts(self)

    def structural_cmp(self, other: "MediaUrn") -> int:
        """The structural order of two media URNs, read from what they say and
        never from their text: the scheme, then the tags in key order, each by
        its key, then by its constraint's form in the truth table's order
        (``?k``, ``k?=…``, ``k=…|!``, ``k``, ``k!=…``, ``k=…``, ``!k``), then by
        its values as a sorted set; a URN whose tags are the beginning of
        another's stands first. It is -1, 0 or 1, decided by the proved model
        (``Detect.mediaOrder``), whose ``mediaOrder_eq`` says two URNs it puts
        in one place are equivalent. Where media types are listed in a fixed
        order, they are put in this one."""
        order = _formal.media_order(self._urn.formal, other._urn.formal)
        if isinstance(order, _formal.OrderingLt):
            return -1
        if isinstance(order, _formal.OrderingEq):
            return 0
        return 1

    def specificity(self) -> int:
        """Get the specificity of this media URN

        Specificity is calculated from tag values (not just count).
        """
        return self._urn.specificity()

    def has_marker_tag(self, tag_name: str) -> bool:
        """Whether ``tag_name`` is present as a marker (written as just the
        key): a boolean-like property of the media type."""
        return self._urn.has_marker_tag(tag_name)

    def is_scalar(self) -> bool:
        """Check if this media URN represents a single value (not a list).
        Returns True if the "list" marker tag is NOT present."""
        return not self.has_marker_tag("list")

    def is_list(self) -> bool:
        """Check if this media URN has list as a semantic data format tag.
        This is a semantic type check about data format, NOT cardinality.
        Returns True if the "list" marker tag is present."""
        return self.has_marker_tag("list")

    def is_record(self) -> bool:
        """Check if this media URN has internal record structure (key-value pairs).
        Returns True if the "record" marker tag is present."""
        return self.has_marker_tag("record")

    def is_opaque(self) -> bool:
        """Check if this media URN has no recognized internal structure.
        Returns True if the "record" marker tag is NOT present."""
        return not self.has_marker_tag("record")

    def is_json(self) -> bool:
        """Check if this value's content format is JSON (fmt=json)."""
        return self.exact_value("fmt") == "json"

    def is_yaml(self) -> bool:
        """Check if this value's content format is YAML (fmt=yaml)."""
        return self.exact_value("fmt") == "yaml"

    def is_csv(self) -> bool:
        """Check if this value's content format is CSV (fmt=csv)."""
        return self.exact_value("fmt") == "csv"

    def is_image(self) -> bool:
        """Check if this represents image data.
        Returns true if the "image" marker tag is present.
        """
        return self.has_marker_tag("image")

    def is_audio(self) -> bool:
        """Check if this represents audio data.
        Returns true if the "audio" marker tag is present.
        """
        return self.has_marker_tag("audio")

    def is_video(self) -> bool:
        """Check if this represents video data.
        Returns true if the "video" marker tag is present.
        """
        return self.has_marker_tag("video")

    def is_numeric(self) -> bool:
        """Check if this represents numeric data.
        Returns true if the "numeric" marker tag is present.
        """
        return self.has_marker_tag("numeric")

    def is_bool(self) -> bool:
        """Check if this represents boolean data.
        Returns true if the "bool" marker tag is present.
        """
        return self.has_marker_tag("bool")

    def is_void(self) -> bool:
        """Check if this represents a void (no data) type — the
        **unit type** in the type-theoretic reading. ``media:void`` is
        the nullary value; a cap with ``media:void`` on a side has no
        meaningful data on that side. NOT "invalid" or "absent".

        True only for the ``void`` marker (``void``, the constraint present):
        ``media:!void`` says the media must not be void, and
        ``media:?void`` leaves it open.
        """
        return self.has_marker_tag("void")

    def is_top(self) -> bool:
        """True if this is the **top** media URN — the universal
        wildcard ``media:`` with no tags. Order-theoretically, every
        other media URN ``conforms_to`` this one. Distinct from
        ``is_void``: top means "any data type accepted here," void
        means "no data flows here."
        """
        return len(self._urn.tags) == 0

    def is_file_path(self) -> bool:
        """True if this URN specializes `media:file-path`.

        There is a single file-path media URN; cardinality (single file vs
        many files) is carried on the wire via `is_sequence`, not via URN
        tags. Callers deciding scalar-vs-sequence must look at the arg
        definition's `is_sequence` flag instead.
        """
        return self.has_marker_tag("file-path")

    def is_live_feed(self) -> bool:
        """True if this URN carries the ``live`` marker tag — a live-feed
        REFERENCE (13.2 §Reference Media): the arg value is a selector
        record the runtime resolves into an unbounded content stream via a
        registered provider, the same transport-resolution family as
        ``media:file-path``. This is the canonical membership predicate for
        that family; callers must not test the ``live`` tag themselves.
        """
        return self.has_marker_tag("live")

    def extension(self) -> Optional[str]:
        """The extension this media names exactly (``ext=pdf`` gives "pdf"),
        or None."""
        return self.exact_value("ext")

    def __str__(self) -> str:
        return self.to_string()

    def __repr__(self) -> str:
        return f"MediaUrn('{self.to_string()}')"

    def ordering_key(self) -> tuple:
        """The key media URNs are ordered by: the tagged URN's order, by its
        parts (``TaggedUrn.ordering_key``) — NOT the order of the canonical
        text, which differs wherever one key is the beginning of another
        (`file` and `file-path`). Everything canonical that sorts by URN sorts
        by this."""
        return self._urn.ordering_key()

    def _cmp_key(self) -> tuple:
        return self.ordering_key()

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, MediaUrn):
            return False
        return self._urn == other._urn

    def __hash__(self) -> int:
        return hash(self._urn)
