"""What a file is when its candidates and claims are complete kinds: a kind the
bytes prove outweighs the presumption it is disjoint from, a file two disjoint
kinds stand for is refused, and an extension's kinds are listed in the
structural order of their URNs.

Tests use # TEST###: comments matching the Rust implementation for
cross-language tracking.
"""

from pathlib import Path

import pytest

from capdag.fabric.registry import FabricRegistry, StoredMediaDef
from capdag.input_resolver.detection import (
    AdapterVerdict,
    Content,
    FileMediaCandidate,
    NoAdapters,
    NoInvoker,
    TwoKinds,
    detect_file_media,
    extension_media,
    extension_type,
    primary_media,
    surviving_candidates,
)
from capdag.input_resolver.types import NamesNoSourceError, TwoKindsError, UnknownExtensionError
from capdag.input_resolver.value_adapter_registry import ValueAdapterRegistry
from capdag.media.spec import MediaValidation
from capdag.urn.media_urn import MediaUrn

PROSE = "media:enc=utf8;ext=txt;text=prose"
PIP = "media:enc=utf8;ext=txt;text=pip-requirements"
PIP_PATTERN = r"^(?:[A-Za-z0-9][A-Za-z0-9._-]*(?:[<>=!~]=?[^\s]+)?\s*(?:#.*)?\n?)+$"
TYPESCRIPT = "media:enc=utf8;ext=typescript"
TRANSPORT_STREAM = "media:ext=ts;video"
JSON = "media:enc=utf8;ext=json;fmt=json"
JSON_RECORD = "media:enc=utf8;ext=json;fmt=json;record"
JSON_LIST = "media:enc=utf8;ext=json;fmt=json;list"
JSON_RECORDS = "media:enc=utf8;ext=json;fmt=json;list;record"


def _urn(text: str) -> MediaUrn:
    return MediaUrn.from_string(text)


def _unruled(text: str) -> FileMediaCandidate:
    return FileMediaCandidate(urn=_urn(text), validation=None)


def _patterned(text: str, pattern: str) -> FileMediaCandidate:
    return FileMediaCandidate(urn=_urn(text), validation=MediaValidation(pattern=pattern))


def _verdict(owners=(), claimed=()) -> AdapterVerdict:
    return AdapterVerdict(owners=[_urn(u) for u in owners], claimed=[_urn(u) for u in claimed])


def _standing(content: bytes, candidates, verdict) -> list:
    survivors = surviving_candidates(Content(content), candidates, verdict)
    assert not isinstance(survivors, TwoKinds), f"the file is not refused: {survivors}"
    return [u.to_string() for u in survivors]


def _registry(tmp_path: Path, extension: str, *kinds: str) -> FabricRegistry:
    registry = FabricRegistry.new_for_test(tmp_path / "media-cache")
    for kind in kinds:
        registry.add_spec(StoredMediaDef(
            urn=kind, media_type="application/octet-stream", title=kind, extensions=[extension],
        ))
    return registry


# TEST7331: an extension's file types are listed in the structural order of
# their URNs, never by their text: of two equally specific types whose URNs'
# text sorts the other way (`file-path` before `file;` as text, `file` before
# `file-path` as a key), the one whose tags say less first comes first, and a
# host that cannot ask takes it.
@pytest.mark.asyncio
async def test_7331_file_types_of_an_extension_are_in_structural_order(tmp_path: Path):
    registry = _registry(tmp_path, "foo", "media:ext=foo;file-path;sample", "media:ext=foo;file;sample")
    urns = [_urn(d.urn).to_string() for d in await registry.file_media_for_extension("foo")]
    first = _urn("media:ext=foo;file;sample").to_string()
    second = _urn("media:ext=foo;file-path;sample").to_string()
    assert second < first, "the URNs' text sorts the other way"
    assert urns == [first, second]
    assert primary_media(urns) == first, "of two equally specific types, the structurally first is the primary"


