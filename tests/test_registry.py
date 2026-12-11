"""Tests for registry - mirroring capdag Rust tests

Tests use // TEST###: comments matching the Rust implementation for cross-tracking.
"""

import pytest
import json
import os
import tempfile
from pathlib import Path
from typing import Optional
from capdag import Cap, CapUrn, CapArg
from capdag.cap.definition import PositionSource, StdinSource
from capdag.cap.registry import (
    FabricRegistry,
    RegistryConfig,
    normalize_cap_urn,
    NetworkBlockedError,
    NotFoundError,
    ParseError,
    ValidationError,
    CacheError,
)
from capdag.urn.media_urn import MEDIA_VOID, MEDIA_OBJECT, MEDIA_STRING, MediaUrn
from capdag.fabric.registry import (
    FabricLocations,
    StoredMediaDef,
    _definition_url_and_cache_path,
    _resolve_charter,
    publisher_layout_charter,
)
from capdag.bifaci.charter import FetchedCharter, parse_charter, store_charter
from capdag.fabric import cache


def _layout_locations(anchor: str) -> FabricLocations:
    """The locations of a fabric published at ``anchor`` in the publisher's
    layout."""
    return FabricLocations.from_charter(publisher_layout_charter(anchor))


def _test_urn(tags: str) -> str:
    """Helper to build cap URN with standard in/out for testing"""
    return f'cap:in="{MEDIA_VOID}";out="{MEDIA_OBJECT}";{tags}'


# TEST614: Verify registry creation succeeds and cache directory exists
def test_614_registry_creation():
    """Test registry creation with custom cache directory"""
    with tempfile.TemporaryDirectory() as temp_dir:
        cache_dir = Path(temp_dir)
        config = RegistryConfig()
        registry = FabricRegistry(cache_dir, config, publisher_layout_charter(config.anchor), None)

        assert registry.cache_dir == cache_dir
        assert registry.cache_dir.exists()


# TEST136 (deleted): exercised the private `_cache_key` method on
# the unified FabricRegistry. The on-disk cache filename scheme is
# an implementation detail of the persistence layer; equivalent
# behavior — that two equivalent URNs land in the same cache slot
# — is covered observably by tests that round-trip caps through
# the public API (e.g. `get_cap` returning the same definition for
# semantically-equal URN spellings).


# TEST6382: Test parsing registry JSON without stdin args verifies cap structure
def test_6382_parse_registry_json():
    """Test parsing cap JSON without stdin args"""
    # JSON without stdin args - means cap doesn't accept stdin
    json_str = '''{
        "urn": "cap:in=\\"media:listing-id\\";use-grinder;out=\\"media:task;id\\"",
        "aliases": ["grinder_task"],
        "title": "Create Grinder Tool Task",
        "cap_description": "Create a task for initial document analysis",
        "metadata": {},
        "media_defs": [
            {
                "urn": "media:listing-id",
                "media_type": "text/plain",
                "title": "Listing ID",
                "profile_uri": "https://machinefabric.com/schema/listing-id",
                "schema": {
                    "type": "string",
                    "pattern": "[0-9a-f-]{36}",
                    "description": "Listing UUID"
                }
            }
        ],
        "args": [
            {
                "media_urn": "media:listing-id",
                "name": "listing_id",
                "required": true,
                "sources": [{"cli_flag": "--listing-id"}],
                "arg_description": "ID of the listing to analyze"
            }
        ],
        "outputs": [{
            "media_urn": "media:task;id",
            "name": "output",
            "output_description": "Created task information"
        }]
    }'''

    cap = Cap.from_dict(json.loads(json_str))

    assert cap.title == "Create Grinder Tool Task"
    assert cap.primary_alias() == "grinder_task"
    # No stdin source in args means no stdin support
    assert cap.get_stdin_media_urn() is None


# TEST138: Test parsing registry JSON with stdin args verifies stdin media URN extraction
def test_138_parse_registry_json_with_stdin():
    """Test parsing cap JSON with stdin args"""
    json_str = '''{
        "urn": "cap:in=\\"media:document;ext=pdf\\";disbind;out=\\"media:enc=utf8;page\\"",
        "aliases": ["disbind"],
        "title": "Disbind PDF",
        "args": [
            {
                "media_urn": "media:document;ext=pdf",
                "name": "document",
                "required": true,
                "sources": [{"stdin": "media:document;ext=pdf"}]
            }
        ]
    }'''

    cap = Cap.from_dict(json.loads(json_str))

    assert cap.title == "Disbind PDF"
    assert cap.accepts_stdin()
    assert cap.get_stdin_media_urn() == "media:document;ext=pdf"  # As specified in JSON


# TEST6388: Per-cap URLs use SHA-256 of the canonical URN as the path key.
# The path scheme is /caps/<sha256-hex> — no colons, no quotes, no
# percent-encoding gymnastics. Same hash function across every capdag
# implementation guarantees a single bucket key per equivalence class.
def test_6388_per_cap_url_uses_sha256():
    """Per-cap lookup URL is /caps/<sha256-of-canonical-urn>"""
    import hashlib
    anchor = RegistryConfig().anchor
    urn = 'cap:in="media:string";test;out="media:object"'
    normalized = normalize_cap_urn(urn)
    digest = hashlib.sha256(normalized.encode('utf-8')).hexdigest()
    url = cap_registry_url(anchor, urn)

    assert "/caps/" in url
    # The URL must NOT contain any URN-grammar characters now that
    # hashing replaces percent-encoding entirely.
    assert "cap:" not in url[len(anchor):]
    assert "%3A" not in url
    assert "%3B" not in url
    assert "%3D" not in url
    # The hash is 64 hex chars.
    assert len(digest) == 64
    assert all(c in "0123456789abcdef" for c in digest)


# TEST6189: Different URN spellings of the same cap (different tag order,
# whitespace, quoting) MUST produce the same SHA-256 hash, because the
# canonicaliser reduces them to the same string before hashing. This is
# the property that makes cross-language lookups land at the same
# registry key regardless of which capdag implementation issued the
# request.
def test_6189_same_cap_different_spellings_same_hash():
    """Equivalent URNs hash identically after canonicalisation"""
    import hashlib
    urn_a = 'cap:in="media:listing-id";use-grinder;out="media:task;id"'
    urn_b = 'cap:out="media:task;id";in="media:listing-id";use-grinder'

    canonical_a = normalize_cap_urn(urn_a)
    canonical_b = normalize_cap_urn(urn_b)

    digest_a = hashlib.sha256(canonical_a.encode('utf-8')).hexdigest()
    digest_b = hashlib.sha256(canonical_b.encode('utf-8')).hexdigest()

    assert canonical_a == canonical_b, f"canonical forms diverged: {canonical_a!r} vs {canonical_b!r}"
    assert digest_a == digest_b, f"hashes diverged: {digest_a} vs {digest_b}"


def cap_registry_url(anchor: str, cap_urn: str) -> str:
    """The per-cap registry URL at defver 1, from the charter's ``definition``
    location of a fabric published at ``anchor`` in the publisher's layout.

    Mirrors the Rust test helper of the same name, which builds the URL
    through ``cap_url_and_cache_path`` as production does.
    """
    url, _ = _definition_url_and_cache_path(
        Path("/tmp/capdag-test-cache-caps"), _layout_locations(anchor), "caps", normalize_cap_urn(cap_urn), 1
    )
    return url


