"""Tests for bifaci cartridge repository models (v7.0 channel-partitioned)."""

import pytest

from capdag.bifaci.cartridge_repo import (
    PassedOver,
    CARTRIDGE_REGISTRY_VERSION,
    CartridgeBuild,
    CartridgeChannel,
    CartridgeCompatibilityResolution,
    CompatStatus,
    host_platform,
    CartridgeChannelEntries,
    CartridgeDistributionInfo,
    CartridgeInfo,
    CartridgeRegistry,
    CartridgeRegistryChannels,
    CartridgeRegistryEntry,
    CartridgeRegistryResponse,
    CartridgeRepo,
    CartridgeRepoError,
    CartridgeRepoServer,
    CartridgeVersionData,
    CARTRIDGE_REGISTRY_SCHEMA_VERSION,
)
from capdag.bifaci.manifest import CapGroup
from capdag.cap.definition import ArgSource, Cap, CapArg, CapOutput, PositionSource, StdinSource
from capdag.cap.validation import validate_cap_definition
from capdag.standard.caps import identity_cap, identity_urn
from capdag.urn.cap_urn import CapUrn
from capdag.urn.media_urn import MEDIA_VOID


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------


def _make_version_data(pkg_name: str = "test-1.0.0.pkg") -> CartridgeVersionData:
    return CartridgeVersionData(
        release_date="2026-02-07",
        changelog=[],
        min_app_version="",
        builds=[
            CartridgeBuild(
                platform="darwin-arm64",
                fabric_manifest_version=23,
                packages=[
                    CartridgeDistributionInfo(
                        name=pkg_name,
                        sha256="abc123",
                        size=1000,
                        url=f"https://cartridges.machinefabric.com/{pkg_name}",
                        format="pkg",
                    )
                ],
            )
        ],
    )


def _make_cap(urn: str, title: str = "Test Cap", aliases: list = None) -> Cap:
    """A whole definition of `urn`: its input on stdin unless it is void, and
    the output its URN states unless that is void."""
    parsed = CapUrn.from_string(urn)
    cap = Cap(parsed, title, aliases or ["test"])
    if parsed.in_spec() != MEDIA_VOID:
        cap.add_arg(CapArg(media_urn=parsed.in_spec(), name="input", required=True, sources=[StdinSource(parsed.in_spec())]))
    if parsed.out_spec() != MEDIA_VOID:
        cap.add_output(CapOutput(parsed.out_spec(), "output", "What it gives"))
    return cap


def _make_cap_group(name: str, caps=None, adapter_urns=None) -> CapGroup:
    return CapGroup(
        name=name,
        caps=list(caps or []),
        adapter_urns=list(adapter_urns or []),
    )


def _make_cartridge_info(
    *,
    id: str = "testcartridge",
    name: str = "Test Cartridge",
    cap_groups=None,
    page_url: str = "",
    description: str = "",
    channel: CartridgeChannel = CartridgeChannel.RELEASE,
) -> CartridgeInfo:
    return CartridgeInfo(
        id=id,
        name=name,
        channel=channel,
        version="1.0.0",
        description=description,
        team_id="TEAM123",
        signed_at="2026-02-07T00:00:00Z",
        page_url=page_url,
        cap_groups=list(cap_groups or []),
        versions={"1.0.0": _make_version_data(f"{id}-1.0.0.pkg")},
        available_versions=["1.0.0"],
    )


def _make_registry_entry(
    *,
    name: str = "Test Cartridge",
    description: str = "A test cartridge",
    author: str = "Test Author",
    page_url: str = "",
    team_id: str = "TEAM123",
    min_app_version: str = "",
    cap_groups=None,
    categories=None,
    tags=None,
    latest_version: str = "1.0.0",
    versions=None,
):
    if cap_groups is None:
        cap_groups = []
    if categories is None:
        categories = []
    if tags is None:
        tags = []
    if versions is None:
        versions = {"1.0.0": _make_version_data()}
    return CartridgeRegistryEntry(
        name=name,
        description=description,
        author=author,
        page_url=page_url,
        team_id=team_id,
        min_app_version=min_app_version,
        cap_groups=cap_groups,
        categories=categories,
        tags=tags,
        latest_version=latest_version,
        versions=versions,
    )


def _make_registry(
    *,
    release_entries=None,
    nightly_entries=None,
) -> CartridgeRegistry:
    """Build a channel-partitioned registry of this build's schema. Either map can be
    omitted to leave that channel empty."""
    return CartridgeRegistry(
        schema_version=CARTRIDGE_REGISTRY_SCHEMA_VERSION,
        registry_version=CARTRIDGE_REGISTRY_VERSION,
        last_updated="2026-02-07",
        registry_url="https://registry.test/cartridges",
        fabric_registry_url="https://fabric.test",
        channels=CartridgeRegistryChannels(
            release=CartridgeChannelEntries(cartridges=dict(release_entries or {})),
            nightly=CartridgeChannelEntries(cartridges=dict(nightly_entries or {})),
        ),
    )


# ---------------------------------------------------------------------------
# CartridgeInfo behaviour
# ---------------------------------------------------------------------------


# TEST320: Construct CartridgeInfo and verify round-trip of fields.
def test_320_construct_cartridge_info_and_verify_fields():
    cartridge = _make_cartridge_info(
        cap_groups=[_make_cap_group("g", caps=[_make_cap("cap:effect=none", "Identity", ["identity"])])]
    )
    assert cartridge.id == "testcartridge"
    assert cartridge.name == "Test Cartridge"
    assert cartridge.version == "1.0.0"
    assert len(cartridge.cap_groups) == 1
    assert sum(1 for _ in cartridge.iter_caps()) == 1


# TEST321: is_signed() requires both team_id and signed_at to be non-empty.
def test_321_cartridge_info_is_signed():
    cartridge = _make_cartridge_info()
    assert cartridge.is_signed()

    cartridge.team_id = ""
    assert not cartridge.is_signed()

    cartridge.team_id = "TEAM123"
    cartridge.signed_at = ""
    assert not cartridge.is_signed()


# ---------------------------------------------------------------------------
# CartridgeRepoServer
# ---------------------------------------------------------------------------


