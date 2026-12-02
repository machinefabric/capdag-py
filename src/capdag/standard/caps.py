"""Standard capability URN builders

This module provides standard capability URN builders used across
all CapDAG cartridges. These are the single source of truth for URN construction.
"""

from dataclasses import dataclass
from typing import List, Optional, Tuple

from capdag.urn.cap_urn import CapEffect, CapUrn, CapUrnBuilder
from capdag.cap.definition import Cap, CapArg, CapOutput, StdinSource, CliFlagSource
from capdag.urn.media_urn import (
    # Fabric registry lookup
    MEDIA_CAP_URN,
    MEDIA_MEDIA_URN,
    MEDIA_CAP_DEFINITION,
    MEDIA_MEDIA_DEFINITION,
    MEDIA_FABRIC_DEFVER,
    # Primitives
    MEDIA_STRING,
    MEDIA_PLAIN_TEXT,
    MEDIA_INTEGER,
    MEDIA_NUMBER,
    MEDIA_BOOLEAN,
    MEDIA_OBJECT,
    MEDIA_IDENTITY,
    MEDIA_VOID,
    MEDIA_ADAPTER_SELECTION,
    # List types
    MEDIA_STRING_LIST,
    MEDIA_INTEGER_LIST,
    MEDIA_NUMBER_LIST,
    MEDIA_BOOLEAN_LIST,
    MEDIA_OBJECT_LIST,
    # Semantic media types
    MEDIA_PNG,
    # Document types
    MEDIA_PDF,
    MEDIA_EPUB,
    # Text format types
    MEDIA_MD,
    MEDIA_TXT,
    MEDIA_RST,
    MEDIA_LOG,
    # Semantic input types
    MEDIA_MODEL_SPEC,
    MEDIA_MODEL_REPO,
    MEDIA_JSON_SCHEMA,
    MEDIA_TEXTABLE_PAGE,
    # CAPDAG output types
    MEDIA_MODEL_DIM,
    MEDIA_DOWNLOAD_OUTPUT,
    MEDIA_LIST_OUTPUT,
    MEDIA_STATUS_OUTPUT,
    MEDIA_CONTENTS_OUTPUT,
    MEDIA_AVAILABILITY_OUTPUT,
    MEDIA_PATH_OUTPUT,
    MEDIA_EMBEDDING_VECTOR,
    MEDIA_JSON,
    MEDIA_DECISION,
    # Format conversion types (JSON, YAML, CSV variants)
    MEDIA_JSON_VALUE,
    MEDIA_JSON_RECORD,
    MEDIA_JSON_LIST,
    MEDIA_JSON_LIST_RECORD,
    MEDIA_YAML_VALUE,
    MEDIA_YAML_LIST,
    MEDIA_YAML_LIST_RECORD,
    MEDIA_CSV,
)


# =============================================================================
# STANDARD CAP URN CONSTANTS
# =============================================================================

# Identity capability — the categorical identity morphism. MANDATORY in every capset.
# Accepts any media type as input and preserves the runtime media identity.
CAP_IDENTITY = "cap:effect=none"

# Discard capability — the terminal morphism. Standard, NOT mandatory.
# Accepts any media type as input and produces void output.
# Canonical form: default in= (media:) and default effect (declared)
# are omitted; only out=media:void remains.
# The capdag lib provides a default implementation; cartridges may override.
CAP_DISCARD = "cap:out=media:void"

# Adapter-selection capability. Its output is optional: a cartridge with nothing
# to claim gives no answer. The default implementation ends with an empty END
# (no claim). Cartridges that inspect file content override it with a handler
# that answers {"media_urns": [...]}, naming at least one claim, when it has one.
CAP_ADAPTER_SELECTION = 'cap:in="media:";out="media:adapter-selection;enc=utf8;fmt=json;record"'