# TEST6391: Equivalent URNs (different tag order, etc.) hash to the same key.
def test_6391_same_cap_different_spellings_same_url():
    anchor = RegistryConfig().anchor
    a = cap_registry_url(anchor, 'cap:in="media:listing-id";use-grinder;out="media:id;task"')
    b = cap_registry_url(anchor, 'cap:out="media:id;task";in="media:listing-id";use-grinder')
    assert a == b, "equivalent URNs must hash to the same registry key"


# TEST141: URL has the right shape — /caps/ prefix, 64 hex chars, and the
# defver as the last segment. Mirrors Go's Test141_per_cap_url_shape and
# ObjC's test141_perCapURLShape; the previous Python TEST141
# (`different_caps_different_hashes`) was renumbered to TEST938 to
# resolve a cross-mirror collision on this number.
def test_141_per_cap_url_shape():
    """URL is well-formed: /caps/<64-hex>/<defver>.json"""
    from urllib.parse import urlparse
    urn = 'cap:in="media:listing-id";use-grinder;out="media:task;id"'
    parsed = urlparse(cap_registry_url("https://fabric.capdag.com", urn))
    assert parsed.path.startswith("/caps/")
    hash_part, defver = parsed.path[len("/caps/"):].split("/")
    assert len(hash_part) == 64, "SHA-256 hex digest is 64 characters"
    assert all(c in "0123456789abcdef" for c in hash_part)
    assert defver == "1.json", "the defver is the last segment"



# TEST938: Two genuinely different caps must hash to different keys.
# If the canonical-form algorithm ever drifts to coalesce
# non-equivalent URNs (e.g. by stripping a tag that has functional
# meaning), this test fails immediately. Renumbered from TEST141 to
# resolve a collision with Go/ObjC's TEST141 (URL-shape).
def test_938_different_caps_different_hashes():
    """Non-equivalent URNs must NOT collide under SHA-256"""
    import hashlib
    urn_a = 'cap:in="media:string";name=summarize;out="media:summary"'
    urn_b = 'cap:in="media:string";name=translate;out="media:summary"'
    digest_a = hashlib.sha256(normalize_cap_urn(urn_a).encode('utf-8')).hexdigest()
    digest_b = hashlib.sha256(normalize_cap_urn(urn_b).encode('utf-8')).hexdigest()
    assert digest_a != digest_b


# TEST142: Test normalize handles different tag orders producing same canonical form
def test_142_normalize_handles_different_tag_orders():
    """Test that different tag orders normalize to same form"""
    # Different tag orders should normalize to the same canonical form
    urn1 = 'cap:test;in="media:string";out="media:object"'
    urn2 = 'cap:in=media:string;out=media:object;test'

    normalized1 = normalize_cap_urn(urn1)
    normalized2 = normalize_cap_urn(urn2)

    assert normalized1 == normalized2


# TEST143: Default config points at https://fabric.capdag.com/ unless overridden by CDG_FABRIC_REGISTRY_URL.
def test_143_default_config():
    """Test default configuration"""
    config = RegistryConfig()

    # Default points at the production fabric. The env-var override path
    # stays open for tests / staging deploys.
    if not os.getenv("CDG_FABRIC_REGISTRY_URL"):
        assert config.anchor == "https://fabric.capdag.com"
    else:
        assert config.anchor == os.getenv("CDG_FABRIC_REGISTRY_URL")


# TEST0144: Test custom registry URL updates the anchor, which is all a client is told
def test_144_custom_registry_url():
    """Test setting a custom anchor"""
    config = RegistryConfig().with_anchor("https://localhost:8888")

    assert config.anchor == "https://localhost:8888"


# TEST908: cached caps remain accessible while offline.
@pytest.mark.asyncio
async def test_908_cached_caps_accessible_when_offline():
    registry = FabricRegistry.new_for_test()
    cap = Cap.from_dict(
        json.loads(
            '{"urn":"cap:in=media:void;test-offline;out=media:void","aliases":["test"],"title":"Test Cap","args":[]}'
        )
    )
    registry.add_caps_to_cache([cap])

    registry.set_offline(True)

    cached = await registry.get_cap("cap:in=media:void;test-offline;out=media:void")
    assert cached.title == "Test Cap"


# TEST909 (deleted): monkey-patched the private `_fetch_from_registry`
# method on the unified FabricRegistry. The method no longer exists
# and re-asserting the behavior observably would either require a
# real network round-trip or instrument the public HTTP client (an
# implementation detail). End-to-end fetch behavior is exercised by
# integration tests against a live test fixture. The TEST908 pair
# above (cached caps remain accessible while offline) carries the
# offline-mode behavior contract on its own.


# TEST147: Test registry for test with custom config creates registry with specified URLs
def test_147_registry_for_test_with_config():
    """Test creating test registry with custom configuration"""
    config = RegistryConfig().with_anchor("https://example.test/registry")
    registry = FabricRegistry.new_for_test_with_config(config)

    assert registry.config.anchor == "https://example.test/registry"
    assert registry.charter.anchor == "https://example.test/registry"


# TEST1899: a media def resolves to the charter's `definition` location at
# the defver its manifest pins — `/media/<sha>/<defver>.json` in the
# publisher's layout. There is no other path: the pre-manifest flat layout
# is gone, and a client that composed one would 404 every lookup. This pins
# both the URL rule and the manifest-driven defver resolution.
def test_1899_media_def_resolves_to_versioned_object_path_under_manifest():
    import hashlib as _hashlib

    # 1. Object-path rule: the charter's definition location, at the defver.
    locations = _layout_locations("https://fabric.example.test")
    cache = Path("/tmp/capdag-test-cache-0144")
    urn = "media:enc=utf8;ext=md;text=prose"
    digest = _hashlib.sha256(urn.encode("utf-8")).hexdigest()

    versioned, _ = _definition_url_and_cache_path(cache, locations, "media", urn, 1)
    assert versioned == f"https://fabric.example.test/media/{digest}/1.json", (
        "a def at manifest defver 1 must resolve to the versioned object path"
    )

    # 2. Manifest-driven defver: a registry pinned at v>=1 resolves a
    # published media def to its pinned defver (versioned), never 0.
    registry = FabricRegistry.new_for_test()  # pinned at manifest v1
    assert registry.manifest_version >= 1, (
        "the production registry must be pinned at manifest v>=1, never the legacy v0 flat-path mode"
    )
    registry.add_spec(
        StoredMediaDef(
            urn=urn,
            media_type="text/markdown",
            title="Markdown",
            extensions=["md"],
        )
    )
    assert registry.media_defver_for(urn) == registry.manifest_version, (
        "a published media def under a v>=1 manifest must resolve to the pinned defver, not 0"
    )


# TEST6333: Test adding caps to the registry cache and retrieving them
@pytest.mark.asyncio
async def test_6333_registry_add_caps_to_cache():
    registry = FabricRegistry.new_for_test()

    urn = CapUrn.from_string(_test_urn("test"))
    cap = Cap(urn, "Test Cap", ["test-command"])

    registry.add_caps_to_cache([cap])

    cached_caps = await registry.get_cached_caps()
    titles = [c.title for c in cached_caps]
    assert "Test Cap" in titles


# TEST6340: normalize_cap_urn strips trailing semicolons, producing the
# same canonical form with or without a trailing semicolon
def test_6340_normalize_urn_with_trailing_semicolon():
    urn1 = _test_urn("test")
    urn2 = _test_urn("test") + ";"

    normalized1 = normalize_cap_urn(urn1)
    normalized2 = normalize_cap_urn(urn2)

    assert normalized1 == normalized2


