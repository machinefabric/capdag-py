"""Tests for MediaUrn - mirroring capdag Rust tests

Tests use // TEST###: comments matching the Rust implementation for cross-tracking.
"""

import pytest
from tagged_urn import exact
from capdag import (
    MediaUrn,
    MediaUrnError,
    MEDIA_VOID,
    MEDIA_STRING,
    MEDIA_PLAIN_TEXT,
    MEDIA_TXT,
    MEDIA_MD,
    MEDIA_RST,
    MEDIA_LOG,
    MEDIA_HTML,
    MEDIA_YAML,
    MEDIA_CSV,
    MEDIA_JSON_LIST,
    MEDIA_TEXTABLE_PAGE,
    MEDIA_INTEGER,
    MEDIA_NUMBER,
    MEDIA_BOOLEAN,
    MEDIA_OBJECT,
    MEDIA_IDENTITY,
    MEDIA_PNG,
    MEDIA_IMAGE,
    MEDIA_DOCUMENT,
    MEDIA_JSON,
    MEDIA_PDF,
    MEDIA_AVAILABILITY_OUTPUT,
    MEDIA_PATH_OUTPUT,
    MEDIA_STRING_LIST,
    MEDIA_INTEGER_LIST,
    MEDIA_NUMBER_LIST,
    MEDIA_BOOLEAN_LIST,
    MEDIA_AUDIO,
    MEDIA_VIDEO,
    MEDIA_WAV,
    MEDIA_FILE_PATH,
    MEDIA_DECISION,
    file_media_urn_for_ext,
    text_media_urn_for_ext,
    image_media_urn_for_ext,
    audio_media_urn_for_ext,
)


# TEST60: Test wrong prefix fails with InvalidPrefix error showing expected and actual prefix
def test_060_wrong_prefix_fails():
    with pytest.raises(MediaUrnError, match="Invalid prefix"):
        MediaUrn.from_string("cap:string")


# TEST061: REMOVED — the binary/text distinction no longer exists in the
# vocabulary (is_binary() was deleted from MediaUrn; everything is bytes).
# Encoding is now expressed by the orthogonal `enc=` tag, exercised by
# test_067 below. No replacement assertion is meaningful here.


# TEST62: Test is_record returns true when record marker tag is present indicating key-value structure
def test_062_is_record():
    obj_urn = MediaUrn.from_string(MEDIA_OBJECT)
    assert obj_urn.is_record()

    # JSON is also a record
    json_urn = MediaUrn.from_string(MEDIA_JSON)
    assert json_urn.is_record()

    # String is not a record
    string_urn = MediaUrn.from_string(MEDIA_STRING)
    assert not string_urn.is_record()


# TEST63: Test is_scalar returns true when list marker tag is absent (scalar is default)
def test_063_is_scalar():
    assert MediaUrn.from_string(MEDIA_STRING).is_scalar()
    assert MediaUrn.from_string(MEDIA_INTEGER).is_scalar()
    assert MediaUrn.from_string(MEDIA_NUMBER).is_scalar()
    assert MediaUrn.from_string(MEDIA_BOOLEAN).is_scalar()
    assert MediaUrn.from_string(MEDIA_OBJECT).is_scalar()
    assert MediaUrn.from_string("media:enc=utf8").is_scalar()
    assert not MediaUrn.from_string(MEDIA_STRING_LIST).is_scalar()


# TEST64: Test is_list returns true when list marker tag is present indicating ordered collection
def test_064_is_list():
    list_urn = MediaUrn.from_string(MEDIA_STRING_LIST)
    assert list_urn.is_list()

    int_list_urn = MediaUrn.from_string(MEDIA_INTEGER_LIST)
    assert int_list_urn.is_list()

    # Scalar is not a list
    scalar_urn = MediaUrn.from_string(MEDIA_STRING)
    assert not scalar_urn.is_list()


# TEST65: Test is_opaque returns true when record marker is absent (opaque is default)
def test_065_is_opaque():
    assert MediaUrn.from_string(MEDIA_STRING).is_opaque()
    assert MediaUrn.from_string(MEDIA_STRING_LIST).is_opaque()
    assert MediaUrn.from_string(MEDIA_PDF).is_opaque()
    assert MediaUrn.from_string("media:enc=utf8").is_opaque()
    assert not MediaUrn.from_string(MEDIA_OBJECT).is_opaque()
    assert not MediaUrn.from_string(MEDIA_JSON).is_opaque()
    assert not MediaUrn.from_string("media:list;record").is_opaque()