# Fabric registry lookup caps. Implemented by fetchcartridge.
# CAP_LOOKUP_CAP_FABRIC resolves a canonical cap URN to its full flattened
# cap definition; CAP_LOOKUP_MEDIA_DEF_FABRIC does the same for media defs.
CAP_LOOKUP_CAP_FABRIC = (
    'cap:in="media:cap-urn;enc=utf8";fabric;lookup-cap;'
    'out="media:cap-definition;enc=utf8;fmt=json;record"'
)
CAP_LOOKUP_MEDIA_DEF_FABRIC = (
    'cap:in="media:enc=utf8;media-urn";fabric;lookup-media-def;'
    'out="media:enc=utf8;fmt=json;media-definition;record"'
)


# =============================================================================
# HELPER FUNCTIONS
# =============================================================================


def identity_urn() -> CapUrn:
    """Parse and return the canonical identity CapUrn from CAP_IDENTITY."""
    return CapUrn.from_string(CAP_IDENTITY)


def discard_urn() -> CapUrn:
    """Parse and return the canonical discard CapUrn from CAP_DISCARD."""
    return CapUrn.from_string(CAP_DISCARD)


def adapter_selection_urn() -> CapUrn:
    """Parse and return the canonical adapter-selection CapUrn from CAP_ADAPTER_SELECTION."""
    return CapUrn.from_string(CAP_ADAPTER_SELECTION)


def identity_cap() -> Cap:
    """Construct the canonical Identity Cap definition."""
    urn = identity_urn()
    cap = Cap.with_description(
        urn,
        "Identity",
        ["identity"],
        "The categorical identity morphism. Echoes input as output unchanged. Mandatory in every capability set.",
    )
    cap.add_arg(CapArg(
        media_urn="media:",
        name="input",
        required=True,
        sources=[StdinSource("media:")],
    ))
    cap.add_output(CapOutput("media:", "output", "The input data, unchanged"))
    return cap


def discard_cap() -> Cap:
    """Construct the canonical Discard Cap definition."""
    urn = discard_urn()
    cap = Cap.with_description(
        urn,
        "Discard",
        ["discard"],
        "The terminal morphism. Consumes input and produces void output.",
    )
    cap.add_arg(CapArg(
        media_urn="media:",
        name="input",
        required=True,
        sources=[StdinSource("media:")],
    ))
    # Its `out=` is void: it declares no output (RULE21).
    return cap


def adapter_selection_cap() -> Cap:
    """Construct the canonical Adapter Selection Cap definition.

    It takes any file content (`media:`) and answers a JSON record whose
    `media_urns` lists the media URNs the cartridge claims the file is, at
    least one. The output is optional: a cartridge with nothing to claim
    gives no answer, and the request ends with an empty END. The runtime
    serves the cap with this definition whether or not a cartridge's
    manifest declares it.
    """
    urn = adapter_selection_urn()
    cap = Cap.with_description(
        urn,
        "Adapter Selection",
        ["adapter-selection"],
        "Content inspection adapter. Inspects file content and answers the media URNs it claims "
        "the file is; with no claim it gives no answer, and its output does not fire.",
    )
    cap.add_arg(CapArg(
        media_urn="media:",
        name="input",
        required=True,
        sources=[StdinSource("media:")],
    ))
    output = CapOutput(
        MEDIA_ADAPTER_SELECTION,
        "output",
        "JSON object whose media_urns array names the kinds the file is claimed as, at least one; "
        "absent when the cartridge claims nothing",
    )
    output.optional = True
    cap.add_output(output)
    return cap


_MEDIA_URN_FOR_TYPE = {
    "string": MEDIA_STRING,
    "integer": MEDIA_INTEGER,
    "number": MEDIA_NUMBER,
    "boolean": MEDIA_BOOLEAN,
    "object": MEDIA_OBJECT,
    # What a coercion to an object gives: a JSON object, not any record.
    "json-object": MEDIA_JSON_RECORD,
    "string-list": MEDIA_STRING_LIST,
    "integer-list": MEDIA_INTEGER_LIST,
    "number-list": MEDIA_NUMBER_LIST,
    "boolean-list": MEDIA_BOOLEAN_LIST,
    "object-list": MEDIA_OBJECT_LIST,
}