# TEST6396: A malformed cap URN must FAIL HARD with a ParseError, not be
# passed through raw (the old fallback) and surface later as a misleading
# NotFound. The `out` value below contains an unquoted `=`, which the cap
# grammar rejects. Against the old `except Exception: return urn` fallback,
# normalize_cap_urn returned the raw string and _cap_defver then reported
# "not part of manifest" (a NotFoundError); this test asserts the truthful
# error type on both the direct and the public (get_cap) paths.
@pytest.mark.asyncio
async def test_6396_malformed_cap_urn_fails_hard():
    malformed = 'cap:coerce;in="media:integer;numeric";out=media:enc=utf8'

    # Direct normalization path must raise ParseError, NOT return the raw URN.
    with pytest.raises(ParseError):
        normalize_cap_urn(malformed)

    # Public path (get_cap) must surface ParseError, NOT NotFoundError.
    registry = FabricRegistry.new_for_test()
    with pytest.raises(ParseError):
        await registry.get_cap(malformed)


# TEST1893: a fabric's cache folder is its CHARTER's slug, and a charter
# stored there is what an offline client finds its fabric by — matched by
# anchor, never by folder name. A prod-populated cache can therefore never
# satisfy a staging lookup: two registries have two charters and two slugs,
# whatever their URLs look like.
@pytest.mark.asyncio
async def test_1893_cache_folder_is_the_charters_slug_and_found_by_anchor(tmp_path):
    def stored(anchor: str, slug: str, manifest: Optional[str] = None) -> None:
        charter = publisher_layout_charter(anchor)
        charter.slug = slug
        if manifest is not None:
            charter.locations["manifest"] = manifest
        body = json.dumps(charter.to_dict()).encode()
        store_charter(
            FetchedCharter(charter=parse_charter(body), body=body, signature=b"sig"),
            tmp_path / slug,
        )

    anchor = "https://registry.example/fabric"
    # Another fabric's folder is beside it, with its own charter, and is not
    # taken for it; nor is a folder named like this anchor's host.
    stored("https://fabric.capdag.com", "fabric.capdag.com")
    (tmp_path / "registry.example").mkdir()
    stored(anchor, "example-fabric", manifest=f"{anchor}/m/{{manifest_version}}")

    # No client is given: a stored charter is found without the network.
    found = await _resolve_charter(None, tmp_path, anchor)
    assert found.slug == "example-fabric"
    assert FabricLocations.from_charter(found).manifest(11) == "https://registry.example/fabric/m/11", (
        "the manifest is where the charter says, not where a URL convention would put it"
    )
    other = await _resolve_charter(None, tmp_path, "https://fabric.capdag.com")
    assert other.slug == "fabric.capdag.com", "each anchor finds its own charter"


# TEST12714: a definition a registry serves is held to the definition rules
# before it is cached or returned. One that does not parse is a parse error;
# one that parses and breaks a rule is a validation error naming the cap and
# the rule.
def test_12714_a_served_definition_is_held_to_the_definition_rules():
    from capdag.fabric.registry import ParseError, ValidationError, checked_cap_definition

    cap_urn = 'cap:in="media:document;ext=pdf";disbind;out="media:enc=utf8;page"'

    def definition(args, outputs) -> bytes:
        return json.dumps({
            "urn": cap_urn, "version": 1, "aliases": ["disbind"], "title": "Disbind PDF",
            "args": args, "outputs": outputs,
        }).encode("utf-8")

    def main(stdin: str) -> dict:
        return {
            "media_urn": "media:enc=utf8;file-path", "name": "document", "required": True,
            "sources": [{"stdin": stdin}],
        }

    page = {"media_urn": "media:enc=utf8;page", "name": "pages", "output_description": "Pages"}
    key = normalize_cap_urn(cap_urn)

    cap = checked_cap_definition(definition([main("media:document;ext=pdf")], [page]), key, 1)
    assert cap.main_output() is not None
    assert cap.main_output().name == "pages"

    with pytest.raises(ParseError):
        checked_cap_definition(b"{not json", key, 1)

    # The cap URN says it produces pages, and the definition declares no such output.
    with pytest.raises(ValidationError) as exc_info:
        checked_cap_definition(definition([main("media:document;ext=pdf")], []), key, 1)
    assert "RULE21" in str(exc_info.value)
    assert "disbind" in str(exc_info.value)

    # The main input is declared under a type that is not the cap's `in=`.
    with pytest.raises(ValidationError) as exc_info:
        checked_cap_definition(definition([main("media:document")], [page]), key, 1)
    assert "RULE15" in str(exc_info.value)


# TEST1976: a cap a registry serves is the cap that was asked for, at the
# version the manifest pins: another cap's body, or this cap at another
# version, is refused before it is cached.
def test_1976_a_served_cap_is_the_one_asked_for_at_its_pinned_version():
    from capdag.fabric.registry import ParseError, checked_cap_definition

    cap_urn = 'cap:in="media:document;ext=pdf";disbind;out="media:enc=utf8;page"'
    key = normalize_cap_urn(cap_urn)

    def body(urn: str, version: int) -> bytes:
        return json.dumps({
            "urn": urn, "version": version, "aliases": ["disbind"], "title": "Disbind PDF",
            "args": [{
                "media_urn": "media:document;ext=pdf", "name": "document", "required": True,
                "sources": [{"stdin": "media:document;ext=pdf"}],
            }],
            "outputs": [{"media_urn": "media:enc=utf8;page", "name": "pages", "output_description": "Pages"}],
        }).encode("utf-8")

    assert checked_cap_definition(body(cap_urn, 3), key, 3).version == 3

    other = 'cap:in="media:document;ext=pdf";bind;out="media:enc=utf8;page"'
    with pytest.raises(ParseError, match="does not match requested URN"):
        checked_cap_definition(body(other, 3), key, 3)

    with pytest.raises(ParseError, match="reports version 2 but manifest pins defver 3"):
        checked_cap_definition(body(cap_urn, 2), key, 3)


# TEST1977: a media definition a registry serves is the one that was asked
# for, at the version the manifest pins.
def test_1977_a_served_media_def_is_the_one_asked_for_at_its_pinned_version():
    from capdag.fabric.registry import ParseError, checked_media_def, normalize_media_urn

    key = normalize_media_urn("media:document;ext=pdf")

    def body(urn: str, version: int) -> bytes:
        return json.dumps(
            {"urn": urn, "version": version, "media_type": "application/pdf", "title": "PDF"}
        ).encode("utf-8")

    assert checked_media_def(body("media:ext=pdf;document", 3), key, 3).version == 3

    with pytest.raises(ParseError, match="does not match requested URN"):
        checked_media_def(body("media:ext=png;image", 3), key, 3)

    with pytest.raises(ParseError, match="reports version 2 but manifest pins defver 3"):
        checked_media_def(body("media:document;ext=pdf", 2), key, 3)


# TEST1978: every definition a manifest pins is at version 1 or later; a
# manifest pinning one at 0 is refused, and no registry is pinned at
# manifest 0.
def test_1978_a_manifest_pinning_a_definition_at_zero_is_refused():
    from capdag.fabric.registry import Manifest, ParseError, RegistryConfig, check_manifest_defvers

    manifest = Manifest.empty(14)
    manifest.caps["cap:effect=none"] = 13
    check_manifest_defvers(manifest)

    manifest.media["media:"] = 0
    with pytest.raises(ParseError, match="manifest v14 pins 'media:' at 0, which is no definition version"):
        check_manifest_defvers(manifest)

    with pytest.raises(ValueError, match="a registry is pinned at manifest 1 or later"):
        FabricRegistry.new_for_test_with_config_and_version(RegistryConfig(), 0)