# TEST7332: a `.txt` is presumed prose by its extension, and what its bytes
# prove outweighs that presumption: content pip requirements' pattern matches
# is pip requirements alone, and any other `.txt` (prose, empty) is prose
# alone. The two are values of one key, so no file is both.
def test_7332_a_proven_kind_outweighs_the_presumption_it_is_disjoint_from():
    candidates = [_unruled(PROSE), _patterned(PIP, PIP_PATTERN)]
    assert _standing(b"requests==2.31.0\nnumpy>=1.26\n", candidates, _verdict()) == [PIP]
    for prose in (b"Dear reader, this is a note.\n", b""):
        assert _standing(prose, candidates, _verdict()) == [PROSE], prose


# TEST7333: an owned candidate a consulted cartridge claims is proven, so the
# presumption disjoint from it falls; unclaimed, it does not stand and the
# presumption does.
def test_7333_a_claimed_candidate_makes_the_presumption_fall():
    candidates = [_unruled(PROSE), _unruled(PIP)]
    assert _standing(b"requests\n", candidates, _verdict([PIP], [PIP])) == [PIP]
    assert _standing(b"requests\n", candidates, _verdict([PIP])) == [PROSE]


# TEST7334: two candidates of one extension that no file is at once, neither
# ruled nor owned, both stand on the extension alone: detection refuses the
# file, naming both, rather than calling it two things.
@pytest.mark.asyncio
async def test_7334_two_unproven_disjoint_candidates_refuse_the_file(tmp_path: Path):
    registry = _registry(tmp_path, "ts", TYPESCRIPT, TRANSPORT_STREAM)
    path = tmp_path / "main.ts"
    path.write_text("export const x = 1;\n")
    with pytest.raises(TwoKindsError) as refused:
        await detect_file_media(path, registry, NoAdapters(), NoInvoker(), ValueAdapterRegistry())
    err = refused.value
    assert (err.first, err.second, err.proven) == (TYPESCRIPT, TRANSPORT_STREAM, False)
    assert str(err) == (
        f"{path} could be '{TYPESCRIPT}' or '{TRANSPORT_STREAM}': "
        "nothing in its bytes proves either, and no file is both"
    )


# TEST7335: of two disjoint candidates of one extension, the one a consulted
# cartridge owns and claims stands alone.
def test_7335_a_claim_settles_two_disjoint_candidates():
    candidates = [_unruled(TYPESCRIPT), _unruled(TRANSPORT_STREAM)]
    assert _standing(b"\x47", candidates, _verdict([TRANSPORT_STREAM], [TRANSPORT_STREAM])) == [TRANSPORT_STREAM]


# TEST7336: two disjoint candidates whose content rules the file both meets: its
# evidence contradicts itself, and the file is refused, naming both as proven.
def test_7336_two_proven_disjoint_candidates_refuse_the_file():
    candidates = [_patterned(PROSE, "."), _patterned(PIP, PIP_PATTERN)]
    two = surviving_candidates(Content(b"requests\n"), candidates, _verdict())
    assert two == TwoKinds(first=_urn(PROSE), second=_urn(PIP), proven=True)


# TEST7337: a cartridge that owns two disjoint candidates and claims both
# proves two things no file is: the file is refused, naming both as proven.
def test_7337_a_cartridge_claiming_two_disjoint_kinds_refuses_the_file():
    candidates = [_unruled(JSON_LIST), _unruled(JSON_RECORD)]
    two = surviving_candidates(Content(b"{}"), candidates, _verdict([JSON], [JSON_RECORD, JSON_LIST]))
    assert two == TwoKinds(first=_urn(JSON_LIST), second=_urn(JSON_RECORD), proven=True)


# TEST7338: candidates and claims are complete kinds. With the four JSON file
# types owned by an adapter of `media:enc=utf8;ext=json;fmt=json`, the claim of
# a record proves the record alone: read complete, the bare JSON file type is
# JSON that is neither a list nor a record, which a record is not, so it does
# not stand.
def test_7338_a_claim_proves_only_the_kind_it_names():
    candidates = [_unruled(JSON), _unruled(JSON_LIST), _unruled(JSON_RECORDS), _unruled(JSON_RECORD)]
    assert _standing(b'{"a": 1}', candidates, _verdict([JSON], [JSON_RECORD])) == [JSON_RECORD]