def media_urn_for_type(type_name: str) -> str:
    """Map a type name to its media URN constant.

    Raises ValueError if type_name is unknown.
    """
    result = _MEDIA_URN_FOR_TYPE.get(type_name)
    if result is None:
        valid = ", ".join(sorted(_MEDIA_URN_FOR_TYPE.keys()))
        raise ValueError(f"Unknown media type: {type_name}. Valid types are: {valid}")
    return result


def coercion_urn(source_type: str, target_type: str) -> CapUrn:
    """Build a generic coercion URN given source and target types.

    Raises ValueError if source_type or target_type is not a known media type.
    """
    in_spec = media_urn_for_type(source_type)
    out_spec = media_urn_for_type(target_type)
    return (
        CapUrnBuilder()
        .marker("coerce")
        .in_spec(in_spec)
        .out_spec(out_spec)
        .build()
    )


def all_coercion_paths() -> List[Tuple[str, str]]:
    """Get list of all valid coercion paths.

    Returns (source_type, target_type) pairs for all supported coercions.
    """
    return [
        # To string (from all textable types)
        ("integer", "string"),
        ("number", "string"),
        ("boolean", "string"),
        ("object", "string"),
        ("string-list", "string"),
        ("integer-list", "string"),
        ("number-list", "string"),
        ("boolean-list", "string"),
        ("object-list", "string"),
        # To integer
        ("string", "integer"),
        ("number", "integer"),
        ("boolean", "integer"),
        # To number
        ("string", "number"),
        ("integer", "number"),
        ("boolean", "number"),
        # To boolean (strict spellings — see the reference
        # datacartridge coerce_to_boolean for the accepted set)
        ("string", "boolean"),
        ("integer", "boolean"),
        ("number", "boolean"),
        # To a JSON object (wrap in object)
        ("string", "json-object"),
        ("integer", "json-object"),
        ("number", "json-object"),
        ("boolean", "json-object"),
    ]


# =============================================================================
# URN BUILDER FUNCTIONS
# =============================================================================
# These are the SINGLE SOURCE OF TRUTH for URN construction.


# -----------------------------------------------------------------------------
# LLM URN BUILDERS
# -----------------------------------------------------------------------------


def llm_generate_text_urn() -> str:
    """Build URN for LLM text generation capability: prose in, a `.txt` of
    prose out."""
    return (
        CapUrnBuilder()
        .marker("generate-text")
        .marker("llm")
        .marker("ml-model")
        .in_spec(MEDIA_PLAIN_TEXT)
        .out_spec(MEDIA_TXT)
        .build()
        .to_string()
    )


# -----------------------------------------------------------------------------
# EMBEDDING URN BUILDERS
# -----------------------------------------------------------------------------


def embeddings_dimensions_urn() -> CapUrn:
    """Build URN for embeddings-dimensions capability"""
    return (
        CapUrnBuilder()
        .marker("embeddings-dimensions")
        .in_spec(MEDIA_MODEL_SPEC)
        .out_spec(MEDIA_MODEL_DIM)
        .build()
    )


def embeddings_generation_urn() -> CapUrn:
    """Build URN for text embeddings-generation capability"""
    return (
        CapUrnBuilder()
        .marker("generate-embeddings")
        .in_spec(MEDIA_PLAIN_TEXT)
        .out_spec(MEDIA_EMBEDDING_VECTOR)
        .build()
    )


def image_embeddings_generation_urn() -> CapUrn:
    """Build URN for image embeddings-generation capability"""
    return (
        CapUrnBuilder()
        .marker("generate-image-embeddings")
        .marker("ml-model")
        .marker("candle")
        .in_spec(MEDIA_PNG)
        .out_spec(MEDIA_EMBEDDING_VECTOR)
        .build()
    )


# -----------------------------------------------------------------------------
# MODEL MANAGEMENT URN BUILDERS
# -----------------------------------------------------------------------------