# TEST1979: the identity cap is held at the version the pinned manifest holds
# it at, and the manifest is not rewritten; a manifest without the identity
# cap is refused, naming it.
def test_1979_the_identity_cap_is_held_at_the_version_its_manifest_pins():
    from capdag.fabric.registry import RegistryConfig, ValidationError
    from capdag.standard.caps import identity_cap

    registry = FabricRegistry.new_for_test_with_config_and_version(RegistryConfig(), 14)
    key = normalize_cap_urn(identity_cap().urn_string())
    registry.manifest.caps[key] = 13
    registry.cached_caps.pop(key)

    registry.ensure_identity_cap()
    assert registry.cached_caps[key].version == 13
    assert registry.manifest.caps[key] == 13, "the manifest still pins 13"

    del registry.manifest.caps[key]
    registry.cached_caps.pop(key)
    with pytest.raises(ValidationError, match="does not hold the identity cap 'cap:effect=none'"):
        registry.ensure_identity_cap()


# TEST12715: the cache holds only checked definitions, so one on disk that
# breaks a rule was written under other rules: loading drops its file and
# keeps the rest, and the definition is fetched anew when next asked for.
def test_12715_a_cached_definition_that_breaks_a_rule_is_dropped(tmp_path):
    from capdag.cap.definition import CapOutput
    from capdag.fabric.registry import CacheEntry, Manifest, load_pinned_entries

    def cap_of(op: str) -> Cap:
        cap = Cap(CapUrn.from_string(f'cap:in="media:void";{op};out="media:record"'), op, [op])
        cap.version = 3
        return cap

    kept = cap_of("kept")
    kept.add_output(CapOutput("media:record", "record", "The record"))
    # The same shape without the output its URN states (RULE21).
    stale = cap_of("stale")

    manifest = Manifest.empty(11)
    files = []
    for cap in (kept, stale):
        key = normalize_cap_urn(cap.urn_string())
        manifest.caps[key] = 3
        file = cache.entry_path(tmp_path, "caps", key, 3)
        cache.store_entry(file, CacheEntry(cap).to_dict(), "cap")
        files.append(file)

    loaded = load_pinned_entries(tmp_path, manifest).caps
    assert len(loaded) == 1, f"only the valid definition is loaded: {list(loaded)}"
    assert all(cap.title == "kept" for cap in loaded.values())
    assert files[0].is_file()
    assert not files[1].exists(), "the stale entry's file is removed"


# TEST12816: fetching a cap requires the definition of every media URN a
# machine can meet through it: its in= and out=, every arg's own URN and
# the type it accepts, and every output's URN — not the main output's
# alone. Each once, the universal type `media:` among them (it is a
# definition like any other); a URN that does not parse fails the footprint
# rather than being left out of it.
def test_12816_a_caps_media_footprint_covers_every_output_and_accepted_type(tmp_path):
    from capdag.cap.definition import CapOutput, CliFlagSource
    from capdag.fabric.registry import FabricRegistry, ParseError, normalize_media_urn

    registry = FabricRegistry.new_for_test(tmp_path)
    cap = Cap(
        CapUrn.from_string('cap:in="media:document;ext=pdf";footprint;out="media:enc=utf8"'),
        "Footprint", ["footprint"],
    )
    cap.add_arg(CapArg("media:enc=utf8;file-path", "document", True,
                       [StdinSource("media:document;ext=pdf")]))
    cap.add_arg(CapArg("media:enc=utf8;second", "second", False,
                       [CliFlagSource("--second")]).accepting("media:enc=utf8;accepted"))
    cap.add_arg(CapArg("media:", "anything", False, [CliFlagSource("--anything")]))
    cap.add_output(CapOutput("media:enc=utf8", "text", "text"))
    cap.add_output(CapOutput("media:enc=utf8;rest", "rest", "rest"))

    expected = sorted(normalize_media_urn(urn) for urn in [
        "media:document;ext=pdf",
        "media:enc=utf8",
        "media:enc=utf8;file-path",
        "media:enc=utf8;second",
        "media:enc=utf8;accepted",
        "media:enc=utf8;rest",
        "media:",
    ])
    got = [shape for _, shape in registry._collect_referenced_media_urns(cap)]
    assert sorted(got) == expected, "each once, the universal type included"

    cap.add_output(CapOutput("not a urn", "broken", "broken"))
    with pytest.raises(ParseError):
        registry._collect_referenced_media_urns(cap)


# --- The disk cache shared by processes that run at once, and by capdag
# releases pinned at different fabric manifests. ---------------------------

_SHARED_URN = 'cap:in="media:void";shared-entry;out="media:record"'


def _shared_variant(title: str) -> Cap:
    """The cap ``_SHARED_URN`` at defver 3, titled ``title``, with a
    documentation large enough that writing it is not one step for the file
    system."""
    from capdag.cap.definition import CapOutput

    cap = Cap(CapUrn.from_string(_SHARED_URN), title, ["shared-entry"])
    cap.version = 3
    cap.add_output(CapOutput("media:record", "record", "The record"))
    cap.documentation = f"{title}\n" * 2_000
    return cap


def _shared_pinned(version: int):
    from capdag.fabric.registry import Manifest

    manifest = Manifest.empty(version)
    manifest.caps[normalize_cap_urn(_SHARED_URN)] = 3
    return manifest


def _shared_entry_file(cache_dir: Path) -> Path:
    return cache.entry_path(cache_dir, "caps", normalize_cap_urn(_SHARED_URN), 3)


def _store_shared(cache_dir: Path, cap: Cap) -> None:
    from capdag.fabric.registry import CacheEntry

    cache.store_entry(_shared_entry_file(cache_dir), CacheEntry(cap).to_dict(), "cap")


def _stored_test_charter(registry_dir: Path, anchor: str):
    """Store, in ``registry_dir``, the charter of a fabric at ``anchor``, as a
    client that fetched it once leaves it."""
    charter = publisher_layout_charter(anchor)
    charter.slug = registry_dir.name
    body = json.dumps(charter.to_dict()).encode()
    store_charter(FetchedCharter(charter=parse_charter(body), body=body, signature=b"sig"), registry_dir)
    return charter


# TEST1990: many readers and writers on one cache entry at once: every read
# finds one whole entry a writer wrote, never part of one, never none and never
# an error, and no temporary file is left behind. The entry is there before the
# readers start, and they read for as long as any writer writes, so every
# replacement overlaps reads.
def test_1990_concurrent_readers_and_writers_never_see_a_torn_entry(tmp_path):
    import threading
    from capdag.fabric.registry import load_pinned_entries

    cache_dir = cache.version_dir(tmp_path, 11)
    manifest = _shared_pinned(11)
    variants = [_shared_variant(f"written by writer {n}") for n in range(4)]
    written = {(v.title, v.documentation) for v in variants}
    failures = []
    failures_lock = threading.Lock()
    start = threading.Barrier(8)
    done = threading.Event()
    reads = []

    def write(cap: Cap) -> None:
        start.wait()
        for _ in range(1000):
            _store_shared(cache_dir, cap)

    def read() -> None:
        start.wait()
        found = []
        count = 0
        while not done.is_set():
            count += 1
            try:
                caps = load_pinned_entries(cache_dir, manifest).caps
            except Exception as e:  # every error is a failure this test reports
                found.append(f"{type(e).__name__}: {e}"[:300])
                continue
            if not caps:
                found.append("found no entry while it was being replaced")
            for cap in caps.values():
                if (cap.title, cap.documentation) not in written:
                    found.append(f"read a cap no writer wrote: {cap.title[:80]}")
        with failures_lock:
            failures.extend(found)
            reads.append(count)

    _store_shared(cache_dir, variants[0])
    writers = [threading.Thread(target=write, args=(v,)) for v in variants]
    readers = [threading.Thread(target=read) for _ in range(4)]
    for t in writers + readers:
        t.start()
    for t in writers:
        t.join()
    done.set()
    for t in readers:
        t.join()

    assert sum(reads) > 0, "the readers read while the writers wrote"
    assert not failures, f"{len(failures)} torn or failed reads, first: {failures[0]}"
    assert len(load_pinned_entries(cache_dir, manifest).caps) == 1, "the entry is there at the end"
    left = sorted(p.name for p in _shared_entry_file(cache_dir).parent.iterdir())
    assert left == ["3.json"], f"no temporary file is left behind: {left}"


