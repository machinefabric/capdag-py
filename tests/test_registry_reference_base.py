"""A cap may name a published media type refined by an absence (``!k``) or
leaving a key open (``?k``): the registry holds the published definition the
reference resolves to, and the cap keeps its own URN.

Tests use # TEST###: comments matching the Rust implementation for
cross-tracking.
"""

import json
import tempfile
from pathlib import Path

import httpx
import pytest

from capdag import CapUrn
from capdag.fabric import cache
from capdag.fabric.registry import (
    FabricLocations,
    NotFoundError,
    FabricRegistry,
    FabricRegistryError,
    Manifest,
    RegistryConfig,
    normalize_cap_urn,
    normalize_media_urn,
    publisher_layout_charter,
)
from capdag.urn.media_urn import MediaUrn
from tests.stub_registry import Answer, StubRegistry

JSON = "media:enc=utf8;fmt=json"
CONTENT = "media:enc=utf8;fmt=json;!ext"
ANY_SHAPE = "media:enc=utf8;fmt=json;?list;?record"
CAP = f'cap:in="{CONTENT}";out="{ANY_SHAPE}";reference-probe'


# TEST7211: a cap whose sides name the published media:enc=utf8;fmt=json
# refined by an absence (!ext) and by open keys (?list;?record) is held: its
# media footprint is that one definition, fetched at the version the manifest
# pins for it, and the cap keeps its URN as written.
@pytest.mark.asyncio
async def test_7211_a_cap_naming_a_published_type_refined_by_absence_is_held():
    cap_key = normalize_cap_urn(CAP)
    json_key = normalize_media_urn(JSON)
    cap_body = json.dumps({
        "urn": CAP, "version": 1, "title": "Reference probe", "aliases": ["reference-probe"],
        "args": [{"media_urn": CONTENT, "name": "input", "required": True,
                  "sources": [{"stdin": CONTENT}]}],
        "outputs": [{"media_urn": ANY_SHAPE, "name": "output", "output_description": "out"}],
    }).encode()
    media_body = json.dumps({
        "urn": JSON, "version": 1, "title": "JSON", "media_type": "application/json",
    }).encode()

    paths = {}

    def answer(path: str) -> Answer:
        if path == paths["cap"]:
            return Answer(body=cap_body)
        if path == paths["media"]:
            return Answer(body=media_body)
        return Answer(status=404)

    async with StubRegistry(answer) as stub:
        locations = FabricLocations.from_charter(publisher_layout_charter(stub.anchor))
        cap_url = locations.definition("caps", cache.key_hash(cap_key), 1)
        media_url = locations.definition("media", cache.key_hash(json_key), 1)
        paths["cap"] = cap_url[len(stub.anchor):]
        paths["media"] = media_url[len(stub.anchor):]

        manifest = Manifest.empty(12)
        manifest.caps[cap_key] = 1
        manifest.media[json_key] = 1
        registry = FabricRegistry(
            Path(tempfile.mkdtemp(prefix="capdag-reference-base-")),
            RegistryConfig().with_anchor(stub.anchor),
            publisher_layout_charter(stub.anchor),
            httpx.AsyncClient(timeout=10.0),
            12,
            manifest,
        )

        held = await registry.get_cap(cap_key)
        assert held.urn.in_spec() == MediaUrn.from_string(CONTENT).to_string()
        assert held.urn.out_spec() == MediaUrn.from_string(ANY_SHAPE).to_string()
        assert [shape for _, shape in registry._collect_referenced_media_urns(held)] == [json_key]

        # Each side's type is drawn with the title of the definition it resolves to.
        for side in (CONTENT, ANY_SHAPE):
            assert registry.get_cached_media_def(side).title == "JSON", side
        assert stub.requests_for(media_url) == 1, "the base definition is fetched once"
        assert sum(stub.requests.values()) == 2, "the cap and its one media definition"


PROSE = "media:enc=utf8;text=prose"
PIP_REQUIREMENTS = "media:enc=utf8;text=pip-requirements"
TEXT_CONTENT = "media:enc=utf8;text=prose|pip-requirements;!ext"
SET_CAP = f'cap:in="{TEXT_CONTENT}";out="{JSON}";set-probe'
TITLES = {PROSE: "Prose", PIP_REQUIREMENTS: "Pip Requirements", JSON: "JSON"}


def _set_probe_body() -> bytes:
    return json.dumps({
        "urn": SET_CAP, "version": 1, "title": "Set probe", "aliases": ["set-probe"],
        "args": [{"media_urn": TEXT_CONTENT, "name": "input", "required": True,
                  "sources": [{"stdin": TEXT_CONTENT}]}],
        "outputs": [{"media_urn": JSON, "name": "output", "output_description": "out"}],
    }).encode()