def model_download_urn() -> CapUrn:
    """Build URN for model-download capability"""
    return (
        CapUrnBuilder()
        .marker("download-model")
        .in_spec(MEDIA_MODEL_SPEC)
        .out_spec(MEDIA_DOWNLOAD_OUTPUT)
        .build()
    )


def model_list_urn() -> CapUrn:
    """Build URN for model-list capability"""
    return (
        CapUrnBuilder()
        .marker("list-models")
        .in_spec(MEDIA_MODEL_REPO)
        .out_spec(MEDIA_LIST_OUTPUT)
        .build()
    )


def model_status_urn() -> CapUrn:
    """Build URN for model-status capability"""
    return (
        CapUrnBuilder()
        .marker("model-status")
        .in_spec(MEDIA_MODEL_SPEC)
        .out_spec(MEDIA_STATUS_OUTPUT)
        .build()
    )


def model_contents_urn() -> CapUrn:
    """Build URN for model-contents capability"""
    return (
        CapUrnBuilder()
        .marker("model-contents")
        .in_spec(MEDIA_MODEL_SPEC)
        .out_spec(MEDIA_CONTENTS_OUTPUT)
        .build()
    )


def model_availability_urn() -> CapUrn:
    """Build URN for model-availability capability"""
    return (
        CapUrnBuilder()
        .marker("model-availability")
        .in_spec(MEDIA_MODEL_SPEC)
        .out_spec(MEDIA_AVAILABILITY_OUTPUT)
        .build()
    )


def model_path_urn() -> CapUrn:
    """Build URN for model-path capability"""
    return (
        CapUrnBuilder()
        .marker("model-path")
        .in_spec(MEDIA_MODEL_SPEC)
        .out_spec(MEDIA_PATH_OUTPUT)
        .build()
    )


# -----------------------------------------------------------------------------
# DOCUMENT PROCESSING URN BUILDERS
# -----------------------------------------------------------------------------


def render_page_image_urn(input_media: str) -> str:
    """Build URN for render-page-image capability.

    input_media is the media URN for the input type (e.g., MEDIA_PDF).
    """
    return (
        CapUrnBuilder()
        .marker("render-page-image")
        .in_spec(input_media)
        .out_spec(MEDIA_PNG)
        .build()
        .to_string()
    )


def disbind_urn(input_media: str = MEDIA_IDENTITY) -> CapUrn:
    """Build URN for disbind capability.

    input_media is the media URN for the input type (e.g., MEDIA_PDF, MEDIA_TXT).
    """
    return (
        CapUrnBuilder()
        .marker("disbind")
        .in_spec(input_media)
        .out_spec(MEDIA_TEXTABLE_PAGE)
        .build()
    )


# -----------------------------------------------------------------------------
# FORMAT CONVERSION URN BUILDERS
# -----------------------------------------------------------------------------


def format_conversion_urn(path: "FormatConversionPath") -> str:
    """Build the URN of a format conversion: its published cap's URN. Every
    format conversion carries the ``convert-format`` marker, and the one its
    path names."""
    builder = CapUrnBuilder().marker("convert-format")
    if path.marker is not None:
        builder = builder.marker(path.marker)
    return builder.in_spec(path.in_media).out_spec(path.out_media).effect(path.effect).build().to_string()


# What converting to YAML gives: YAML content, not a file.
MEDIA_YAML_CONTENT = "media:enc=utf8;fmt=yaml;!ext"
# What converting to JSON gives: JSON content, not a file.
MEDIA_JSON_CONTENT = "media:enc=utf8;fmt=json;!ext"


@dataclass
class FormatConversionPath:
    """A format conversion path with authoritative title and description.

    ``effect`` is ``CapEffect.PATCH`` for a conversion that keeps the shape
    it is given (JSON <-> YAML: a list stays a list, a record a record), and
    ``CapEffect.DECLARED`` for one whose output names what it gives.
    ``marker`` is the marker its published cap carries beside
    ``convert-format``, naming the conversion (``json-to-yaml``,
    ``yaml-to-json``), or ``None`` when the cap has only ``convert-format``."""
    in_media: str
    out_media: str
    effect: CapEffect
    marker: Optional[str]
    title: str
    description: str