# TEST1991: two fabric manifest versions share one registry folder: each keeps
# its entries in a folder of its own, and reads only what was cached for it,
# even where both manifests pin the same definition at the same defver.
@pytest.mark.asyncio
async def test_1991_two_manifest_versions_read_only_their_own_entries(tmp_path, monkeypatch):
    from capdag.fabric.registry import load_pinned_entries

    registry_dir = tmp_path / "capdag" / "example-fabric"
    v10 = cache.version_dir(registry_dir, 10)
    v13 = cache.version_dir(registry_dir, 13)
    assert v10 != v13, "each manifest version has a folder of its own"

    _store_shared(v10, _shared_variant("cached for manifest 10"))
    assert load_pinned_entries(v13, _shared_pinned(13)).caps == {}, (
        "manifest 13 does not read what was cached for manifest 10"
    )
    _store_shared(v13, _shared_variant("cached for manifest 13"))

    def title(folder: Path, version: int) -> str:
        return next(iter(load_pinned_entries(folder, _shared_pinned(version)).caps.values())).title

    assert title(v10, 10) == "cached for manifest 10"
    assert title(v13, 13) == "cached for manifest 13"

    # Registries built for each manifest, from the stored charter and each
    # version's cached manifest, without the network. Every manifest holds
    # the identity cap.
    from capdag.standard.caps import identity_cap

    anchor = "https://registry.example/fabric"
    _stored_test_charter(registry_dir, anchor)
    for folder, version in ((v10, 10), (v13, 13)):
        manifest = _shared_pinned(version)
        manifest.caps[normalize_cap_urn(identity_cap().urn_string())] = 1
        (folder / cache.MANIFEST_FILE).write_text(json.dumps(manifest.to_dict()))
    monkeypatch.setattr(FabricRegistry, "_capdag_cache_root", staticmethod(lambda: tmp_path / "capdag"))
    config = RegistryConfig().with_anchor(anchor)
    a = await FabricRegistry.with_config_and_manifest_version(config, 10)
    b = await FabricRegistry.with_config_and_manifest_version(config, 13)
    assert a.cache_dir == v10 and b.cache_dir == v13, "registries at two manifests cache in two folders"
    assert a.cache_dir.parent == b.cache_dir.parent, "under one registry folder"
    assert a.get_cached_cap(_SHARED_URN).title == "cached for manifest 10"
    assert b.get_cached_cap(_SHARED_URN).title == "cached for manifest 13"


# TEST1992: an entry that is there and is not what its path names is reported
# naming its file, and left where it is; it is never taken for a missing
# entry. That covers a body that does not parse, one holding another
# definition or defver, and a cached manifest that does not parse.
@pytest.mark.asyncio
async def test_1992_a_corrupt_entry_is_reported_naming_its_file(tmp_path):
    from capdag.fabric.registry import CacheEntry, load_pinned_entries

    cache_dir = cache.version_dir(tmp_path, 11)
    manifest = _shared_pinned(11)
    file = _shared_entry_file(cache_dir)
    file.parent.mkdir(parents=True)

    file.write_text('{"definition": {"urn": "cap:in=')
    with pytest.raises(CacheError) as exc_info:
        load_pinned_entries(cache_dir, manifest)
    message = str(exc_info.value)
    assert message.startswith(f"the cached cap {file} is corrupt: "), message
    assert message.endswith("; remove the file, or run `capdag cache clear`"), message
    assert file.is_file(), "the file is left for whoever reads the error"

    other = _shared_variant("another defver")
    other.version = 4
    cache.store_entry(file, CacheEntry(other).to_dict(), "cap")
    with pytest.raises(CacheError) as exc_info:
        load_pinned_entries(cache_dir, manifest)
    message = str(exc_info.value)
    assert str(file) in message, message
    assert f"at defver 4, where '{normalize_cap_urn(_SHARED_URN)}' at defver 3 belongs" in message
    assert file.is_file()

    manifest_file = cache_dir / cache.MANIFEST_FILE
    manifest_file.write_text('{"version": 11, "prev')
    # No client: a manifest taken for missing would be fetched, and fail
    # otherwise than this.
    with pytest.raises(CacheError) as exc_info:
        await FabricRegistry._load_or_fetch_manifest(
            cache_dir, None, _layout_locations("http://127.0.0.1:9"), 11
        )
    assert str(exc_info.value).startswith(f"the cached manifest {manifest_file} is corrupt: ")
    assert manifest_file.is_file()


# TEST7442: opening a cache reads only the entries it holds. A manifest pins
# far more definitions than a cache holds (fabric manifest 21 pins some 33,000
# media, a machine caches a few hundred), and each pin must not cost an attempt
# to open a file that is not there. What is held is checked as before: an entry
# that is not what its path names is refused, naming its file.
def test_7442_opening_a_cache_reads_only_the_entries_it_holds(tmp_path, monkeypatch):
    from capdag.fabric.registry import Manifest, MediaCacheEntry, load_pinned_entries, normalize_media_urn

    cache_dir = cache.version_dir(tmp_path, 21)
    manifest = Manifest.empty(21)
    for n in range(10_000):
        manifest.media[normalize_media_urn(f"media:pinned;n={n}")] = 1
    held = [normalize_media_urn("media:pinned;n=7"), normalize_media_urn("media:pinned;n=9001")]
    for urn in held:
        spec = StoredMediaDef(urn=urn, media_type="application/octet-stream", title=urn, version=1)
        cache.store_entry(cache.entry_path(cache_dir, "media", urn, 1), MediaCacheEntry(spec).to_dict(), "media def")

    opened = []
    read_entry = cache.read_entry

    def counting_read_entry(path, what, parse):
        opened.append(path)
        return read_entry(path, what, parse)

    monkeypatch.setattr(cache, "read_entry", counting_read_entry)
    loaded = load_pinned_entries(cache_dir, manifest)
    assert len(opened) == len(held), "only the held entries are opened"
    assert sorted(loaded.media) == sorted(held), "every held entry is loaded"

    file = cache.entry_path(cache_dir, "media", held[0], 1)
    other = StoredMediaDef(urn=held[0], media_type="application/octet-stream", title=held[0], version=2)
    cache.store_entry(file, MediaCacheEntry(other).to_dict(), "media def")
    with pytest.raises(CacheError) as exc_info:
        load_pinned_entries(cache_dir, manifest)
    message = str(exc_info.value)
    assert str(file) in message, message
    assert "at defver 2" in message, message