# TEST66: Test is_json returns true only when json marker tag is present for JSON representation
def test_066_is_json():
    json_urn = MediaUrn.from_string(MEDIA_JSON)
    assert json_urn.is_json()

    # Object is not necessarily JSON (could be other map formats)
    obj_urn = MediaUrn.from_string(MEDIA_OBJECT)
    assert not obj_urn.is_json()


# TEST67: A media is characters iff it declares an encoding (`enc=`). Every textual value carries it — free text and the textual serializations alike (a JSON record is UTF-8) — while a boolean, a number, an image and the top type do not. What a text is for is `text`'s to say (TEST1973), never enc's.
def test_067_is_text():
    # Has enc= → characters
    assert MediaUrn.from_string(MEDIA_STRING).get_tag("enc") is not None  # media:enc=utf8
    assert MediaUrn.from_string(MEDIA_JSON).exact_value("enc") == "utf8"  # a JSON record is UTF-8
    # No enc= → not characters
    assert MediaUrn.from_string(MEDIA_BOOLEAN).get_tag("enc") is None  # media:bool — its own kind
    assert MediaUrn.from_string(MEDIA_INTEGER).get_tag("enc") is None  # media:integer;numeric
    assert MediaUrn.from_string(MEDIA_IDENTITY).get_tag("enc") is None  # media:
    assert MediaUrn.from_string(MEDIA_PNG).get_tag("enc") is None  # media:ext=png;image
    assert MediaUrn.from_string(MEDIA_OBJECT).get_tag("enc") is None  # media:record


# TEST68: is_void is true only for the void marker: media:void; not media:!void (must not be void), media:?void (unconstrained), a URN with no void tag, or media:
def test_068_is_void():
    assert MediaUrn.from_string(MEDIA_VOID).is_void()

    for s in ["media:!void", "media:?void", MEDIA_STRING, "media:"]:
        assert not MediaUrn.from_string(s).is_void(), s


# TEST71: Test to_string roundtrip ensures serialization and deserialization preserve URN structure
def test_071_to_string_roundtrip():
    original = "media:application;subtype=json;v=1"
    urn = MediaUrn.from_string(original)
    serialized = urn.to_string()
    reparsed = MediaUrn.from_string(serialized)
    assert urn == reparsed


# TEST72: Test all media URN constants parse successfully as valid media URNs
def test_072_all_constants_parse():
    constants = [
        MEDIA_VOID,
        MEDIA_STRING,
        MEDIA_INTEGER,
        MEDIA_NUMBER,
        MEDIA_BOOLEAN,
        MEDIA_OBJECT,
        MEDIA_IDENTITY,
        MEDIA_PNG,
        MEDIA_JSON,
    ]
    for const in constants:
        urn = MediaUrn.from_string(const)
        assert urn is not None
        # Roundtrip should work
        reparsed = MediaUrn.from_string(urn.to_string())
        assert urn == reparsed


# TEST73: Test extension helper functions create media URNs with ext tag and correct format
def test_073_extension_helpers():
    # Bare file with extension — no enc/fmt claim
    file_ext = file_media_urn_for_ext("dat")
    file_urn = MediaUrn.from_string(file_ext)
    assert file_urn.extension() == "dat"
    assert file_urn.get_tag("enc") is None

    # Text file with extension — carries enc=utf8 + ext, and a prose type is prose besides
    text_ext = text_media_urn_for_ext("txt")
    text_urn = MediaUrn.from_string(text_ext)
    assert text_urn.extension() == "txt"
    assert text_urn.exact_value("enc") == "utf8"
    assert text_urn.exact_value("text") == "prose"
    assert text_ext == MEDIA_TXT
    html_ext = text_media_urn_for_ext("html")
    assert MediaUrn.from_string(html_ext).get_tag("text") is None  # markup, not a text
    assert html_ext == MEDIA_HTML

    # Image with extension
    img_ext = image_media_urn_for_ext("jpg")
    img_urn = MediaUrn.from_string(img_ext)
    assert img_urn.extension() == "jpg"

    # Audio with extension
    audio_ext = audio_media_urn_for_ext("mp3")
    audio_urn = MediaUrn.from_string(audio_ext)
    assert audio_urn.extension() == "mp3"


