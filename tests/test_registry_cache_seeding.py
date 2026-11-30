"""The registry's cache seeders: what they key each definition under, and
what they refuse. Mirrors capdag-rs src/fabric/registry.rs
``cache_seeding_tests``."""

import pytest

from capdag import Cap, CapUrn
from capdag.fabric.dim import DimTag, StoredDim, StoredDimValue
from capdag.fabric.registry import (
    FabricRegistry,
    ParseError,
    StoredAlias,
    StoredMediaDef,
    ValidationError,
)


def _alias(name: str) -> StoredAlias:
    return StoredAlias(name=name, target="media:enc=utf8;ext=txt", version=3)


def _dim(name: str) -> StoredDim:
    return StoredDim(
        name=name,
        version=2,
        title="Language",
        documentation="## Language",
        values=[StoredDimValue(name="en", title="EN", tags=[DimTag("language", "en")], documentation=None)],
    )


def _media_def(urn: str) -> StoredMediaDef:
    return StoredMediaDef(urn=urn, media_type="text/plain", title="Text")


# TEST7301: inserting one alias whose name is not an alias name is refused,
# naming it, with nothing cached or listed; a valid name is held, and listed
# in the manifest at its version, under its normalized name.
def test_7301_insert_alias_refuses_an_invalid_name_and_keys_the_normalized_name():
    registry = FabricRegistry.new_for_test()
    with pytest.raises(ValidationError, match="'a:b'"):
        registry.insert_cached_alias_for_test(_alias("a:b"))
    assert "a:b" not in registry.cached_aliases
    assert "a:b" not in registry.manifest.aliases

    registry.insert_cached_alias_for_test(_alias("Shout"))
    assert [(key, held.name) for key, held in registry.cached_aliases.items()] == [("shout", "shout")]
    assert registry.alias_defver_for("shout") == 3
    assert registry.resolve_alias_cached("SHOUT") == "media:enc=utf8;ext=txt"


# TEST7302: a cap added to the cache is held, and listed in the manifest at
# the pinned version, under its URN's canonical text, however the URN was
# written.
def test_7302_a_cap_is_keyed_by_its_urns_canonical_text():
    registry = FabricRegistry.new_for_test()
    written = 'cap:shout;out="media:enc=utf8";in="media:enc=utf8"'
    urn = CapUrn.from_string(written)
    canonical = urn.to_string()
    assert canonical != written, "the URN is written non-canonically"
    registry.add_caps_to_cache([Cap(urn, "Shout", ["shout"])])
    assert registry.cached_caps[canonical].version == registry.manifest_version
    assert registry.cap_defver_for(written) == registry.manifest_version


# TEST7303: a media definition whose URN does not parse is refused, naming
# it, and nothing is cached.
def test_7303_insert_media_def_refuses_an_unparseable_urn():
    registry = FabricRegistry.new_for_test()
    before = dict(registry.cached_specs)
    with pytest.raises(ParseError, match="'not a urn'"):
        registry.add_spec(_media_def("not a urn"))
    assert registry.cached_specs == before

    urn = "media:enc=utf8;ext=txt;seeded"
    registry.add_spec(_media_def(urn))
    assert registry.get_cached_media_def(urn).version == registry.manifest_version


# TEST7304: a dim whose name is not a dim name is refused, naming it, and
# nothing is cached or listed.
@pytest.mark.parametrize("bad", ["Language", "lang uage", "1language"])
def test_7304_insert_dim_refuses_an_invalid_name(bad):
    registry = FabricRegistry.new_for_test()
    with pytest.raises(ValidationError, match=f"'{bad}'"):
        registry.insert_cached_dim_for_test(_dim(bad))
    assert registry.get_cached_dim(bad) is None
    assert bad not in registry.manifest.dims

    registry.insert_cached_dim_for_test(_dim("language"))
    assert registry.get_cached_dim("language").version == 2
    assert registry.dim_defver_for("language") == 2