# TEST1993: clearing a manifest version's cache empties its folder and removes
# the folders the shared layout before it kept in the registry's folder; other
# manifest versions' folders and the stored charter stay.
@pytest.mark.asyncio
async def test_1993_clearing_empties_one_version_and_removes_the_old_shared_folders(
    tmp_path, monkeypatch
):
    from capdag.fabric.registry import load_pinned_entries

    registry_dir = tmp_path / "capdag" / "example-fabric"

    def populate() -> Path:
        v1 = cache.version_dir(registry_dir, 1)
        _store_shared(v1, _shared_variant("one"))
        _store_shared(cache.version_dir(registry_dir, 10), _shared_variant("ten"))
        (v1 / cache.MANIFEST_FILE).write_text("{}")
        (v1 / ".manifest.json.1-0.tmp").write_text("half")
        for legacy in cache.LEGACY_FOLDERS:
            (registry_dir / legacy / "ab").mkdir(parents=True, exist_ok=True)
            (registry_dir / legacy / "ab" / "1.json").write_text("{}")
        return v1

    def assert_cleared(v1: Path) -> None:
        for kind in cache.KIND_FOLDERS:
            assert (v1 / kind).is_dir(), f"{kind} stays"
            assert list((v1 / kind).iterdir()) == [], f"{kind} is empty"
        assert sorted(p.name for p in v1.iterdir()) == sorted(cache.KIND_FOLDERS), (
            "only the kinds' folders are left"
        )
        for legacy in cache.LEGACY_FOLDERS:
            assert not (registry_dir / legacy).exists(), f"the old shared {legacy} folder is removed"
        assert len(load_pinned_entries(cache.version_dir(registry_dir, 10), _shared_pinned(10)).caps) == 1, (
            "manifest 10's cache stays"
        )
        assert (registry_dir / "charter.json").is_file(), "the charter stays"

    anchor = "https://registry.example/fabric"
    _stored_test_charter(registry_dir, anchor)

    # Through a registry pinned at manifest 1.
    v1 = populate()
    registry = FabricRegistry.new_for_test(registry_dir)
    assert registry.cache_dir == v1
    registry.clear_cache()
    assert_cleared(v1)

    # Without a registry: a cache holding a corrupt entry, which a registry
    # refuses to open, is cleared all the same.
    v1 = populate()
    _shared_entry_file(v1).write_text("{")
    monkeypatch.setattr(FabricRegistry, "_capdag_cache_root", staticmethod(lambda: tmp_path / "capdag"))
    cleared = await FabricRegistry.clear_cache_of(RegistryConfig().with_anchor(anchor), 1)
    assert cleared == v1
    assert_cleared(v1)


#: The fixtures of the media index every capdag library writes
#: (``fixtures/media_index``): the manifest file they were written for, and
#: what each library wrote for it, by the library's name.
MEDIA_INDEX_FIXTURES = Path(__file__).parent / "fixtures" / "media_index"
MEDIA_INDEX_LIBRARIES = ("rs", "go", "py", "objc")


def _kept_manifest(cache_dir: Path):
    """The fixture manifest at 13 (a file type, two live feeds and a
    content-only JSON record), kept in ``cache_dir`` as a fetched manifest is,
    and as read from there."""
    from capdag.fabric.registry import Manifest

    cache_dir.mkdir(parents=True, exist_ok=True)
    file = cache_dir / cache.MANIFEST_FILE
    data = (MEDIA_INDEX_FIXTURES / "manifest.json").read_bytes()
    file.write_bytes(data)
    return Manifest.from_dict(json.loads(data)), file


def _kept_manifest_index():
    """The media index of the fixture manifest."""
    from capdag.fabric.registry import MediaIndex

    return MediaIndex(
        file_types=[("media:enc=utf8;ext=csv;fmt=csv;list;record", 2)],
        live_feeds=[("media:audio;live;microphone", 1), ("media:live;market-quotes", 3)],
    )


def _with_unparsable(manifest):
    """``manifest`` with an entry that is no media URN."""
    import dataclasses

    unparsable = dataclasses.replace(manifest, media=dict(manifest.media))
    unparsable.media["not a media urn"] = 1
    return unparsable


# TEST7186: the media index of a manifest (its file types and its live feeds)
# is worked out once and kept beside it, in its version's folder; read back
# while that manifest file is unchanged, its media URNs are not parsed again; a
# manifest file that changed (fetched again) is read afresh and its index
# replaced; a manifest made in memory, with no file, leaves nothing behind; the
# file types an older release kept are neither read nor removed
def test_7186_the_media_index_is_kept_beside_the_manifest_it_was_read_from(tmp_path):
    import dataclasses

    from capdag.fabric.registry import ParseError, media_index_of

    cache_dir = cache.version_dir(tmp_path / "kept", 13)
    manifest, manifest_file = _kept_manifest(cache_dir)
    index_file = cache_dir / cache.MEDIA_INDEX_FILE
    older = cache_dir / "file_types.json"
    older.write_text("an older release's file types")
    index = _kept_manifest_index()

    assert media_index_of(cache_dir, manifest_file, manifest) == index
    assert index_file.is_file(), "the media index is kept beside the manifest"

    # The same manifest file, with an entry that is no media URN in the
    # manifest held in memory: the kept answer is given, so no URN of the
    # manifest was parsed.
    unparsable = _with_unparsable(manifest)
    assert media_index_of(cache_dir, manifest_file, unparsable) == index

    # The manifest file changed: the kept index is not its own, and is worked
    # out again and replaced.
    more = dataclasses.replace(manifest, media=dict(manifest.media))
    more.media["media:live;random-numbers"] = 4
    manifest_file.write_text(json.dumps(more.to_dict()))
    again = media_index_of(cache_dir, manifest_file, more)
    assert len(again.live_feeds) == 3, again
    assert len(json.loads(index_file.read_text())["live_feeds"]) == 3, "the kept index is replaced"
    manifest_file.write_text(json.dumps(unparsable.to_dict()))
    with pytest.raises(ParseError) as exc_info:
        media_index_of(cache_dir, manifest_file, unparsable)
    assert "'not a media urn'" in str(exc_info.value), str(exc_info.value)
    assert older.read_text() == "an older release's file types", "left alone"

    memory_dir = cache.version_dir(tmp_path / "memory", 13)
    memory_dir.mkdir(parents=True)
    assert media_index_of(memory_dir, None, manifest) == index
    assert not (memory_dir / cache.MEDIA_INDEX_FILE).exists(), (
        "nothing is kept for a manifest with no file"
    )


# TEST7187: a kept media index that cannot be read is an error naming its
# file, never worked out again in silence: one that does not parse, and one
# that lacks a field (as the file types an older release kept do)
def test_7187_a_corrupt_kept_media_index_is_an_error_naming_the_file(tmp_path):
    from capdag.fabric.registry import media_index_of

    cache_dir = cache.version_dir(tmp_path, 13)
    manifest, manifest_file = _kept_manifest(cache_dir)
    index_file = cache_dir / cache.MEDIA_INDEX_FILE
    sha = json.loads((MEDIA_INDEX_FIXTURES / "rs.json").read_text())["manifest_sha256"]
    for corrupt in ('{"manifest_sha256": "ab', json.dumps({"manifest_sha256": sha, "file_types": []})):
        index_file.write_text(corrupt)
        with pytest.raises(CacheError) as exc_info:
            media_index_of(cache_dir, manifest_file, manifest)
        message = str(exc_info.value)
        assert str(index_file) in message, f"names the file: {message}"
        assert "corrupt" in message, message
        assert index_file.read_text() == corrupt, "the file is left for whoever reads the error"