# TEST1973: Prose is UTF-8 text written to be read. Every prose file type, a document page and the kinds of prose conform to MEDIA_PLAIN_TEXT; a bare UTF-8 string, markup, serialized data and pip requirements do not. Every textual value — prose and the textual serializations alike — is a UTF-8 string and conforms to MEDIA_STRING.
def test_1973_plain_text_and_utf8_strings():
    plain = MediaUrn.from_string(MEDIA_PLAIN_TEXT)
    string = MediaUrn.from_string(MEDIA_STRING)
    for urn in (
        MEDIA_TXT,
        MEDIA_MD,
        MEDIA_RST,
        MEDIA_LOG,
        MEDIA_TEXTABLE_PAGE,
        "media:enc=utf8;text=prose;text-kind=digitized",
        "media:enc=utf8;text=prose;text-kind=image-description",
    ):
        assert MediaUrn.from_string(urn).conforms_to(plain), f"{urn} is prose"
    for urn in (
        MEDIA_STRING,
        MEDIA_HTML,
        MEDIA_JSON,
        MEDIA_YAML,
        MEDIA_CSV,
        "media:code;enc=utf8;python",
        "media:enc=utf8;ext=txt;text=pip-requirements",
    ):
        assert not MediaUrn.from_string(urn).conforms_to(plain), f"{urn} is not prose"
    for urn in (MEDIA_PLAIN_TEXT, MEDIA_TXT, MEDIA_HTML, MEDIA_JSON, MEDIA_JSON_LIST, MEDIA_YAML, MEDIA_CSV):
        assert MediaUrn.from_string(urn).conforms_to(string), f"{urn} is a UTF-8 string"
    for urn in (MEDIA_BOOLEAN, MEDIA_INTEGER, MEDIA_PNG, MEDIA_OBJECT):
        assert not MediaUrn.from_string(urn).conforms_to(string), f"{urn} is not characters"


# TEST74: Test media URN conforms_to using tagged URN semantics with specific and generic requirements
def test_074_media_urn_matching():
    # A more-specific URN must conform to a less-specific URN with the
    # same tags-minus-one. media:document;ext=pdf carries the keyed ext tag plus
    # nothing else, so it conforms to the bare-prefix media: top URN.
    pdf_listing = MediaUrn.from_string(MEDIA_PDF)
    top_requirement = MediaUrn.from_string("media:")
    assert pdf_listing.conforms_to(top_requirement)

    # A Markdown file conforms to bare UTF-8 text: it carries enc=utf8 and adds ext and text=prose.
    md_listing = MediaUrn.from_string("media:enc=utf8;ext=md;text=prose")
    md_requirement = MediaUrn.from_string("media:enc=utf8")
    assert md_listing.conforms_to(md_requirement)

    string_urn = MediaUrn.from_string(MEDIA_STRING)
    string_req = MediaUrn.from_string(MEDIA_STRING)
    assert string_urn.conforms_to(string_req)


# TEST75: Test accepts with implicit wildcards where handlers with fewer tags can handle more requests
def test_075_matching():
    handler = MediaUrn.from_string("media:string")
    request = MediaUrn.from_string("media:string")
    assert handler.accepts(request)

    general_handler = MediaUrn.from_string("media:string")
    assert general_handler.accepts(request)

    same = MediaUrn.from_string("media:string")
    assert handler.accepts(same)


# TEST76: Test specificity increases with more tags for ranking conformance
def test_076_specificity():
    # More tags = higher specificity. Use the same enc=utf8 base and add
    # markers so each URN is a strict superset of the previous — the
    # specificity must be monotonic non-decreasing as tags accrue.
    urn1 = MediaUrn.from_string("media:enc=utf8")
    urn2 = MediaUrn.from_string("media:enc=utf8;numeric")
    urn3 = MediaUrn.from_string("media:enc=utf8;list;numeric")

    s1 = urn1.specificity()
    s2 = urn2.specificity()
    s3 = urn3.specificity()

    assert s2 >= s1
    assert s3 >= s2