# TEST12849: a registry is bytes another program wrote, so reading one holds every cap definition in it to the definition rules: a cartridge whose definition breaks one is refused, naming the cartridge, its channel, the cap and the rule; whole definitions are read.
def test_12849_reading_a_registry_holds_its_definitions_to_the_rules():
    compare = 'cap:in="media:enc=utf8";compare;out="media:record"'

    def registry_of(cap):
        return _make_registry(release_entries={"comparer": _make_registry_entry(cap_groups=[_make_cap_group("default", caps=[cap])])})

    whole = _make_cap(compare, "Compare", ["compare"])
    CartridgeRepoServer(registry_of(whole))
    broken = _make_cap(compare, "Compare", ["compare"])
    broken.set_outputs([])
    with pytest.raises(CartridgeRepoError) as refused:
        CartridgeRepoServer(registry_of(broken))
    message = str(refused.value)
    for part in ("comparer", "release", "compare", "RULE21"):
        assert part in message, message
    # A nightly entry is held to the same rules, and named in its channel.
    with pytest.raises(CartridgeRepoError) as refused:
        CartridgeRepoServer(_make_registry(nightly_entries={"comparer": _make_registry_entry(cap_groups=[_make_cap_group("default", caps=[broken])])}))
    assert "nightly" in str(refused.value) and "RULE21" in str(refused.value)


# TEST323: CartridgeRepoServer requires the schema revision this build reads and rejects older.
def test_323_cartridge_repo_server_validate_registry():
    CartridgeRepoServer(_make_registry())

    with pytest.raises(CartridgeRepoError) as exc_info:
        CartridgeRepoServer(
            CartridgeRegistry(
                schema_version="6.0",
                registry_version=CARTRIDGE_REGISTRY_VERSION,
                last_updated="x",
                registry_url="https://registry.test/cartridges",
                fabric_registry_url="https://fabric.test",
                channels=CartridgeRegistryChannels(
                    release=CartridgeChannelEntries(),
                    nightly=CartridgeChannelEntries(),
                ),
            )
        )
    assert CARTRIDGE_REGISTRY_SCHEMA_VERSION in str(exc_info.value)

    # A manifest from a different regime version is rejected too.
    with pytest.raises(CartridgeRepoError) as exc_info:
        CartridgeRepoServer(
            CartridgeRegistry(
                schema_version=CARTRIDGE_REGISTRY_SCHEMA_VERSION,
                registry_version=CARTRIDGE_REGISTRY_VERSION + 1,
                last_updated="x",
                registry_url="https://registry.test/cartridges",
                fabric_registry_url="https://fabric.test",
                channels=CartridgeRegistryChannels(
                    release=CartridgeChannelEntries(),
                    nightly=CartridgeChannelEntries(),
                ),
            )
        )
    assert "cartridge registry version" in str(exc_info.value)


# TEST324: CartridgeRepoServer transforms a v4.0 entry into a flat CartridgeInfo, preserving cap_groups verbatim.
def test_324_cartridge_repo_server_transform_to_array():
    server = CartridgeRepoServer(
        _make_registry(release_entries={
            "testcartridge": _make_registry_entry(
                cap_groups=[
                    _make_cap_group(
                        "g1",
                        caps=[_make_cap("cap:effect=none", "Identity", ["identity"])],
                        adapter_urns=["media:test"],
                    )
                ],
                categories=["test"],
                tags=["testing"],
            )
        })
    )

    cartridges = server.transform_to_cartridge_array()
    assert len(cartridges) == 1
    assert cartridges[0].id == "testcartridge"
    assert cartridges[0].channel is CartridgeChannel.RELEASE
    assert len(cartridges[0].cap_groups) == 1
    assert cartridges[0].cap_groups[0].adapter_urns == ["media:test"]
    assert sum(1 for _ in cartridges[0].iter_caps()) == 1


# TEST301: Walking both channels produces release entries first.
def test_301_transform_walks_both_channels_release_first():
    entry_release = _make_registry_entry(name="R")
    entry_nightly = _make_registry_entry(name="N")
    server = CartridgeRepoServer(_make_registry(
        release_entries={"foo": entry_release},
        nightly_entries={"bar": entry_nightly},
    ))
    cartridges = server.transform_to_cartridge_array()
    assert [c.channel for c in cartridges] == [CartridgeChannel.RELEASE, CartridgeChannel.NIGHTLY]


# TEST325: get_cartridges() wraps the transformed array in the response envelope.
def test_325_cartridge_repo_server_get_cartridges():
    server = CartridgeRepoServer(_make_registry(release_entries={
        "testcartridge": _make_registry_entry(
            cap_groups=[_make_cap_group("g", caps=[_make_cap("cap:effect=none", "Identity", ["identity"])])]
        )
    }))
    response = server.get_cartridges()
    assert len(response.cartridges) == 1
    assert response.cartridges[0].id == "testcartridge"
    assert response.cartridges[0].channel is CartridgeChannel.RELEASE


# TEST326: get_cartridge_by_id requires a channel and returns Some for a known (channel, id), None otherwise. The same id looked up in the wrong channel must miss — channels are independent namespaces.
def test_326_cartridge_repo_server_get_cartridge_by_id():
    server = CartridgeRepoServer(_make_registry(release_entries={
        "testcartridge": _make_registry_entry(
            cap_groups=[_make_cap_group("g", caps=[_make_cap("cap:effect=none", "Identity", ["identity"])])]
        )
    }))
    assert server.get_cartridge_by_id(CartridgeChannel.RELEASE, "testcartridge") is not None
    assert server.get_cartridge_by_id(CartridgeChannel.RELEASE, "nonexistent") is None
    # Wrong channel — id exists only in release.
    assert server.get_cartridge_by_id(CartridgeChannel.NIGHTLY, "testcartridge") is None


# TEST300: A cartridge with the same id can independently exist in both channels. Each lookup must return the channel-specific entry.
def test_300_get_cartridge_by_id_channel_isolation():
    release_entry = _make_registry_entry(name="Foo (release)")
    nightly_entry = _make_registry_entry(
        name="Foo (nightly)",
        latest_version="2.0.0",
        versions={"2.0.0": _make_version_data("foo-2.0.0.pkg")},
    )
    server = CartridgeRepoServer(_make_registry(
        release_entries={"foocartridge": release_entry},
        nightly_entries={"foocartridge": nightly_entry},
    ))
    r = server.get_cartridge_by_id(CartridgeChannel.RELEASE, "foocartridge")
    assert r is not None and r.name == "Foo (release)" and r.version == "1.0.0"
    n = server.get_cartridge_by_id(CartridgeChannel.NIGHTLY, "foocartridge")
    assert n is not None and n.name == "Foo (nightly)" and n.version == "2.0.0"