# TEST7339: before its content is read, a file of an extension may be any of the
# extension's kinds: each, read complete, is a base, and every one is listed,
# in the candidates' order.
@pytest.mark.asyncio
async def test_7339_extension_media_lists_every_kind_of_the_extension(tmp_path: Path):
    registry = _registry(tmp_path, "json", JSON, JSON_RECORD, JSON_LIST, JSON_RECORDS)
    assert await extension_media("json", registry) == [JSON, JSON_LIST, JSON_RECORDS, JSON_RECORD]


TS_CODE = "media:code;enc=utf8;ext=typescript;typescript"
TS_VIDEO = "media:ext=ts;video"


# TEST7411: a file known by its name alone is the join of its extension's
# kinds, never one of them: a .txt that may be prose, which nothing rules, or
# pip requirements, which a pattern proves, is either, and so
# text=prose|pip-requirements, whose every shape is a file type. Of the two
# equally specific kinds no order picks one. A single kind is itself.
@pytest.mark.asyncio
async def test_7411_a_file_by_its_extension_alone_is_the_join_of_its_kinds(tmp_path: Path):
    registry = _registry(tmp_path, "txt", PROSE)
    registry.add_spec(StoredMediaDef(
        urn=PIP, media_type="application/octet-stream", title=PIP, extensions=["txt"],
        validation={"pattern": PIP_PATTERN},
    ))
    registry.add_spec(StoredMediaDef(
        urn=JSON, media_type="application/octet-stream", title=JSON, extensions=["json"],
    ))

    txt = await extension_type("TXT", registry)
    assert txt.is_equivalent(_urn("media:enc=utf8;ext=txt;text=prose|pip-requirements")), str(txt)
    assert not txt.is_equivalent(_urn(PROSE)) and not txt.is_equivalent(_urn(PIP)), (
        f"neither kind is what it is: {txt}"
    )
    json_type = await extension_type("json", registry)
    assert json_type.is_equivalent(_urn(JSON)), str(json_type)
    with pytest.raises(UnknownExtensionError) as unknown:
        await extension_type("zzzz", registry)
    assert unknown.value.extension == "zzzz"


# TEST7412: an extension whose kinds join to a type with a shape that is no
# file type names no source, and is refused naming its kinds: a .ts is
# TypeScript or an MPEG transport stream, and their join is open at every key
# where the two differ, so one of its shapes is UTF-8 text with ext=ts, which
# no file type is.
@pytest.mark.asyncio
async def test_7412_an_extension_whose_join_is_no_file_type_names_no_source(tmp_path: Path):
    registry = _registry(tmp_path, "ts", TS_CODE, TS_VIDEO)

    with pytest.raises(NamesNoSourceError) as refused:
        await extension_type("ts", registry)
    error = refused.value
    assert error.extension == "ts"
    assert [kind.to_string() for kind in error.kinds] == [TS_CODE, TS_VIDEO]
    assert error.join.is_equivalent(MediaUrn.least_upper_bound([_urn(TS_CODE), _urn(TS_VIDEO)])), str(error.join)
    assert str(error) == (
        f"a .ts file names no source: by its extension alone it is one of '{TS_CODE}' and '{TS_VIDEO}', "
        f"whose join '{error.join}' has a shape that is no file type"
    )


DAT_TEXT = "media:enc=utf8;ext=dat"
DAT_BINARY = "media:ext=dat;packed"