# TEST77: Test serde roundtrip serializes to JSON string and deserializes back correctly
def test_077_serde_roundtrip():
    original_str = "media:application;subtype=json;v=1"
    urn = MediaUrn.from_string(original_str)
    serialized = urn.to_string()
    reparsed = MediaUrn.from_string(serialized)
    assert urn == reparsed


# TEST78: conforms_to behavior between MEDIA_OBJECT and MEDIA_STRING
def test_078_object_does_not_conform_to_string():
    str_urn = MediaUrn.from_string(MEDIA_STRING)
    obj_urn = MediaUrn.from_string(MEDIA_OBJECT)

    assert str_urn.conforms_to(str_urn), "string conforms to string"
    assert obj_urn.conforms_to(obj_urn), "object conforms to object"
    assert not obj_urn.conforms_to(str_urn), \
        "MEDIA_OBJECT should NOT conform to MEDIA_STRING (missing enc)"


# TEST304: Test MEDIA_AVAILABILITY_OUTPUT constant parses as valid media URN with correct tags
def test_304_media_availability_output_constant():
    urn = MediaUrn.from_string(MEDIA_AVAILABILITY_OUTPUT)
    assert urn is not None
    assert urn.exact_value("fmt") == "json"  # a JSON record
    assert urn.exact_value("enc") == "utf8"  # a JSON record is UTF-8
    assert urn.get_tag("text") is None  # and not a text
    assert urn.is_record()


# TEST305: Test MEDIA_PATH_OUTPUT constant parses as valid media URN with correct tags
def test_305_media_path_output_constant():
    urn = MediaUrn.from_string(MEDIA_PATH_OUTPUT)
    assert urn is not None
    assert urn.exact_value("fmt") == "json"  # a JSON record
    assert urn.exact_value("enc") == "utf8"  # a JSON record is UTF-8
    assert urn.get_tag("text") is None  # and not a text
    assert urn.is_record()


# TEST306: Test MEDIA_AVAILABILITY_OUTPUT and MEDIA_PATH_OUTPUT are distinct URNs
def test_306_availability_and_path_output_distinct():
    avail_urn = MediaUrn.from_string(MEDIA_AVAILABILITY_OUTPUT)
    path_urn = MediaUrn.from_string(MEDIA_PATH_OUTPUT)
    assert avail_urn != path_urn
    assert avail_urn.to_string() != path_urn.to_string()


# TEST546: is_image returns true only when image marker tag is present; a format conforms to its own medium and to no other
def test_546_is_image():
    assert MediaUrn.from_string(MEDIA_PNG).is_image()
    assert MediaUrn.from_string("media:ext=jpg;image").is_image()
    # Non-image types
    assert not MediaUrn.from_string(MEDIA_PDF).is_image()
    assert not MediaUrn.from_string(MEDIA_STRING).is_image()
    assert not MediaUrn.from_string(MEDIA_AUDIO).is_image()
    assert not MediaUrn.from_string(MEDIA_VIDEO).is_image()

    # The medium itself, and what its formats are to it.
    image = MediaUrn.from_string(MEDIA_IMAGE)
    document = MediaUrn.from_string(MEDIA_DOCUMENT)
    png = MediaUrn.from_string(MEDIA_PNG)
    pdf = MediaUrn.from_string(MEDIA_PDF)
    assert image.is_image()
    assert not document.is_image()
    assert png.conforms_to(image)
    assert pdf.conforms_to(document)
    assert not png.conforms_to(document)
    assert not pdf.conforms_to(image)
    # The medium is wider than any one format of it.
    assert not image.conforms_to(png)


# TEST547: is_audio returns true only when audio marker tag is present
def test_547_is_audio():
    assert MediaUrn.from_string(MEDIA_AUDIO).is_audio()
    assert MediaUrn.from_string(MEDIA_WAV).is_audio()
    assert MediaUrn.from_string("media:audio;ext=mp3").is_audio()
    # Non-audio types
    assert not MediaUrn.from_string(MEDIA_VIDEO).is_audio()
    assert not MediaUrn.from_string(MEDIA_PNG).is_audio()
    assert not MediaUrn.from_string(MEDIA_STRING).is_audio()