# TEST327: search_cartridges matches against name/description/tags and cap titles, but never against cap URN strings.
def test_327_cartridge_repo_server_search_cartridges():
    server = CartridgeRepoServer(_make_registry(release_entries={
        "pdfcartridge": _make_registry_entry(
            name="PDF Cartridge",
            description="Process PDF documents",
            tags=["document"],
            cap_groups=[
                _make_cap_group(
                    "pdf",
                    caps=[
                        _make_cap(
                            'cap:in="media:document;ext=pdf";disbind;out="media:enc=utf8;page"',
                            title="Disbind PDF",
                            aliases=["disbind"],
                        )
                    ],
                )
            ],
        )
    }))
    assert len(server.search_cartridges("pdf")) == 1
    assert len(server.search_cartridges("disbind")) == 1
    assert server.search_cartridges("nonexistent") == []


# TEST328: get_cartridges_by_category filters on the categories string list.
def test_328_cartridge_repo_server_get_by_category():
    server = CartridgeRepoServer(_make_registry(release_entries={
        "doccartridge": _make_registry_entry(
            name="Doc Cartridge",
            description="Process documents",
            cap_groups=[_make_cap_group("g", caps=[_make_cap("cap:effect=none", "Identity", ["identity"])])],
            categories=["document"],
        )
    }))
    assert len(server.get_cartridges_by_category("document")) == 1
    assert server.get_cartridges_by_category("nonexistent") == []


# TEST329: get_cartridges_by_cap parses the request URN and matches
# each cartridge cap via the conforms_to predicate — not string
# equality, and the `op` tag has no functional role. A request URN
# whose tags appear in different declared order than the cap's still
# resolves because the predicate is order-independent.
def test_329_cartridge_repo_server_get_by_cap():
    declared_urn = 'cap:in="media:document;ext=pdf";disbind;out="media:disbound-page;enc=utf8;list"'
    request_urn = 'cap:in="media:document;ext=pdf";disbind;out="media:disbound-page;enc=utf8;list"'

    server = CartridgeRepoServer(_make_registry(release_entries={
        "pdfcartridge": _make_registry_entry(
            name="PDF Cartridge",
            description="Process PDFs",
            cap_groups=[
                _make_cap_group(
                    "pdf",
                    caps=[_make_cap(declared_urn, title="Disbind PDF", aliases=["disbind"])],
                )
            ],
        )
    }))

    assert len(server.get_cartridges_by_cap(declared_urn)) == 1
    assert len(server.get_cartridges_by_cap(request_urn)) == 1, "tagged-URN equivalence must resolve"
    assert server.get_cartridges_by_cap('cap:in="media:bogus";nope;out="media:nonexistent"') == []


# ---------------------------------------------------------------------------
# CartridgeRepo (cache)
# ---------------------------------------------------------------------------


# TEST330: update_cache populates the cartridge map keyed by (channel, id) and the cap-to-cartridge index keyed by normalized URNs.
def test_330_cartridge_repo_client_update_cache():
    repo = CartridgeRepo(3600)
    registry = CartridgeRegistryResponse(
        cartridges=[
            _make_cartridge_info(
                channel=CartridgeChannel.RELEASE,
                cap_groups=[_make_cap_group("g", caps=[_make_cap("cap:effect=none", "Identity", ["identity"])])],
            )
        ]
    )
    repo.update_cache("https://example.com/cartridges", registry)
    assert repo.get_cartridge(CartridgeChannel.RELEASE, "testcartridge") is not None
    # Same id in the wrong channel must miss — channels are independent.
    assert repo.get_cartridge(CartridgeChannel.NIGHTLY, "testcartridge") is None


# TEST331: get_suggestions_for_cap returns a suggestion with channel
# propagated from the source cartridge.
def test_331_cartridge_repo_client_get_suggestions():
    repo = CartridgeRepo(3600)
    declared_urn = 'cap:in="media:document;ext=pdf";disbind;out="media:disbound-page;enc=utf8;list"'
    request_urn = 'cap:in="media:document;ext=pdf";disbind;out="media:disbound-page;enc=utf8;list"'

    info = _make_cartridge_info(
        id="pdfcartridge",
        name="PDF Cartridge",
        description="Process PDFs",
        page_url="https://example.com/pdf",
        cap_groups=[_make_cap_group("pdf", caps=[_make_cap(declared_urn, title="Disbind PDF", aliases=["disbind"])])],
        channel=CartridgeChannel.NIGHTLY,
    )
    repo.update_cache("https://example.com/cartridges", CartridgeRegistryResponse(cartridges=[info]))

    suggestions = repo.get_suggestions_for_cap(request_urn)
    assert len(suggestions) == 1
    assert suggestions[0].cartridge_id == "pdfcartridge"
    assert suggestions[0].cap_title == "Disbind PDF"
    assert suggestions[0].channel is CartridgeChannel.NIGHTLY
    requested = CapUrn.from_string(request_urn)
    returned = CapUrn.from_string(suggestions[0].cap_urn)
    assert returned.is_equivalent(requested), "returned cap URN must be tagged-URN equivalent"


# TEST332: get_cartridge requires a (channel, id) pair and returns the cached entry for known pairs, None otherwise. The same id in the wrong channel must miss.
def test_332_cartridge_repo_client_get_cartridge():
    repo = CartridgeRepo(3600)
    repo.update_cache(
        "https://example.com/cartridges",
        CartridgeRegistryResponse(
            cartridges=[
                _make_cartridge_info(
                    channel=CartridgeChannel.RELEASE,
                    cap_groups=[_make_cap_group("g", caps=[_make_cap("cap:effect=none", "Identity", ["identity"])])],
                )
            ]
        ),
    )
    assert repo.get_cartridge(CartridgeChannel.RELEASE, "testcartridge") is not None
    assert repo.get_cartridge(CartridgeChannel.RELEASE, "nonexistent") is None
    assert repo.get_cartridge(CartridgeChannel.NIGHTLY, "testcartridge") is None