# TEST7405: every capdag library reads the media index any of them wrote: each
# one's index of the fixture manifest is read back, not worked out again, and
# gives the same file types and live feeds; and the index this library writes
# is the one its fixture holds, byte for byte
def test_7405_every_library_reads_the_media_index_any_of_them_wrote(tmp_path):
    from capdag.fabric.registry import media_index_of

    for library in MEDIA_INDEX_LIBRARIES:
        cache_dir = cache.version_dir(tmp_path / library, 13)
        manifest, manifest_file = _kept_manifest(cache_dir)
        (cache_dir / cache.MEDIA_INDEX_FILE).write_bytes((MEDIA_INDEX_FIXTURES / f"{library}.json").read_bytes())
        # An entry that is no media URN in the manifest held in memory: only
        # an index read back answers.
        assert media_index_of(cache_dir, manifest_file, _with_unparsable(manifest)) == _kept_manifest_index(), (
            f"the index {library} wrote"
        )

    cache_dir = cache.version_dir(tmp_path / "mine", 13)
    manifest, manifest_file = _kept_manifest(cache_dir)
    media_index_of(cache_dir, manifest_file, manifest)
    assert (cache_dir / cache.MEDIA_INDEX_FILE).read_text() == (MEDIA_INDEX_FIXTURES / "py.json").read_text(), (
        "the Python library writes the index its fixture holds"
    )


#: The fixtures of the ends-on answers every capdag library keeps
#: (``fixtures/ends_on``): the manifest file they were worked out for (a CSV
#: record with and without ``list``, a PDF, a PNG and ``media:``), and what
#: each library wrote for :data:`ENDS_ON_NODES`, by the library's name.
ENDS_ON_FIXTURES = Path(__file__).parent / "fixtures" / "ends_on"

#: The nodes the ends-on fixtures answer: one whose two parts end on two
#: definitions, one that ends on itself, one with a part no definition is
#: (``jpeg``), and ``media:``, which is no published definition.
ENDS_ON_NODES = (
    "media:enc=utf8;ext=csv;fmt=csv;?list;record",
    "media:ext=pdf;pdf",
    "media:ext=jpeg|png;image",
    "media:",
)


def _ends_on_manifest(cache_dir: Path):
    """The ends-on fixture manifest at 13, kept in ``cache_dir`` as a fetched
    manifest is, and as read from there."""
    from capdag.fabric.registry import Manifest

    cache_dir.mkdir(parents=True, exist_ok=True)
    file = cache_dir / cache.MANIFEST_FILE
    data = (ENDS_ON_FIXTURES / "manifest.json").read_bytes()
    file.write_bytes(data)
    return Manifest.from_dict(json.loads(data)), file


def _media(*urns: str):
    from capdag.urn.media_urn import MediaUrn

    return [MediaUrn.from_string(urn) for urn in urns]


def _ends_on_answers():
    """What the proved ``endsOn`` answers for :data:`ENDS_ON_NODES` against
    the fixture manifest's published media, each node that ends on them."""
    from capdag.urn.media_urn import MediaUrn

    return {
        MediaUrn.from_string("media:enc=utf8;ext=csv;fmt=csv;?list;record"): _media(
            "media:enc=utf8;ext=csv;fmt=csv;record", "media:enc=utf8;ext=csv;fmt=csv;list;record"
        ),
        MediaUrn.from_string("media:ext=pdf;pdf"): _media("media:ext=pdf;pdf"),
    }


def _counting_published_media(monkeypatch):
    """Count each parse of a manifest's published media: the list it holds
    grows by one for each."""
    import capdag.fabric.registry as registry_module

    parses = []
    parse = registry_module.published_media

    def counted(manifest):
        parses.append(manifest.version)
        return parse(manifest)

    monkeypatch.setattr(registry_module, "published_media", counted)
    return parses


# TEST7443: the proved endsOn's answers for a graph's nodes are worked out once
# per node and kept beside the manifest they were worked out from: the same
# nodes are answered alike with the kept file and without it, and with it the
# manifest's media are not read at all; a node the file does not hold yet is
# worked out and added, the others kept; a manifest file that changed has its
# answers worked out afresh and replaced; a manifest made in memory keeps
# nothing
def test_7443_ends_on_answers_are_kept_beside_the_manifest(tmp_path, monkeypatch):
    import dataclasses

    from capdag.fabric.registry import published_ends_of, published_media
    from capdag.urn.media_urn import MediaUrn

    parses = _counting_published_media(monkeypatch)
    cache_dir = cache.version_dir(tmp_path / "kept", 13)
    manifest, manifest_file = _ends_on_manifest(cache_dir)
    kept_file = cache_dir / cache.ENDS_ON_FILE
    nodes = _media(*ENDS_ON_NODES)

    # Without the file: worked out by the model, and the same as the model
    # answers each node itself.
    published = published_media(manifest)
    by_the_model = {node: node.ends_on(published) for node in nodes}
    assert {node: ends for node, ends in by_the_model.items() if ends is not None} == _ends_on_answers()
    parses.clear()
    _, ending = published_ends_of(cache_dir, manifest_file, manifest, None, nodes)
    assert ending == _ends_on_answers()
    assert parses == [13], "the manifest's media are parsed once"
    assert kept_file.is_file(), "the answers are kept beside the manifest"

    # With the file, in a registry that holds nothing yet, and an entry that
    # is no media URN in the manifest held in memory: the same answers, and
    # no URN of the manifest was parsed.
    unparsable = _with_unparsable(manifest)
    held, ending = published_ends_of(cache_dir, manifest_file, unparsable, None, nodes)
    assert ending == _ends_on_answers()
    assert parses == [13], "the kept answers are read, the manifest's media are not"

    # A node the file does not hold yet: worked out and added, the others kept.
    png = MediaUrn.from_string("media:ext=png;image;png")
    held, ending = published_ends_of(cache_dir, manifest_file, manifest, held, nodes + [png])
    assert ending[png] == _media("media:ext=png;image;png")
    assert parses == [13, 13], "a node not answered yet is worked out"
    kept = json.loads(kept_file.read_text())["ends_on"]
    assert sorted(kept) == sorted(ENDS_ON_NODES + ("media:ext=png;image;png",)), kept
    assert kept["media:ext=jpeg|png;image"] is None, "a node that ends on nothing is kept as such"
    published_ends_of(cache_dir, manifest_file, unparsable, None, nodes + [png])
    assert parses == [13, 13], "every one of them is read back"

    # The manifest file changed, and now publishes both shapes of the image
    # node: the kept answers are not its own, and are worked out again and
    # replaced.
    more = dataclasses.replace(manifest, media=dict(manifest.media))
    more.media["media:ext=jpeg;image"] = 1
    more.media["media:ext=png;image"] = 1
    manifest_file.write_text(json.dumps(more.to_dict()))
    _, ending = published_ends_of(cache_dir, manifest_file, more, None, nodes)
    assert ending[MediaUrn.from_string("media:ext=jpeg|png;image")] == _media("media:ext=jpeg;image", "media:ext=png;image")
    assert parses == [13, 13, 13], "a manifest file that changed is read afresh"
    assert sorted(json.loads(kept_file.read_text())["ends_on"]) == sorted(ENDS_ON_NODES), "the kept answers are replaced"

    memory_dir = cache.version_dir(tmp_path / "memory", 13)
    memory_dir.mkdir(parents=True)
    _, ending = published_ends_of(memory_dir, None, manifest, None, nodes)
    assert ending == _ends_on_answers()
    assert not (memory_dir / cache.ENDS_ON_FILE).exists(), "nothing is kept for a manifest with no file"