# TEST548: is_video returns true only when video marker tag is present
def test_548_is_video():
    assert MediaUrn.from_string(MEDIA_VIDEO).is_video()
    assert MediaUrn.from_string("media:ext=mp4;video").is_video()
    # Non-video types
    assert not MediaUrn.from_string(MEDIA_AUDIO).is_video()
    assert not MediaUrn.from_string(MEDIA_PNG).is_video()
    assert not MediaUrn.from_string(MEDIA_STRING).is_video()


# TEST549: is_numeric returns true only when numeric marker tag is present
def test_549_is_numeric():
    assert MediaUrn.from_string(MEDIA_INTEGER).is_numeric()
    assert MediaUrn.from_string(MEDIA_NUMBER).is_numeric()
    assert MediaUrn.from_string(MEDIA_INTEGER_LIST).is_numeric()
    assert MediaUrn.from_string(MEDIA_NUMBER_LIST).is_numeric()
    # Non-numeric types
    assert not MediaUrn.from_string(MEDIA_STRING).is_numeric()
    assert not MediaUrn.from_string(MEDIA_BOOLEAN).is_numeric()
    assert not MediaUrn.from_string(MEDIA_IDENTITY).is_numeric()


# TEST550: is_bool returns true only when bool marker tag is present
def test_550_is_bool():
    assert MediaUrn.from_string(MEDIA_BOOLEAN).is_bool()
    assert MediaUrn.from_string(MEDIA_BOOLEAN_LIST).is_bool()
    # MEDIA_DECISION is now a JSON record, not bool
    assert not MediaUrn.from_string(MEDIA_DECISION).is_bool()
    # Non-bool types
    assert not MediaUrn.from_string(MEDIA_STRING).is_bool()
    assert not MediaUrn.from_string(MEDIA_INTEGER).is_bool()
    assert not MediaUrn.from_string(MEDIA_IDENTITY).is_bool()


# TEST551: is_file_path returns true for the single file-path media URN, false for everything else. There is no "array" variant — cardinality is carried by is_sequence on the wire, not by URN tags.
def test_551_is_file_path():
    assert MediaUrn.from_string(MEDIA_FILE_PATH).is_file_path()
    assert not MediaUrn.from_string(MEDIA_STRING).is_file_path()
    assert not MediaUrn.from_string(MEDIA_IDENTITY).is_file_path()


# TEST553: is_live_feed returns true for every URN carrying the `live`
# marker tag (the reference-media family the runtime resolves via
# providers), false for everything else — including content URNs a feed
# delivers.
def test_553_is_live_feed():
    assert MediaUrn.from_string("media:live").is_live_feed()
    assert MediaUrn.from_string("media:live;synthetic").is_live_feed()
    assert MediaUrn.from_string("media:audio;live;microphone").is_live_feed()
    assert not MediaUrn.from_string(MEDIA_STRING).is_live_feed()
    assert not MediaUrn.from_string(MEDIA_FILE_PATH).is_live_feed()
    assert not MediaUrn.from_string("media:audio;pcm").is_live_feed()


# TEST555: with_tag adds a tag and without_tag removes it
def test_555_with_tag_and_without_tag():
    urn = MediaUrn.from_string("media:string")
    with_ext = urn.with_tag("ext", exact("pdf"))
    assert with_ext.extension() == "pdf"
    # Original unchanged
    assert urn.extension() is None

    # Remove the tag
    without_ext = with_ext.without_tag("ext")
    assert without_ext.extension() is None
    # Removing non-existent tag is a no-op
    same = urn.without_tag("nonexistent")
    assert same == urn


# TEST556: image_media_urn_for_ext creates valid image media URN
def test_556_image_media_urn_for_ext():
    jpg_urn_str = image_media_urn_for_ext("jpg")
    parsed = MediaUrn.from_string(jpg_urn_str)
    assert parsed.is_image(), "image helper must set image tag"
    assert parsed.get_tag("enc") is None, "image helper must produce a non-text URN (no enc)"
    assert parsed.extension() == "jpg"


# TEST557: audio_media_urn_for_ext creates valid audio media URN
def test_557_audio_media_urn_for_ext():
    mp3_urn_str = audio_media_urn_for_ext("mp3")
    parsed = MediaUrn.from_string(mp3_urn_str)
    assert parsed.is_audio(), "audio helper must set audio tag"
    assert parsed.get_tag("enc") is None, "audio helper must produce a non-text URN (no enc)"
    assert parsed.extension() == "mp3"