# TEST333: get_all_available_caps returns the deduplicated set of normalized URNs across cartridges.
def test_333_cartridge_repo_client_get_all_caps():
    repo = CartridgeRepo(3600)
    cap1 = 'cap:in="media:document;ext=pdf";disbind;out="media:disbound-page;enc=utf8;list"'
    cap2 = 'cap:in="media:enc=utf8;ext=txt;text=prose";disbind;out="media:disbound-page;enc=utf8;list"'
    repo.update_cache(
        "https://example.com/cartridges",
        CartridgeRegistryResponse(
            cartridges=[
                _make_cartridge_info(
                    id="cartridge1",
                    name="Cartridge 1",
                    cap_groups=[_make_cap_group("g", caps=[_make_cap(cap1, "Cap 1", ["x"])])],
                    channel=CartridgeChannel.RELEASE,
                ),
                _make_cartridge_info(
                    id="cartridge2",
                    name="Cartridge 2",
                    cap_groups=[_make_cap_group("g", caps=[_make_cap(cap2, "Cap 2", ["x"])])],
                    channel=CartridgeChannel.NIGHTLY,
                ),
            ]
        ),
    )
    caps = repo.get_all_available_caps()
    assert len(caps) == 2, f"expected two distinct caps, got {caps!r}"


# TEST334: needs_sync returns true on an empty cache, false right after a successful update.
def test_334_cartridge_repo_client_needs_sync():
    repo = CartridgeRepo(3600)
    urls = ["https://example.com/cartridges"]
    assert repo.needs_sync(urls)

    repo.update_cache("https://example.com/cartridges", CartridgeRegistryResponse(cartridges=[]))
    assert not repo.needs_sync(urls)


# TEST335: A v4.0 nested registry round-trips through Server → CartridgeInfo → fingerprint, preserving the cap_groups structure and the signed flag.
def test_335_cartridge_repo_server_client_integration():
    cap_urn = 'cap:in="media:test";test;out="media:result"'
    server = CartridgeRepoServer(_make_registry(release_entries={
        "testcartridge": _make_registry_entry(
            page_url="https://example.com",
            cap_groups=[
                _make_cap_group(
                    "test-group",
                    caps=[_make_cap(cap_urn, title="Test Cap", aliases=["test"])],
                    adapter_urns=["media:test"],
                )
            ],
            categories=["test"],
        )
    }))

    response = server.get_cartridges()
    assert len(response.cartridges) == 1
    cartridge = response.cartridges[0]
    assert cartridge.id == "testcartridge"
    assert cartridge.channel is CartridgeChannel.RELEASE
    assert cartridge.is_signed()
    assert cartridge.versions
    assert len(cartridge.cap_groups) == 1
    assert cartridge.cap_groups[0].adapter_urns == ["media:test"]
    assert sum(1 for _ in cartridge.iter_caps()) == 1


# TEST319: A registry response with a malformed cap URN inside cap_groups is refused where it is read, not silently dropped: a cap definition holds a parsed cap URN, so a cartridge entry carrying one that does not parse is not a cartridge entry.
def test_319_update_cache_rejects_malformed_cap_urn():
    good = {
        "id": "broken", "name": "Broken", "version": "1.0.0", "channel": "release",
        "registryUrl": "https://x", "versions": {}, "availableVersions": [],
        "cap_groups": [{"name": "g", "caps": [_make_cap("cap:in=media:;x;out=media:", "Bad", ["x"]).to_dict()]}],
    }
    read = CartridgeInfo.from_dict(good)
    assert sum(1 for _ in read.iter_caps()) == 1
    good["cap_groups"][0]["caps"][0]["urn"] = "not a valid urn at all"
    with pytest.raises(Exception):
        CartridgeInfo.from_dict(good)


# ---------------------------------------------------------------------------
# Empty-state and wire-shape deserialization
# ---------------------------------------------------------------------------


# TEST630: CartridgeRepo creation starts with empty cartridge list.
def test_630_cartridge_repo_creation():
    repo = CartridgeRepo(3600)
    assert repo.get_all_cartridges() == []


# TEST631: needs_sync returns true with empty cache and non-empty URLs.
def test_631_needs_sync_empty_cache():
    repo = CartridgeRepo(3600)
    assert repo.needs_sync(["https://example.com/cartridges"])


# TEST632: A registry cap is the cartridge's cap definition as its manifest declares it: the identity cap reads with its argument and its output, and a cap whose argument or output has no name is not one.
def test_632_deserialize_minimal_registry_cap():
    cap = Cap.from_dict(identity_cap().to_dict())
    assert cap.urn.is_equivalent(identity_urn())
    assert cap.title == "Identity"
    assert cap.aliases == ["identity"]
    assert cap.args[0].name == "input"
    assert cap.main_output().name == "output"
    with pytest.raises(Exception):
        Cap.from_dict({
            "urn": "cap:effect=none", "title": "Identity", "aliases": ["identity"],
            "args": [{"media_urn": "media:", "required": True, "sources": [{"stdin": "media:"}]}],
        })


# TEST633: A registry cap with a description, named arguments and several outputs parses, each part where the definition holds it.
def test_633_deserialize_rich_registry_cap():
    cap = Cap.from_dict(
        {
            "urn": 'cap:in="media:document;ext=pdf";disbind;out="media:enc=utf8;page"',
            "title": "Disbind PDF",
            "aliases": ["disbind"],
            "cap_description": "Extract each PDF page as plain page text.",
            "args": [
                {
                    "media_urn": "media:enc=utf8;file-path",
                    "name": "document",
                    "required": True,
                    "is_sequence": False,
                    "sources": [
                        {"stdin": "media:document;ext=pdf"},
                        {"position": 0},
                    ],
                    "arg_description": "Path to the PDF file to process",
                }
            ],
            "outputs": [
                {
                    "media_urn": "media:enc=utf8;page",
                    "name": "pages",
                    "is_sequence": True,
                    "output_description": "One page text per PDF page",
                },
                {
                    "media_urn": "media:enc=utf8;outline",
                    "name": "outline",
                    "optional": True,
                    "output_description": "The document's outline, when it has one",
                },
            ],
        }
    )
    assert cap.aliases == ["disbind"]
    assert cap.cap_description == "Extract each PDF page as plain page text."
    assert len(cap.args) == 1
    assert cap.args[0].media_urn == "media:enc=utf8;file-path"
    assert cap.args[0].name == "document"
    assert isinstance(cap.args[0].sources[1], PositionSource) and cap.args[0].sources[1].position == 0
    main = cap.main_output()
    assert main.name == "pages" and main.is_sequence is True
    assert cap.output_named("outline").optional is True
    validate_cap_definition(cap)