def all_format_conversion_paths() -> List[FormatConversionPath]:
    """All valid format conversion paths between JSON, YAML, CSV, and textable lists."""
    return [
        # JSON <-> YAML: one patch each way, keeping whatever shape it is given
        FormatConversionPath(MEDIA_JSON_VALUE, MEDIA_YAML_CONTENT, CapEffect.PATCH, "json-to-yaml",
            "Convert JSON to YAML", "Re-serialize any JSON value as YAML, keeping its shape"),
        FormatConversionPath(MEDIA_YAML_VALUE, MEDIA_JSON_CONTENT, CapEffect.PATCH, "yaml-to-json",
            "Convert YAML to JSON", "Re-serialize any YAML value as JSON, keeping its shape"),
        # JSON list of records <-> CSV
        FormatConversionPath(MEDIA_JSON_LIST_RECORD, MEDIA_CSV, CapEffect.DECLARED, None,
            "Convert JSON Array of Objects to CSV", "Convert a JSON array of objects to CSV format"),
        FormatConversionPath(MEDIA_CSV, MEDIA_JSON_LIST_RECORD, CapEffect.DECLARED, None,
            "Convert CSV to JSON Array of Objects", "Convert CSV data to a JSON array of objects"),
        # YAML list of records <-> CSV
        FormatConversionPath(MEDIA_YAML_LIST_RECORD, MEDIA_CSV, CapEffect.DECLARED, None,
            "Convert YAML List of Mappings to CSV", "Convert a YAML list of mappings to CSV format"),
        FormatConversionPath(MEDIA_CSV, MEDIA_YAML_LIST_RECORD, CapEffect.DECLARED, None,
            "Convert CSV to YAML List of Mappings", "Convert CSV data to a YAML list of mappings"),
        # Textable list <-> JSON list
        FormatConversionPath(MEDIA_STRING_LIST, MEDIA_JSON_LIST, CapEffect.DECLARED, None,
            "Convert Text List to JSON Array", "Convert a list of textable values to a JSON array"),
        FormatConversionPath(MEDIA_JSON_LIST, MEDIA_STRING_LIST, CapEffect.DECLARED, None,
            "Convert JSON Array to Text List", "Convert a JSON array to a list of textable values"),
        # Textable list <-> YAML list
        FormatConversionPath(MEDIA_STRING_LIST, MEDIA_YAML_LIST, CapEffect.DECLARED, None,
            "Convert Text List to YAML Sequence", "Convert a list of textable values to a YAML sequence"),
        FormatConversionPath(MEDIA_YAML_LIST, MEDIA_STRING_LIST, CapEffect.DECLARED, None,
            "Convert YAML Sequence to Text List", "Convert a YAML sequence to a list of textable values"),
        # Textable list <-> CSV
        FormatConversionPath(MEDIA_STRING_LIST, MEDIA_CSV, CapEffect.DECLARED, None,
            "Convert Text List to CSV", "Convert a list of textable values to CSV format"),
        FormatConversionPath(MEDIA_CSV, MEDIA_STRING_LIST, CapEffect.DECLARED, None,
            "Convert CSV to Text List", "Convert CSV data to a list of textable values"),
    ]


# -----------------------------------------------------------------------------
# TEXT PROCESSING URN BUILDERS
# -----------------------------------------------------------------------------


def generate_json_urn(lang_code: str) -> CapUrn:
    """Build URN for generate-json capability.

    Takes text content as its data-flow input and a caller-supplied JSON
    Schema (via ``--schema``), runs schema-constrained LLM generation, and
    returns a JSON object guaranteed to validate against the schema. See
    ``capfab/src/caps/generate-json-en.toml`` for the full contract.
    """
    return (
        CapUrnBuilder()
        .marker("generate-json")
        .tag("language", lang_code)
        .marker("constrained")
        .in_spec(MEDIA_PLAIN_TEXT)
        .out_spec(MEDIA_JSON)
        .build()
    )