# TEST558: predicates are consistent with constants — every constant triggers exactly the expected predicates
def test_558_predicate_constant_consistency():
    # MEDIA_INTEGER is numeric, scalar, NOT encoded(text)/bool/image/list.
    # Integers are pure numbers — no enc= tag (encoding is orthogonal).
    int_urn = MediaUrn.from_string(MEDIA_INTEGER)
    assert int_urn.is_numeric()
    assert int_urn.get_tag("enc") is None
    assert int_urn.is_scalar()
    assert not int_urn.is_bool()
    assert not int_urn.is_image()
    assert not int_urn.is_list()

    # MEDIA_BOOLEAN is bool, its own kind (not text), scalar, NOT numeric
    bool_urn = MediaUrn.from_string(MEDIA_BOOLEAN)
    assert bool_urn.is_bool()
    assert bool_urn.get_tag("enc") is None
    assert bool_urn.is_scalar()
    assert not bool_urn.is_numeric()

    # MEDIA_JSON is json, record, scalar (single object), NOT list.
    # JSON is characters, so it carries enc=utf8; fmt=json says how they are structured.
    json_urn = MediaUrn.from_string(MEDIA_JSON)
    assert json_urn.is_json()
    assert json_urn.exact_value("enc") == "utf8"
    assert json_urn.is_record()
    assert json_urn.is_scalar()  # JSON object is a single value (scalar cardinality)
    assert not json_urn.is_list()

    # MEDIA_VOID is void, NOT anything else
    void_urn = MediaUrn.from_string(MEDIA_VOID)
    assert void_urn.is_void()
    assert void_urn.get_tag("enc") is None
    assert not void_urn.is_numeric()


# TEST852: LUB of identical URNs returns the same URN
def test_852_lub_identical():
    pdf = MediaUrn.from_string("media:document;ext=pdf")
    lub = MediaUrn.least_upper_bound([pdf, pdf])
    assert lub.is_equivalent(pdf)


# TEST853: LUB keeps a shared key with differing values as the set of them:
# both inputs HAVE an ext (pdf vs png), so the bound is media:ext=pdf|png,
# which generic caps like in="media:ext" accept — not the trivial media:. The
# image marker is only on one side, so it is dropped.
def test_853_lub_shared_key_keeps_the_values():
    pdf = MediaUrn.from_string("media:document;ext=pdf")
    png = MediaUrn.from_string("media:ext=png;image")
    lub = MediaUrn.least_upper_bound([pdf, png])
    assert lub.to_string() == "media:ext=pdf|png"
    assert lub.conforms_to(MediaUrn.from_string("media:ext"))
    assert pdf.conforms_to(lub)
    assert png.conforms_to(lub)


# TEST854: LUB keeps common tags, drops differing ones. Both inputs are UTF-8
# text (shared enc=utf8) but differ in structure (list vs record).
def test_854_lub_partial_overlap():
    text_list = MediaUrn.from_string("media:enc=utf8;list")
    text_record = MediaUrn.from_string("media:enc=utf8;record")
    lub = MediaUrn.least_upper_bound([text_list, text_record])
    expected = MediaUrn.from_string("media:enc=utf8")
    assert lub.is_equivalent(expected), \
        f"LUB should be media:enc=utf8 but got {lub.to_string()}"


# TEST855: LUB of list and non-list drops list tag
def test_855_lub_list_vs_scalar():
    json_list = MediaUrn.from_string("media:enc=utf8;fmt=json;list")
    json_scalar = MediaUrn.from_string("media:enc=utf8;fmt=json")
    lub = MediaUrn.least_upper_bound([json_list, json_scalar])
    expected = MediaUrn.from_string("media:enc=utf8;fmt=json")
    assert lub.is_equivalent(expected), \
        f"LUB should drop list tag, got {lub.to_string()}"


# TEST856: LUB of empty input returns universal type
def test_856_lub_empty():
    lub = MediaUrn.least_upper_bound([])
    universal = MediaUrn.from_string("media:")
    assert lub.is_equivalent(universal)


# TEST857: LUB of single input returns that input
def test_857_lub_single():
    pdf = MediaUrn.from_string("media:document;ext=pdf")
    lub = MediaUrn.least_upper_bound([pdf])
    assert lub.is_equivalent(pdf)