# TEST7340: what a kind says of its encoding, its bytes show. A kind that says
# enc=utf8 is refuted by bytes that are no UTF-8, whatever rules it declares,
# so the other kind of its extension stands alone; UTF-8 bytes prove nothing,
# and the two kinds, unproven, refuse the file. A character the read window of
# a longer file divides at its end is the window's, not the encoding's; the
# same cut ending a whole file is no UTF-8.
def test_7340_a_kind_saying_utf8_is_refuted_by_bytes_that_are_no_utf8():
    candidates = [_unruled(DAT_TEXT), _unruled(DAT_BINARY)]
    assert _standing(b"\xff\xfe\x00", candidates, _verdict()) == [DAT_BINARY]
    assert surviving_candidates(Content(b"plain words"), candidates, _verdict()) == TwoKinds(
        first=_urn(DAT_TEXT), second=_urn(DAT_BINARY), proven=False
    ), "UTF-8 bytes refute nothing and prove nothing"
    ruled = [_patterned(DAT_TEXT, ".*"), _unruled(DAT_BINARY)]
    assert _standing(b"\xff\xfe\x00", ruled, _verdict()) == [DAT_BINARY], (
        "a pattern the kind declares does not save it from bytes that are no UTF-8"
    )
    cut = b"caf\xc3"
    text_alone = [_unruled(DAT_TEXT)]
    assert surviving_candidates(Content(cut, whole=False), text_alone, _verdict()) == [_urn(DAT_TEXT)], (
        "the window of a longer file divides a character at its end"
    )
    assert surviving_candidates(Content(cut), text_alone, _verdict()) == [], (
        "a whole file ending in half a character is no UTF-8"
    )


# TEST7341: through detection of real files: a UTF-8 file longer than the read
# window, whose window ends inside a character, is detected as its UTF-8 kind;
# the same window's bytes as a whole file end in half a character, are no
# UTF-8, and are none of the extension's kinds.
@pytest.mark.asyncio
async def test_7341_a_character_the_window_divides_is_the_windows(tmp_path: Path):
    from capdag.input_resolver.adapter import MAX_CONTENT_INSPECTION_BYTES
    from capdag.input_resolver.types import InspectionFailedError

    registry = _registry(tmp_path, "dat", DAT_TEXT)
    longer = b"a" * (MAX_CONTENT_INSPECTION_BYTES - 1) + "éb".encode("utf-8")
    long_path = tmp_path / "long.dat"
    long_path.write_bytes(longer)
    found = await detect_file_media(long_path, registry, NoAdapters(), NoInvoker(), ValueAdapterRegistry())
    assert found.media == [DAT_TEXT], "a character the window divides is the window's"
    cut_path = tmp_path / "cut.dat"
    cut_path.write_bytes(longer[:MAX_CONTENT_INSPECTION_BYTES])
    with pytest.raises(InspectionFailedError):
        await detect_file_media(cut_path, registry, NoAdapters(), NoInvoker(), ValueAdapterRegistry())


# TEST7343: only a valid sequence the window cuts short is the window's: a
# lead byte that begins a sequence, followed by fewer bytes than it needs, each
# in its lead's range. A window ending in a byte that begins no sequence (FF,
# F5, C0) or in a lead followed by a byte outside its range (E0 80, ED A0,
# F0 80, F4 90) is no UTF-8, and a kind saying enc=utf8 does not stand on it.
def test_7343_only_a_valid_sequence_the_window_cuts_is_the_windows():
    text_alone = [_unruled(DAT_TEXT)]
    for tail in [b"\xc3", b"\xe0\xa0", b"\xed\x9f", b"\xf0\x90\x80", b"\xf4\x8f\xbf"]:
        assert surviving_candidates(Content(b"caf" + tail, whole=False), text_alone, _verdict()) == [_urn(DAT_TEXT)], (
            f"{tail.hex(' ')} begins a character the window divides"
        )
    for tail in [b"\xff", b"\xf5", b"\xc0", b"\xe0\x80", b"\xed\xa0", b"\xf0\x80", b"\xf4\x90"]:
        assert surviving_candidates(Content(b"caf" + tail, whole=False), text_alone, _verdict()) == [], (
            f"{tail.hex(' ')} begins no character, so the window is no UTF-8"
        )


TS_SOURCE = "media:code;enc=utf8;ext=typescript;typescript"
TS_STREAM = "media:ext=ts;video"


def _signed(text: str, hex: str, offset: int, stride) -> FileMediaCandidate:
    from capdag.media.spec import ByteSignature

    return FileMediaCandidate(
        urn=_urn(text), validation=MediaValidation(signature=ByteSignature(hex=hex, offset=offset, stride=stride))
    )