def same_urn(lang_code: str) -> CapUrn:
    """Build URN for the `same` semantic-equivalence capability
    (docs/semantic-primitives.md)."""
    return (
        CapUrnBuilder()
        .marker("same")
        .tag("language", lang_code)
        .marker("constrained")
        .in_spec(MEDIA_PLAIN_TEXT)
        .out_spec("media:enc=utf8;fmt=json;record;semantic-judgment")
        .build()
    )


def _semantic_judgment_urn(marker: str, lang_code: str) -> CapUrn:
    """Shared shape of the semantic-primitive judgment cap URNs
    (docs/semantic-primitives.md)."""
    return (
        CapUrnBuilder()
        .marker(marker)
        .tag("language", lang_code)
        .marker("constrained")
        .in_spec(MEDIA_PLAIN_TEXT)
        .out_spec("media:enc=utf8;fmt=json;record;semantic-judgment")
        .build()
    )


def classify_urn(lang_code: str) -> CapUrn:
    """Build URN for the `classify` closed-set labeling capability."""
    return _semantic_judgment_urn("classify", lang_code)


def score_urn(lang_code: str) -> CapUrn:
    """Build URN for the `score` rubric-scoring capability."""
    return _semantic_judgment_urn("score", lang_code)


def verify_urn(lang_code: str) -> CapUrn:
    """Build URN for the `verify` requirements-check capability."""
    return _semantic_judgment_urn("verify", lang_code)


def route_urn(lang_code: str) -> CapUrn:
    """Build URN for the `route` dispatch-judgment capability."""
    return _semantic_judgment_urn("route", lang_code)


def normalize_urn(lang_code: str) -> CapUrn:
    """Build URN for the `normalize` entity-canonicalization capability."""
    return _semantic_judgment_urn("normalize", lang_code)


def extract_urn(lang_code: str) -> CapUrn:
    """Build URN for the `extract` schema-guided extraction capability."""
    return _semantic_judgment_urn("extract", lang_code)


def ask_urn(lang_code: str) -> CapUrn:
    """Build URN for the `ask` grounded question-answering capability."""
    return _semantic_judgment_urn("ask", lang_code)


def explain_urn(lang_code: str) -> CapUrn:
    """Build URN for the `explain` opaque-data root-cause capability."""
    return _semantic_judgment_urn("explain", lang_code)


def summarize_urn(lang_code: str) -> CapUrn:
    """Build URN for the `summarize` purpose-driven compression capability
    (its output is prose, the summary itself, not a judgment record)."""
    return (
        CapUrnBuilder()
        .marker("summarize")
        .tag("language", lang_code)
        .marker("constrained")
        .in_spec(MEDIA_PLAIN_TEXT)
        .out_spec(MEDIA_TXT)
        .build()
    )


def make_decision_urn(lang_code: str) -> CapUrn:
    """Build URN for make-decision capability"""
    return (
        CapUrnBuilder()
        .marker("make-decision")
        .tag("language", lang_code)
        .marker("constrained")
        .in_spec(MEDIA_PLAIN_TEXT)
        .out_spec(MEDIA_DECISION)
        .build()
    )


def make_multiple_decisions_urn(lang_code: str) -> CapUrn:
    """Build URN for make-multiple-decisions capability"""
    return (
        CapUrnBuilder()
        .marker("make-multiple-decisions")
        .tag("language", lang_code)
        .marker("constrained")
        .in_spec(MEDIA_PLAIN_TEXT)
        .out_spec(MEDIA_DECISION)
        .build()
    )


# =============================================================================
# REGISTRY LOOKUP FUNCTIONS
# =============================================================================

# -----------------------------------------------------------------------------
# FORMAT CONVERSION CAPABILITIES
# -----------------------------------------------------------------------------