async def _with_set_probe(listed, check):
    """Serve the set probe and every media definition in TITLES; the manifest
    names the cap and the definitions ``listed``. ``check`` runs against the
    registry and the stub."""
    cap_key = normalize_cap_urn(SET_CAP)
    bodies = {}

    def answer(path: str) -> Answer:
        body = bodies.get(path)
        return Answer(body=body) if body is not None else Answer(status=404)

    async with StubRegistry(answer) as stub:
        locations = FabricLocations.from_charter(publisher_layout_charter(stub.anchor))
        bodies[locations.definition("caps", cache.key_hash(cap_key), 1)[len(stub.anchor):]] = _set_probe_body()
        for urn, title in TITLES.items():
            url = locations.definition("media", cache.key_hash(normalize_media_urn(urn)), 1)
            bodies[url[len(stub.anchor):]] = json.dumps({
                "urn": urn, "version": 1, "title": title, "media_type": "text/plain",
            }).encode()
        manifest = Manifest.empty(12)
        manifest.caps[cap_key] = 1
        for urn in listed:
            manifest.media[normalize_media_urn(urn)] = 1
        registry = FabricRegistry(
            Path(tempfile.mkdtemp(prefix="capdag-reference-set-")),
            RegistryConfig().with_anchor(stub.anchor),
            publisher_layout_charter(stub.anchor),
            httpx.AsyncClient(timeout=10.0),
            12,
            manifest,
        )
        await check(registry, stub, cap_key)


# TEST7350: a cap naming a set of values (prose or pip requirements content)
# is held with the definition of each shape of its base: the registry fetches
# the prose and the pip requirements definitions, each once, and the cap keeps
# its URN as written.
@pytest.mark.asyncio
async def test_7350_a_cap_naming_a_set_of_values_is_held_with_each_shape():
    async def check(registry, stub, cap_key):
        held = await registry.get_cap(cap_key)
        assert held.urn.in_spec() == MediaUrn.from_string(TEXT_CONTENT).to_string()
        shapes = sorted(shape for _, shape in registry._collect_referenced_media_urns(held))
        assert shapes == sorted(normalize_media_urn(u) for u in (PROSE, PIP_REQUIREMENTS, JSON))
        assert registry.get_cached_media_def(PROSE).title == "Prose"
        assert registry.get_cached_media_def(PIP_REQUIREMENTS).title == "Pip Requirements"
        assert sum(stub.requests.values()) == 4, "the cap and its three media definitions, each once"

    await _with_set_probe([PROSE, PIP_REQUIREMENTS, JSON], check)


# TEST7351: a manifest holding the prose definition and not the pip
# requirements one refuses a cap naming both, naming the shape it lacks.
@pytest.mark.asyncio
async def test_7351_a_shape_the_manifest_lacks_is_refused_by_name():
    async def check(registry, stub, cap_key):
        reference = MediaUrn.from_string(TEXT_CONTENT).to_string()
        with pytest.raises(NotFoundError) as refused:
            await registry.get_cap(cap_key)
        assert str(refused.value) == (
            f"cap '{cap_key}' references media URN '{reference}', "
            f"whose shape '{PIP_REQUIREMENTS}' is not in manifest v12"
        )
        with pytest.raises(NotFoundError):
            registry.get_cached_cap(cap_key)

    await _with_set_probe([PROSE, JSON], check)


# TEST8490: a media URN naming a set of values resolves, from the cache, to
# the definition of each shape of its base, in the shapes' order, and is
# titled by each joined with " or ", as the publisher titles a cap side; a
# URN naming one kind is titled by its one definition.
@pytest.mark.asyncio
async def test_8490_a_set_of_values_is_titled_by_each_shape():
    async def check(registry, stub, cap_key):
        await registry.get_cap(cap_key)
        defs = [definition.urn for definition in registry.get_cached_shape_defs(TEXT_CONTENT)]
        assert defs == [PIP_REQUIREMENTS, PROSE]
        assert registry.get_cached_media_title(TEXT_CONTENT) == "Pip Requirements or Prose"
        assert registry.get_cached_media_title(PROSE) == "Prose"
        with pytest.raises(FabricRegistryError):
            registry.get_cached_media_title("media:enc=utf8;text=prose|absent-kind")

    await _with_set_probe([PROSE, PIP_REQUIREMENTS, JSON], check)