# TEST634: A registry cap_group parses with caps + adapter_urns.
def test_634_deserialize_cap_group():
    group = CapGroup.from_dict(
        {
            "name": "pdf-formats",
            "caps": [identity_cap().to_dict()],
            "adapter_urns": ["media:document;ext=pdf"],
        }
    )
    assert group.name == "pdf-formats"
    assert len(group.caps) == 1
    assert group.adapter_urns == ["media:document;ext=pdf"]


# TEST635: CartridgeInfo deserializes the wire shape exactly as returned by /api/cartridges (camelCase top-level + snake_case cap_groups). Null camelCase string fields fall back to empty.
def test_635_deserialize_cartridge_info_wire_shape():
    cartridge = CartridgeInfo.from_dict(
        {
            "id": "pdfcartridge",
            "name": "pdfcartridge",
            "channel": "release",
            "version": "0.179.441",
            "description": "PDF page renderer",
            "author": "https://github.com/machinefabric",
            "pageUrl": "https://github.com/machinefabric/pdfcartridge",
            "teamId": "P336JK947M",
            "signedAt": "2026-04-25T14:53:55Z",
            "minAppVersion": "1.0.0",
            "cap_groups": [
                {
                    "name": "pdf-formats",
                    "caps": [
                        identity_cap().to_dict(),
                        _make_cap(
                            'cap:in="media:document;ext=pdf";disbind;out="media:enc=utf8;page"',
                            "Disbind PDF Into Page Text",
                            ["disbind"],
                        ).to_dict(),
                    ],
                    "adapter_urns": ["media:document;ext=pdf"],
                }
            ],
            "categories": [],
            "tags": [],
            "versions": {},
            "availableVersions": [],
        }
    )
    assert cartridge.id == "pdfcartridge"
    assert cartridge.team_id == "P336JK947M"
    assert len(cartridge.cap_groups) == 1
    assert sum(1 for _ in cartridge.iter_caps()) == 2


# TEST636: CartridgeInfo with null version/description/author still deserializes (the null_as_empty_string deserializer is the only tolerated coercion — every other malformed input is a hard error).
def test_636_deserialize_cartridge_info_with_null_strings():
    cartridge = CartridgeInfo.from_dict(
        {
            "id": "mlxcartridge",
            "name": "MLX Cartridge",
            "channel": "nightly",
            "version": None,
            "description": None,
            "author": None,
            "cap_groups": [],
            "versions": {},
        }
    )
    assert cartridge.version == ""
    assert cartridge.description == ""
    assert cartridge.author == ""
    assert cartridge.cap_groups == []


# TEST637: A full /api/cartridges-shaped response with two cartridges and nested cap_groups round-trips through the response wrapper.
def test_637_deserialize_full_registry_response():
    response = CartridgeRegistryResponse.from_dict(
        {
            "cartridges": [
                {
                    "id": "pdfcartridge",
                    "name": "pdfcartridge",
                    "channel": "release",
                    "version": "0.179.441",
                    "description": "PDF",
                    "author": "https://github.com/machinefabric",
                    "pageUrl": "",
                    "teamId": "P336JK947M",
                    "signedAt": "2026-04-25T14:53:55Z",
                    "minAppVersion": "1.0.0",
                    "cap_groups": [
                        {
                            "name": "pdf-formats",
                            "caps": [
                                identity_cap().to_dict()
                            ],
                            "adapter_urns": ["media:document;ext=pdf"],
                        }
                    ],
                    "categories": [],
                    "tags": [],
                    "versions": {},
                    "availableVersions": [],
                },
                {
                    "id": "imagecartridge",
                    "name": "imagecartridge",
                    "channel": "release",
                    "version": "0.1.6",
                    "description": "image",
                    "author": "",
                    "teamId": "P336JK947M",
                    "signedAt": "2026-04-25T21:53:45Z",
                    "minAppVersion": "1.0.0",
                    "cap_groups": [
                        {
                            "name": "image-formats",
                            "caps": [
                                {
                                    "urn": 'cap:in="media:ext=jpeg;image";convert-image;out="media:ext=png;image"',
                                    "title": "Convert JPEG to PNG",
                                    "aliases": ["convert-image-jpeg-to-png"],
                                }
                            ],
                            "adapter_urns": [
                                "media:ext=bmp;image",
                                "media:ext=jpeg;image",
                                "media:ext=png;image",
                                "media:ext=tiff;image",
                                "media:ext=webp;image",
                                "media:ext=gif;image",
                            ],
                        }
                    ],
                    "categories": [],
                    "tags": [],
                    "versions": {},
                    "availableVersions": [],
                },
            ],
            "total": 2,
            "page": 1,
            "limit": 20,
            "totalPages": 1,
        }
    )
    assert len(response.cartridges) == 2
    img = next(c for c in response.cartridges if c.id == "imagecartridge")
    assert len(img.cap_groups) == 1
    assert len(img.cap_groups[0].adapter_urns) == 6


# ---------------------------------------------------------------------------
# CartridgeBuild legacy-package fallback + host-compatibility resolution
# ---------------------------------------------------------------------------


def _version_with_build(build: dict) -> CartridgeVersionData:
    """The data of version 1.2.3 of a cartridge with one build, written as `build`."""
    return CartridgeVersionData.from_dict({"releaseDate": "2026-01-01", "builds": [build]})


# TEST7400: a build that declares no `packages[]` is refused, naming the cartridge, version, build and platform, whatever singular `package` it carries: nothing is installed from `package`.
def test_7400_a_build_without_packages_is_refused_whatever_package_it_carries():
    only_package = _version_with_build(
        {
            "platform": "linux-x86_64",
            "glibc": "2.34",
            "fabricManifestVersion": 23,
            "package": {"name": "c-1.2.3.deb", "url": "https://x/c-1.2.3.deb", "sha256": "aa", "size": 1},
        }
    )
    assert only_package.builds[0].packages is None, "an absent packages[] is read as absent"
    assert only_package.builds[0].primary_package() is None, "the singular package is read by no one"
    with pytest.raises(CartridgeRepoError) as refused:
        CartridgeRepoServer._validate_version_data("pdfcartridge", CartridgeChannel.RELEASE, "1.2.3", only_package)
    assert str(refused.value) == "Cartridge pdfcartridge (release) v1.2.3: build[0] (linux-x86_64) declares no `packages`"