async def format_conversion_cap(registry, path: FormatConversionPath) -> Cap:
    """Get a single format conversion cap from the registry.

    Args:
        registry: FabricRegistry instance
        path: The format conversion path

    Returns:
        The Cap for this format conversion

    Raises:
        FabricRegistryError: If the cap is not found
    """
    urn = format_conversion_urn(path)
    return await registry.get_cap(urn)


async def all_format_conversion_caps(registry) -> List[Tuple[str, str, Cap]]:
    """Get all format conversion caps from the registry.

    Returns a list of (in_media, out_media, Cap) tuples.
    Fails if any conversion cap is missing from the registry.

    Args:
        registry: FabricRegistry instance

    Returns:
        List of (in_media, out_media, Cap) tuples

    Raises:
        FabricRegistryError: If any conversion cap is missing
    """
    caps = []
    for path in all_format_conversion_paths():
        cap = await format_conversion_cap(registry, path)
        caps.append((path.in_media, path.out_media, cap))
    return caps


# =============================================================================
# FABRIC REGISTRY LOOKUP CAP BUILDERS
# =============================================================================


def lookup_cap_fabric_cap() -> Cap:
    """Build the Cap definition for cap:lookup-cap;fabric (implemented by fetchcartridge).

    Resolves a canonical cap URN to its full flattened cap definition.
    The optional --defver flag carries the per-definition version under the
    caller's manifest snapshot, 1 or greater; absent means the lookup cartridge
    resolves it under its own pinned fabric manifest.
    """
    urn = CapUrn.from_string(CAP_LOOKUP_CAP_FABRIC)
    cap = Cap.with_description(
        urn,
        "Lookup Cap (Fabric)",
        ["lookup-cap-fabric"],
        "Resolve a canonical cap URN to its full flattened cap definition via the fabric registry.",
    )
    cap.add_arg(CapArg(
        media_urn=MEDIA_CAP_URN,
        name="input",
        required=True,
        sources=[StdinSource(MEDIA_CAP_URN)],
        arg_description="Canonical cap URN to look up.",
    ))
    cap.add_arg(CapArg(
        media_urn=MEDIA_FABRIC_DEFVER,
        name="defver",
        required=False,
        sources=[CliFlagSource("--defver")],
        arg_description="Per-definition version under the caller's manifest snapshot, 1 or greater. Absent ⇒ resolved under the fabric manifest the lookup cartridge is pinned to; a URN that manifest does not list is not found.",
    ))
    cap.add_output(CapOutput(MEDIA_CAP_DEFINITION, "output", "Full flattened cap definition"))
    return cap


def lookup_media_def_fabric_cap() -> Cap:
    """Build the Cap definition for cap:lookup-media-def;fabric (implemented by fetchcartridge).

    Resolves a canonical media URN to its full flattened media definition.
    The optional --defver flag carries the per-definition version under the
    caller's manifest snapshot, 1 or greater; absent means the lookup cartridge
    resolves it under its own pinned fabric manifest.
    """
    urn = CapUrn.from_string(CAP_LOOKUP_MEDIA_DEF_FABRIC)
    cap = Cap.with_description(
        urn,
        "Lookup Media Definition (Fabric)",
        ["lookup-media-def-fabric"],
        "Resolve a canonical media URN to its full flattened media definition via the fabric registry.",
    )
    cap.add_arg(CapArg(
        media_urn=MEDIA_MEDIA_URN,
        name="input",
        required=True,
        sources=[StdinSource(MEDIA_MEDIA_URN)],
        arg_description="Canonical media URN to look up.",
    ))
    cap.add_arg(CapArg(
        media_urn=MEDIA_FABRIC_DEFVER,
        name="defver",
        required=False,
        sources=[CliFlagSource("--defver")],
        arg_description="Per-definition version under the caller's manifest snapshot, 1 or greater. Absent ⇒ resolved under the fabric manifest the lookup cartridge is pinned to; a URN that manifest does not list is not found.",
    ))
    cap.add_output(CapOutput(MEDIA_MEDIA_DEFINITION, "output", "Full flattened media definition"))
    return cap