# TEST7444: kept ends-on answers that cannot be read are an error naming
# their file and saying how to have them worked out again, never taken for
# answers or worked out again in silence: a file that does not parse, one that
# lacks a field, and one naming what is no media URN
def test_7444_corrupt_kept_ends_on_answers_are_an_error_naming_the_file(tmp_path):
    from capdag.fabric.registry import published_ends_of

    cache_dir = cache.version_dir(tmp_path, 13)
    manifest, manifest_file = _ends_on_manifest(cache_dir)
    kept_file = cache_dir / cache.ENDS_ON_FILE
    sha = json.loads((ENDS_ON_FIXTURES / "rs.json").read_text())["manifest_sha256"]
    for corrupt in (
        '{"manifest_sha256": "ab',
        json.dumps({"manifest_sha256": sha}),
        json.dumps({"manifest_sha256": sha, "ends_on": {"media:ext=pdf;pdf": ["not a media urn"]}}),
    ):
        kept_file.write_text(corrupt)
        with pytest.raises(CacheError) as exc_info:
            published_ends_of(cache_dir, manifest_file, manifest, None, _media(*ENDS_ON_NODES))
        message = str(exc_info.value)
        assert str(kept_file) in message, f"names the file: {message}"
        assert "corrupt" in message, message
        assert "remove the file, or run `capdag cache clear`" in message, message
        assert kept_file.read_text() == corrupt, "the file is left for whoever reads the error"


# TEST7445: every capdag library reads the ends-on answers any of them kept:
# each one's answers for the fixture nodes are read back, not worked out
# again, and are the same; and the answers this library keeps are the ones
# its fixture holds, byte for byte
def test_7445_every_library_reads_the_ends_on_answers_any_of_them_kept(tmp_path, monkeypatch):
    from capdag.fabric.registry import published_ends_of

    parses = _counting_published_media(monkeypatch)
    for library in MEDIA_INDEX_LIBRARIES:
        cache_dir = cache.version_dir(tmp_path / library, 13)
        manifest, manifest_file = _ends_on_manifest(cache_dir)
        (cache_dir / cache.ENDS_ON_FILE).write_bytes((ENDS_ON_FIXTURES / f"{library}.json").read_bytes())
        _, ending = published_ends_of(cache_dir, manifest_file, _with_unparsable(manifest), None, _media(*ENDS_ON_NODES))
        assert ending == _ends_on_answers(), f"the answers {library} kept"
    assert parses == [], "every library's answers are read back"

    cache_dir = cache.version_dir(tmp_path / "mine", 13)
    manifest, manifest_file = _ends_on_manifest(cache_dir)
    published_ends_of(cache_dir, manifest_file, manifest, None, _media(*ENDS_ON_NODES))
    assert (cache_dir / cache.ENDS_ON_FILE).read_text() == (ENDS_ON_FIXTURES / "py.json").read_text(), (
        "the Python library keeps the answers its fixture holds"
    )


# TEST7436: a live media definition says which way its feed runs: one with
# no direction, or another than in or out, is an error naming it; a live
# source is listed by live_source_defs and not by live_output_defs, a live
# output the other way round.
@pytest.mark.asyncio
async def test_7436_a_live_definition_says_which_way_its_feed_runs():
    record = "media:enc=utf8;fmt=json;record"

    def live(urn: str, metadata: dict) -> StoredMediaDef:
        return StoredMediaDef(
            urn=urn, media_type="application/x-live-feed-reference", title=f"{urn} feed", version=1, metadata=metadata
        )

    registry = FabricRegistry.new_for_test()
    registry.add_spec(live("media:live;quiet", {"content": record}))
    with pytest.raises(Exception) as refused:
        await registry.live_source_defs()
    assert "live media def 'media:live;quiet' says no direction its feed runs" in str(refused.value), str(refused.value)

    registry = FabricRegistry.new_for_test()
    registry.add_spec(live("media:live;sideways", {"direction": "both", "content": record}))
    with pytest.raises(Exception) as refused:
        await registry.live_output_defs()
    assert "both" in str(refused.value), str(refused.value)

    registry = FabricRegistry.new_for_test()
    registry.add_spec(live("media:audio;live;microphone", {"direction": "in", "content": "media:audio;audio-frames;pcm"}))
    registry.add_spec(live("media:live;socket", {"direction": "out", "content": record}))
    sources = [urn for urn, _, _ in await registry.live_source_defs()]
    outputs = [(urn, content) for urn, content, _ in await registry.live_output_defs()]
    assert [MediaUrn.from_string(urn) for urn in sources] == [MediaUrn.from_string("media:audio;live;microphone")], (
        "a live output is no source"
    )
    assert [(MediaUrn.from_string(urn), content) for urn, content in outputs] == [
        (MediaUrn.from_string("media:live;socket"), record)
    ], "a live source is no output"


# TEST7404: the media of the pinned manifest are read once to tell its live
# feeds and its file types: asking for the live feeds and the file types again,
# any number of times, reads none of them again. A manifest whose media changed
# is read again, once, and answers with its new feed.
@pytest.mark.asyncio
async def test_7404_the_live_feeds_of_a_manifest_are_read_from_it_once():
    registry = FabricRegistry.new_for_test()

    def feed(urn: str, content: str) -> StoredMediaDef:
        return StoredMediaDef(
            urn=urn,
            media_type="application/x-live-feed-reference",
            title=f"{urn} feed",
            version=1,
            metadata={"direction": "in", "content": content},
        )

    def content(urn: str, extensions=None) -> StoredMediaDef:
        return StoredMediaDef(urn=urn, media_type="audio/x-raw", title=urn, version=1, extensions=extensions)

    registry.add_spec(feed("media:audio;live;microphone", "media:audio;audio-frames;pcm"))
    registry.add_spec(content("media:audio;audio-frames;pcm"))
    registry.add_spec(content("media:enc=utf8;ext=csv;fmt=csv;list;record", ["csv"]))
    assert registry.media_index_reads == 0, "nothing has asked yet"

    for _ in range(5):
        assert len(await registry.live_source_defs()) == 1
        assert len(await registry.file_type_bookends()) == 1
    assert registry.media_index_reads == 1, "the manifest's media are read once"

    registry.add_spec(feed("media:live;market-quotes", "media:audio;audio-frames;pcm"))
    for _ in range(5):
        assert len(await registry.live_source_defs()) == 2, "the new feed is the manifest's"
    assert registry.media_index_reads == 2, "a manifest whose media changed is read again, once"


# TEST1974: the universal type `media:` is a definition like any other: under
# a versioned manifest it resolves at the definition version the manifest
# pins, and a manifest that does not hold it does not resolve it.
def test_1974_the_universal_type_resolves_at_its_pinned_defver(tmp_path):
    from capdag.fabric.registry import FabricRegistry, Manifest, NotFoundError

    registry = FabricRegistry.new_for_test(tmp_path)
    registry.manifest_version = 12
    registry.manifest = Manifest.empty(12)
    registry.manifest.media["media:"] = 2
    assert registry.media_defver_for("media:") == 2

    del registry.manifest.media["media:"]
    with pytest.raises(NotFoundError, match="media def 'media:' is not part of manifest v12"):
        registry.media_defver_for("media:")