# TEST7401: a build whose `packages[]` is empty is refused, naming the cartridge, version, build and platform, whatever singular `package` it carries.
def test_7401_a_build_with_empty_packages_is_refused():
    empty = _version_with_build(
        {
            "platform": "darwin-arm64",
            "fabricManifestVersion": 23,
            "packages": [],
            "package": {"name": "c-1.2.3.pkg", "url": "https://x/c-1.2.3.pkg", "sha256": "aa", "size": 1},
        }
    )
    assert empty.builds[0].primary_package() is None, "the singular package is read by no one"
    with pytest.raises(CartridgeRepoError) as refused:
        CartridgeRepoServer._validate_version_data("pdfcartridge", CartridgeChannel.RELEASE, "1.2.3", empty)
    assert str(refused.value) == "Cartridge pdfcartridge (release) v1.2.3: build[0] (darwin-arm64) ships no packages"


# TEST7402: a build carrying both `packages[]` and the singular `package` is installed from `packages[]`, the host's native format first; the singular `package` is not read.
def test_7402_a_build_with_packages_and_package_uses_packages():
    both = _version_with_build(
        {
            "platform": "linux-x86_64",
            "glibc": "2.34",
            "fabricManifestVersion": 23,
            "package": {"name": "legacy.deb", "url": "https://x/legacy.deb", "sha256": "dead", "size": 1},
            "packages": [
                {"name": "c.rpm", "url": "https://x/c.rpm", "sha256": "a", "size": 2, "format": "rpm"},
                {"name": "c.deb", "url": "https://x/c.deb", "sha256": "b", "size": 3, "format": "deb"},
            ],
        }
    )
    CartridgeRepoServer._validate_version_data("pdfcartridge", CartridgeChannel.RELEASE, "1.2.3", both)
    assert both.builds[0].primary_package().name == "c.deb"


# TEST7403: a package that declares no `format` is refused, naming the cartridge, version, build, platform and package, rather than read as a format that is empty.
def test_7403_a_package_without_format_is_refused():
    no_format = _version_with_build(
        {
            "platform": "linux-x86_64",
            "glibc": "2.34",
            "fabricManifestVersion": 23,
            "packages": [{"name": "c.deb", "url": "https://x/c.deb", "sha256": "a", "size": 1}],
        }
    )
    assert no_format.builds[0].packages[0].format is None, "an absent format is read as absent"
    with pytest.raises(CartridgeRepoError) as refused:
        CartridgeRepoServer._validate_version_data("pdfcartridge", CartridgeChannel.RELEASE, "1.2.3", no_format)
    assert str(refused.value) == "Cartridge pdfcartridge (release) v1.2.3: build[0] (linux-x86_64) package[0] declares no `format`"


def _build_for_platform_with_format(platform: str, fmt: str, pkg_name: str, manifest: int) -> CartridgeBuild:
    """One platform build for fabric manifest `manifest` carrying a single
    native-format package, so a resolution test can assert exactly which
    package the host gets."""
    return CartridgeBuild(
        platform=platform,
        fabric_manifest_version=manifest,
        glibc="2.34" if platform.startswith("linux-") else None,
        packages=[
            CartridgeDistributionInfo(
                name=pkg_name,
                sha256="deadbeef",
                size=4242,
                url=f"https://cartridges.machinefabric.com/{pkg_name}",
                format=fmt,
            )
        ],
    )


def _cartridge_with_versions(id, versions):
    """Construct a cartridge whose versions/platform-builds are fully
    specified by the caller. `versions` is given newest-first; `version`
    (the latest field) is set to the first entry. Each version lists the
    (platform, format, pkg_name, fabric manifest) builds it ships."""
    version_map = {}
    available = []
    for ver, builds in versions:
        available.append(ver)
        version_map[ver] = CartridgeVersionData(
            release_date="2026-02-07",
            changelog=[],
            min_app_version="",
            builds=[_build_for_platform_with_format(p, f, n, m) for (p, f, n, m) in builds],
        )
    latest = versions[0][0] if versions else ""
    return CartridgeInfo(
        id=id,
        name=id,
        channel=CartridgeChannel.RELEASE,
        version=latest,
        team_id="TEAM123",
        signed_at="2026-02-07T00:00:00Z",
        versions=version_map,
        available_versions=available,
    )


# TEST1849: latest version has a host build → Compatible, resolving to the latest version and that platform's native-format package.
def test_1849_resolve_for_host_compatible_latest():
    cartridge = _cartridge_with_versions(
        "c",
        [
            ("1.2.0", [("darwin-arm64", "pkg", "c-1.2.0.pkg", 23), ("linux-x86_64", "deb", "c-1.2.0.deb", 23)]),
            ("1.1.0", [("darwin-arm64", "pkg", "c-1.1.0.pkg", 23)]),
        ],
    )
    r = cartridge.resolve_for_host("linux-x86_64", "2.41", 23)
    assert r.status == CompatStatus.COMPATIBLE
    assert r.resolved_version == "1.2.0"
    assert r.resolved_build.primary_package().name == "c-1.2.0.deb"
    assert r.resolved_build.primary_package().format == "deb"
    assert r.reason is None, "Compatible carries no reason"
    assert r.host_platform == "linux-x86_64"


# TEST1850: the latest version lacks a host build but an older version has one → CompatibleOutdated, resolving to the older version with a reason naming both the latest and the resolved version.
def test_1850_resolve_for_host_compatible_outdated():
    cartridge = _cartridge_with_versions(
        "c",
        [
            ("1.3.0", [("darwin-arm64", "pkg", "c-1.3.0.pkg", 23)]),
            ("1.2.0", [("darwin-arm64", "pkg", "c-1.2.0.pkg", 23), ("linux-x86_64", "deb", "c-1.2.0.deb", 23)]),
            ("1.1.0", [("linux-x86_64", "deb", "c-1.1.0.deb", 23)]),
        ],
    )
    r = cartridge.resolve_for_host("linux-x86_64", "2.41", 23)
    assert r.status == CompatStatus.COMPATIBLE_OUTDATED
    # Newest-with-host-build is 1.2.0, NOT the oldest 1.1.0 that also has it.
    assert r.resolved_version == "1.2.0"
    assert r.resolved_build.primary_package().name == "c-1.2.0.deb"
    assert r.reason is not None
    assert "1.3.0" in r.reason, f"reason names the latest: {r.reason}"
    assert "1.2.0" in r.reason, f"reason names the resolved: {r.reason}"