def _transport_stream(packets: int) -> bytes:
    """``packets`` 188-byte packets, each opening with the sync byte 0x47 and
    filled with bytes that are no UTF-8."""
    return (b"\x47" + b"\xff" * 187) * packets


# TEST7342: a byte signature is judged on a file's raw bytes: met when its
# bytes stand at its offset and at every stride after it whose whole signature
# the bytes read hold, unmet when one is missing or the bytes are shorter than
# offset and signature. So of `.ts`'s two kinds, an MPEG transport stream is the
# stream alone, a UTF-8 file is TypeScript, the presumption, alone, and bytes
# that are neither are no kind of `.ts`. A malformed signature is an error
# naming its definition and the field; a value is held to a signature by its
# UTF-8 bytes.
def test_7342_a_byte_signature_tells_a_transport_stream_from_typescript():
    from capdag.input_resolver.detection import _Unsound
    from capdag.media.spec import ByteSignature

    candidates = [_unruled(TS_SOURCE), _signed(TS_STREAM, "47", 0, 188)]
    stream = _transport_stream(4)
    assert _standing(stream, candidates, _verdict()) == [TS_STREAM]
    broken = bytearray(stream)
    broken[188 * 2] = 0x00
    assert _standing(bytes(broken), candidates, _verdict()) == [], (
        "a packet without its sync byte: neither a stream nor UTF-8"
    )
    partial = _transport_stream(3)[: 188 * 2 + 40]
    assert _standing(partial, candidates, _verdict()) == [TS_STREAM], (
        "a stream cut inside a packet is judged by what the bytes hold"
    )
    assert _standing(b"export const x = 1;\n", candidates, _verdict()) == [TS_SOURCE]
    assert _standing(b"", [_signed(TS_STREAM, "47", 0, 188)], _verdict()) == [], (
        "bytes shorter than offset and signature do not hold it"
    )
    assert _standing(b"\x89PNG\r", [_signed(TS_STREAM, "89504e47", 0, None)], _verdict()) == [TS_STREAM], (
        "without a stride the signature stands once, at its offset"
    )
    for hex, stride, field in [("4g", None, "signature.hex '4g'"), ("4", None, "signature.hex '4'"),
                               ("4A", None, "signature.hex '4A'"), ("47", 0, "signature.stride '0'")]:
        with pytest.raises(_Unsound) as refused:
            surviving_candidates(Content(stream), [_signed(TS_STREAM, hex, 0, stride)], _verdict())
        assert TS_STREAM in str(refused.value) and field in str(refused.value), str(refused.value)
    held = MediaValidation(signature=ByteSignature(hex="4d5a", offset=0))
    assert held.violation("MZ90") is None, "a string is held to it by its UTF-8 bytes"
    assert held.violation("ZM") == "signature '4d5a' at 0"
    assert held.violation(3) == "signature '4d5a' at 0", "no other value bears one"


# TEST7344: a byte signature is read as a definition declares it: a stride of
# null is no stride, so the signature stands once, at its offset, and a value
# breaking it is told so without a stride; a field a signature does not have,
# and a signature without its hex or offset, are refused, naming the field.
def test_7344_a_byte_signature_is_read_strictly():
    import json

    def read(signature: str) -> MediaValidation:
        return MediaValidation.from_dict(json.loads(f'{{"signature": {signature}}}'))

    once = read('{"hex": "47", "offset": 0, "stride": null}')
    stream = FileMediaCandidate(urn=_urn(TS_STREAM), validation=once)
    assert _standing(b"\x47\xff\xff", [stream], _verdict()) == [TS_STREAM], (
        "the signature stands once, at its offset"
    )
    assert once.violation("G") is None
    assert once.violation("x") == "signature '47' at 0"
    for signature, field in [('{"hex": "47", "offset": 0, "strides": 188}', "strides"),
                             ('{"hex": "47"}', "offset"), ('{"offset": 0}', "hex")]:
        with pytest.raises(ValueError) as refused:
            read(signature)
        assert field in str(refused.value), str(refused.value)