# TEST858: LUB with three+ inputs narrows correctly
def test_858_lub_three_inputs():
    a = MediaUrn.from_string("media:enc=utf8;fmt=json;list;record")
    b = MediaUrn.from_string("media:enc=utf8;fmt=csv;list;record")
    c = MediaUrn.from_string("media:enc=utf8;fmt=ndjson;list")
    lub = MediaUrn.least_upper_bound([a, b, c])
    # All three are UTF-8 lists and all three HAVE a fmt (json/csv/ndjson —
    # differing values → one of them); record is on a and b only → dropped.
    assert lub.to_string() == "media:enc=utf8;fmt=csv|json|ndjson;list"
    assert a.conforms_to(lub) and b.conforms_to(lub) and c.conforms_to(lub)


# TEST859: LUB with valued tags (non-marker) that differ keeps both values
def test_859_lub_valued_tags():
    v1 = MediaUrn.from_string("media:ext=png;image")
    v2 = MediaUrn.from_string("media:ext=jpeg;image")
    lub = MediaUrn.least_upper_bound([v1, v2])
    assert lub.to_string() == "media:ext=jpeg|png;image"


# TEST7231: a media type splits into the shapes it may have — absence apart
# from presence, each value of a set apart — and ends on the bookends those
# shapes are, read complete; one shape that is no bookend ends it on none.
def test_7231_a_media_type_splits_into_its_shapes_and_ends_on_their_bookends():
    def texts(urns):
        return sorted(u.to_string() for u in urns)

    assert texts(MediaUrn.from_string("media:enc=utf8;fmt=json;?list").splits()) == [
        "media:enc=utf8;fmt=json;!list",
        "media:enc=utf8;fmt=json;list",
    ], "absence apart from presence"
    assert texts(MediaUrn.from_string("media:ext=jpeg|png;image").splits()) == [
        "media:ext=jpeg;image",
        "media:ext=png;image",
    ], "each value of the set apart"

    saved = MediaUrn.from_string("media:enc=utf8;ext=json;fmt=json;?list;?record")
    files = [
        MediaUrn.from_string(f)
        for f in [
            "media:enc=utf8;ext=json;fmt=json",
            "media:enc=utf8;ext=json;fmt=json;list",
            "media:enc=utf8;ext=json;fmt=json;record",
            "media:enc=utf8;ext=json;fmt=json;list;record",
        ]
    ]
    ends = saved.ends_on(files)
    assert ends is not None, "every shape is one of the bookends"
    assert texts(ends) == texts(files), "one bookend for each shape"
    assert saved.ends_on(files[1:]) is None, (
        "without a file type for JSON that is neither a list nor a record, one shape is no bookend"
    )


# TEST628: Verify media URN constants all start with "media:" prefix
def test_628_media_urn_constants_format():
    assert MEDIA_STRING.startswith("media:")
    assert MEDIA_INTEGER.startswith("media:")
    assert MEDIA_OBJECT.startswith("media:")
    assert MEDIA_IDENTITY.startswith("media:")


# TEST629: Verify profile URL constants all start with capdag.com schema prefix
def test_629_profile_constants_format():
    from capdag.media.spec import PROFILE_STR, PROFILE_OBJ
    assert PROFILE_STR.startswith("https://capdag.com/schema/")
    assert PROFILE_OBJ.startswith("https://capdag.com/schema/")


# TEST1271: MEDIA_ADAPTER_SELECTION constant parses and has expected tags
def test_1271_media_adapter_selection_constant():
    from capdag.urn.media_urn import MEDIA_ADAPTER_SELECTION
    urn = MediaUrn.from_string(MEDIA_ADAPTER_SELECTION)
    assert urn.has_marker_tag("adapter-selection"), \
        f"Must have adapter-selection tag, got: {urn.to_string()}"
    assert urn.is_json(), \
        f"Must declare fmt=json, got: {urn.to_string()}"
    assert urn.has_marker_tag("record"), \
        f"Must have record tag, got: {urn.to_string()}"