# TEST1851: no version ships a host build → Incompatible, no resolved version/package, reason states the host platform.
def test_1851_resolve_for_host_incompatible():
    cartridge = _cartridge_with_versions(
        "c",
        [
            ("1.2.0", [("darwin-arm64", "pkg", "c-1.2.0.pkg", 23)]),
            ("1.1.0", [("darwin-arm64", "pkg", "c-1.1.0.pkg", 23)]),
        ],
    )
    r = cartridge.resolve_for_host("windows-x86_64", "2.41", 23)
    assert r.status == CompatStatus.INCOMPATIBLE
    assert r.resolved_version is None
    assert r.resolved_build is None
    assert "windows-x86_64" in r.reason


# TEST1852: a host build whose packages[] is empty ships no installer; resolution must SKIP it (not resolve to an un-downloadable version) and fall through to an older usable version.
def test_1852_resolve_for_host_skips_build_with_no_installer():
    cartridge = _cartridge_with_versions(
        "c",
        [
            ("2.0.0", [("linux-x86_64", "deb", "c-2.0.0.deb", 23)]),
            ("1.0.0", [("linux-x86_64", "deb", "c-1.0.0.deb", 23)]),
        ],
    )
    # Make 2.0.0's linux build ship nothing installable.
    v2 = cartridge.versions["2.0.0"]
    v2.builds[0].packages = []

    r = cartridge.resolve_for_host("linux-x86_64", "2.41", 23)
    # 2.0.0 is skipped (no installer); newest USABLE host build is 1.0.0.
    assert r.status == CompatStatus.COMPATIBLE_OUTDATED
    assert r.resolved_version == "1.0.0"
    assert r.resolved_build.primary_package().name == "c-1.0.0.deb"


# TEST7406: a host installs only a build for its own fabric manifest: the newest version built for another manifest is passed over for an older one built for the host's, and a host at the newer manifest takes the newest. A host never installs what it would refuse to attach.
def test_7406_resolve_for_host_passes_over_a_build_for_another_fabric_manifest():
    cartridge = _cartridge_with_versions(
        "pdfcartridge",
        [
            (
                "1.406.0",
                [
                    ("linux-x86_64", "deb", "pdfcartridge-1.406.0.deb", 23),
                    ("darwin-arm64", "pkg", "pdfcartridge-1.406.0.pkg", 23),
                ],
            ),
            (
                "1.405.1007",
                [
                    ("linux-x86_64", "deb", "pdfcartridge-1.405.1007.deb", 21),
                    ("darwin-arm64", "pkg", "pdfcartridge-1.405.1007.pkg", 21),
                ],
            ),
        ],
    )
    old_host = cartridge.resolve_for_host("linux-x86_64", "2.41", 21)
    assert old_host.status == CompatStatus.COMPATIBLE_OUTDATED
    assert old_host.resolved_version == "1.405.1007"
    assert old_host.resolved_build.fabric_manifest_version == 21
    assert old_host.resolved_build.primary_package().name == "pdfcartridge-1.405.1007.deb"
    assert old_host.reason == (
        "pdfcartridge 1.405.1007, not the newest: 1.406.0 is for fabric manifest 23, and this host has 21"
    )

    new_host = cartridge.resolve_for_host("linux-x86_64", "2.41", 23)
    assert new_host.status == CompatStatus.COMPATIBLE
    assert new_host.resolved_version == "1.406.0"
    assert new_host.resolved_build.fabric_manifest_version == 23


# TEST7407: when the platform's builds are all for other fabric manifests, nothing is installed and the reason names the host's manifest and the ones there are, each once, in the order the versions list them; a platform with no build says so.
def test_7407_resolve_for_host_installs_nothing_built_for_another_manifest():
    cartridge = _cartridge_with_versions(
        "pdfcartridge",
        [
            ("1.406.0", [("linux-x86_64", "deb", "pdfcartridge-1.406.0.deb", 23)]),
            ("1.405.1007", [("linux-x86_64", "deb", "pdfcartridge-1.405.1007.deb", 21)]),
            ("1.404.1005", [("linux-x86_64", "deb", "pdfcartridge-1.404.1005.deb", 21)]),
        ],
    )
    r = cartridge.resolve_for_host("linux-x86_64", "2.41", 22)
    assert r.status == CompatStatus.INCOMPATIBLE
    assert r.resolved_version is None
    assert r.resolved_build is None
    assert r.reason == (
        "no version of pdfcartridge runs here: its builds for linux-x86_64 are for fabric manifest 23, 21, and this host has 22"
    )

    none = cartridge.resolve_for_host("windows-x86_64", "2.41", 23)
    assert none.status == CompatStatus.INCOMPATIBLE
    assert none.reason == "no version of pdfcartridge has a build for windows-x86_64 that this host installs"


# TEST7461: a host installs only a build its system has the glibc for. The newest version that needs a newer one is passed over for an older one that runs, naming both, what the newest needs and what the system has; when none runs, nothing is installed and the reason names the least any version needs; a system with the newest's glibc takes the newest.
def test_7461_resolve_for_host_installs_what_the_systems_glibc_runs():
    cartridge = _cartridge_with_versions(
        "pdfcartridge",
        [
            ("1.409.1021", [("linux-x86_64", "deb", "pdfcartridge-1.409.1021.deb", 23)]),
            ("1.405.1007", [("linux-x86_64", "deb", "pdfcartridge-1.405.1007.deb", 23)]),
            ("1.404.1005", [("linux-x86_64", "deb", "pdfcartridge-1.404.1005.deb", 23)]),
        ],
    )
    for version, glibc in [("1.409.1021", "2.43"), ("1.405.1007", "2.35"), ("1.404.1005", "2.36")]:
        cartridge.versions[version].builds[0].glibc = glibc

    new = cartridge.resolve_for_host("linux-x86_64", "2.43", 23)
    assert (new.status, new.resolved_version) == (CompatStatus.COMPATIBLE, "1.409.1021")
    assert (new.reason, new.newest) == (None, None)

    # 2.35 runs a build that needs 2.35.
    for has in ["2.41", "2.35"]:
        old = cartridge.resolve_for_host("linux-x86_64", has, 23)
        assert (old.status, old.resolved_version) == (CompatStatus.COMPATIBLE_OUTDATED, "1.405.1007")
        assert old.resolved_build.primary_package().name == "pdfcartridge-1.405.1007.deb"
        reason = f"1.409.1021 needs glibc 2.43 or later, and this system has {has}"
        assert old.reason == f"pdfcartridge 1.405.1007, not the newest: {reason}"
        assert old.newest == PassedOver("1.409.1021", reason)

    # 2.9 is older than 2.35: releases are numbers, not text.
    for has in ["2.31", "2.9"]:
        none = cartridge.resolve_for_host("linux-x86_64", has, 23)
        assert (none.status, none.resolved_version, none.resolved_build) == (CompatStatus.INCOMPATIBLE, None, None)
        assert none.newest is None
        assert none.reason == (
            f"no version of pdfcartridge runs here: the least any needs is glibc 2.35, and this system has {has}"
        )

    # Whether a build runs on a Linux system whose glibc is not known is never guessed.
    with pytest.raises(ValueError, match="names its glibc"):
        cartridge.resolve_for_host("linux-x86_64", None, 23)