# TEST1810: media:void is atomic — refinements are parse errors. Mirrored across every language port (Rust, Go, Python, Swift/ObjC, JS) under the SAME number. Any divergence is a wire-level inconsistency — the unit type's atomicity is part of the protocol's deepest layer, not a per-port detail. The bare `media:void` parses successfully; any combination with another tag (marker or key=value) MUST fail with VoidNotAtomic. This forecloses a fake taxonomy of unit values; reasons or labels for *why* void is used belong on the cap URN's non-directional tags or in cap args.
def test_1810_media_void_is_atomic():
    # Bare void: must parse successfully.
    bare = MediaUrn.from_string("media:void")
    assert bare.is_void()

    bad_inputs = [
        "media:void;text",
        "media:pdf;void",
        "media:void;audio",
        "media:void;reason=warmup",
        "media:void;heartbeat",
        "media:void;manual",
        # Order must not matter — the parser canonicalizes tags.
        "media:warmup;void",
        "media:reason=foo;void",
    ]
    for s in bad_inputs:
        with pytest.raises(MediaUrnError, match="atomic"):
            MediaUrn.from_string(s)


# TEST1811: atomicity belongs to the void marker alone. media:void;enc=utf8 is refused with VoidNotAtomic, naming enc; media:!void;enc=utf8 (must not be void) and media:?void;enc=utf8 (void left open) name void without the marker, so each parses as an ordinary media URN that is not void.
def test_1811_void_atomicity_reads_the_marker():
    with pytest.raises(MediaUrnError, match="atomic.*extra tag\\(s\\): enc\\."):
        MediaUrn.from_string("media:void;enc=utf8")

    for s in ["media:!void;enc=utf8", "media:?void;enc=utf8"]:
        urn = MediaUrn.from_string(s)
        assert not urn.is_void(), s
        assert urn.exact_value("enc") == "utf8", s


# TEST1812: every marker predicate reads its marker, never the key's presence. For each marker x, the predicate is true for media:x and false for media:!x (must not have x) and media:?x (x left open); the negated predicates (is_scalar, is_opaque) are the reverse.
def test_1812_marker_predicates_read_the_marker():
    predicates = [
        ("list", MediaUrn.is_list),
        ("record", MediaUrn.is_record),
        ("image", MediaUrn.is_image),
        ("audio", MediaUrn.is_audio),
        ("video", MediaUrn.is_video),
        ("numeric", MediaUrn.is_numeric),
        ("bool", MediaUrn.is_bool),
        ("void", MediaUrn.is_void),
        ("file-path", MediaUrn.is_file_path),
        ("live", MediaUrn.is_live_feed),
    ]
    for marker, predicate in predicates:
        assert predicate(MediaUrn.from_string(f"media:{marker}")), f"media:{marker}"
        assert not predicate(MediaUrn.from_string(f"media:!{marker}")), f"media:!{marker}"
        assert not predicate(MediaUrn.from_string(f"media:?{marker}")), f"media:?{marker}"

    for marker, predicate in [("list", MediaUrn.is_scalar), ("record", MediaUrn.is_opaque)]:
        assert not predicate(MediaUrn.from_string(f"media:{marker}")), f"media:{marker}"
        assert predicate(MediaUrn.from_string(f"media:!{marker}")), f"media:!{marker}"
        assert predicate(MediaUrn.from_string(f"media:?{marker}")), f"media:?{marker}"


# TEST7212: a media URN written as a reference resolves to the published definition without every tag that lets its key be absent (!k, ?k, k?=v); a tag that requires its key (k, k=v, k!=v) stays, and a URN with none is its own base.
def test_7212_reference_base_drops_tags_admitting_absence():
    for reference, base in [
        ("media:enc=utf8;fmt=json;!ext", "media:enc=utf8;fmt=json"),
        ("media:enc=utf8;fmt=json;?list;?record", "media:enc=utf8;fmt=json"),
        ("media:enc=utf8;fmt=json;list;record;!ext", "media:enc=utf8;fmt=json;list;record"),
        ("media:ext?=pdf;image", "media:image"),
        ("media:ext!=pdf;image", "media:ext!=pdf;image"),
        ("media:enc=utf8;fmt=json", "media:enc=utf8;fmt=json"),
        ("media:!void", "media:"),
        ("media:void", "media:void"),
    ]:
        got = MediaUrn.from_string(reference).reference_base().to_string()
        assert got == MediaUrn.from_string(base).to_string(), reference