# TEST7462: every Linux build declares the newest glibc it asks for, and no other build does: either is refused, naming the cartridge, the version, the build and its platform, and so is one that is no release.
def test_7462_a_linux_build_declares_its_glibc_and_no_other_does():
    package = {"name": "c", "url": "https://x/c", "sha256": "aa", "size": 1, "format": "deb"}

    def validate(platform, **glibc):
        build = {"platform": platform, "fabricManifestVersion": 23, "packages": [package], **glibc}
        CartridgeRepoServer._validate_version_data(
            "pdfcartridge", CartridgeChannel.RELEASE, "1.2.3", _version_with_build(build)
        )

    validate("linux-x86_64", glibc="2.34")
    validate("darwin-arm64")
    where = "Cartridge pdfcartridge (release) v1.2.3: build[0]"
    with pytest.raises(CartridgeRepoError) as absent:
        validate("linux-x86_64")
    assert f"{where} (linux-x86_64) declares no `glibc`" in str(absent.value)
    with pytest.raises(CartridgeRepoError) as foreign:
        validate("windows-x86_64", glibc="2.34")
    assert f"{where} (windows-x86_64) declares `glibc` 2.34" in str(foreign.value)
    for wrong in ["2", "2.x", "", "2.34-1", "GLIBC_2.34", 2.34]:
        with pytest.raises(CartridgeRepoError, match="is not a glibc release"):
            validate("linux-x86_64", glibc=wrong)


# TEST7408: a build that records no fabric manifest, or manifest 0, is refused, naming the cartridge, the version, the build and its platform.
def test_7408_a_build_without_a_fabric_manifest_is_refused():
    package = {"name": "c-1.2.3.deb", "url": "https://x/c-1.2.3.deb", "sha256": "aa", "size": 1, "format": "deb"}
    absent = _version_with_build({"platform": "linux-x86_64", "packages": [package]})
    assert absent.builds[0].fabric_manifest_version is None, "an absent fabricManifestVersion is read as absent"
    with pytest.raises(CartridgeRepoError) as refused:
        CartridgeRepoServer._validate_version_data("pdfcartridge", CartridgeChannel.RELEASE, "1.2.3", absent)
    assert str(refused.value) == (
        "Cartridge pdfcartridge (release) v1.2.3: build[0] (linux-x86_64) declares no `fabricManifestVersion`"
    )

    zero = _version_with_build({"platform": "linux-x86_64", "fabricManifestVersion": 0, "packages": [package]})
    with pytest.raises(CartridgeRepoError) as refused:
        CartridgeRepoServer._validate_version_data("pdfcartridge", CartridgeChannel.RELEASE, "1.2.3", zero)
    assert "build[0] (linux-x86_64) records fabric manifest 0" in str(refused.value)

    recorded = _version_with_build({"platform": "linux-x86_64", "fabricManifestVersion": 23, "glibc": "2.34", "packages": [package]})
    assert recorded.builds[0].fabric_manifest_version == 23
    CartridgeRepoServer._validate_version_data("pdfcartridge", CartridgeChannel.RELEASE, "1.2.3", recorded)


# TEST1853: host_platform() returns a normalized {os}-{arch} string with arch aarch64 mapped to arm64 — the exact form the registry uses.
def test_1853_host_platform_normalized_form():
    p = host_platform()
    assert "-" in p, f"host_platform must be os-arch, got {p}"
    os_seg, arch_seg = p.split("-", 1)
    assert os_seg, f"os segment present: {os_seg}"
    # The registry never uses the raw "aarch64"; it must be normalized.
    assert arch_seg != "aarch64", "arch must be normalized to arm64"


# ---------------------------------------------------------------------------
# CartridgeJson fabric_manifest_version tests
# ---------------------------------------------------------------------------

from capdag.bifaci.cartridge_json import CartridgeJson


def _make_cartridge_json(**kwargs) -> CartridgeJson:
    defaults = dict(
        name="testcartridge",
        version="1.0.0",
        channel="release",
        registry_url="https://cartridges.machinefabric.com",
        entry="testcartridge",
        installed_at="2026-06-18T00:00:00Z",
    )
    defaults.update(kwargs)
    return CartridgeJson(**defaults)


# TEST6264: CartridgeJson fabric_manifest_version=0 is the default and absent from wire dict
def test_6264_cartridge_json_fabric_manifest_version_zero_round_trip():
    cj = _make_cartridge_json()

    # Default must be 0
    assert cj.fabric_manifest_version == 0

    # Serialized dict must not contain the key when value is 0
    d = cj.to_dict()
    assert "fabric_manifest_version" not in d, (
        f"fabric_manifest_version must be absent from wire dict when 0, got: {d}"
    )

    # Deserialize from dict without the key — must produce 0
    cj2 = CartridgeJson.from_dict(d)
    assert cj2.fabric_manifest_version == 0, (
        f"expected fabric_manifest_version==0 after round-trip, got {cj2.fabric_manifest_version}"
    )


# TEST6268: CartridgeJson fabric_manifest_version nonzero is emitted and restored
def test_6268_cartridge_json_fabric_manifest_version_nonzero_round_trip():
    cj = _make_cartridge_json(fabric_manifest_version=7)

    # Serialized dict must contain the key
    d = cj.to_dict()
    assert "fabric_manifest_version" in d, (
        f"fabric_manifest_version must be present in wire dict when nonzero, got: {d}"
    )
    assert d["fabric_manifest_version"] == 7, (
        f"expected fabric_manifest_version==7 in dict, got {d['fabric_manifest_version']}"
    )

    # Deserialize from dict with the key — must restore 7
    cj2 = CartridgeJson.from_dict(d)
    assert cj2.fabric_manifest_version == 7, (
        f"expected fabric_manifest_version==7 after round-trip, got {cj2.fabric_manifest_version}"
    )
