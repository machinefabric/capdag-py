"""Parity tests for planner.ways."""

import pytest

from capdag.planner.ways import Ways
from tests.machine_fixtures import definition, output_of, registry_of, stdin_arg

PDF = "media:document;ext=pdf"
TEXT = "media:enc=utf8;ext=txt;text=prose"
PROSE = "media:enc=utf8;text=prose"
PNG = "media:ext=png;image"
RECORDS = "media:enc=utf8;fmt=csv;list;record"
PLAIN = "media:enc=utf8"
YAML = "media:enc=utf8;ext=yaml;fmt=yaml"


def _cap(source, name, target, takes_several=False, gives_several=False):
    return definition(
        f'cap:in="{source}";{name};out="{target}"',
        name,
        [stdin_arg(source, "input", takes_several)],
        [output_of(target, "output", name, gives_several)],
    )


CAPS = {
    cap.title: cap
    for cap in [
        _cap(PDF, "extract", TEXT, gives_several=True),
        _cap(PROSE, "join", TEXT, takes_several=True),
        _cap(PROSE, "summarize", TEXT),
        _cap(PDF, "pictures", PNG, gives_several=True),
        _cap(PNG, "read", TEXT),
        _cap(RECORDS, "convert", YAML),
        _cap(PLAIN, "wrap", YAML),
        _cap(RECORDS, "merge", YAML, takes_several=True),
    ]
}


def _notation(steps):
    """The notation of the machine that takes ``steps`` one after another."""
    notation = "".join(f"[s{at} {CAPS[step].urn.to_string()}]" for at, step in enumerate(steps))
    notation += "".join(f"[n{at} -> s{at} -> n{at + 1}]" for at in range(len(steps)))
    return notation


async def _ways(many, chains):
    registry = registry_of(list(CAPS.values()))
    ways = await Ways.new(registry, many)
    for steps in chains:
        await ways.add(_notation(steps))
    return ways


# TEST2360: of the ways from a PDF to a text, the whole text comes first, then
# the text of each page, then the summary of the whole; the summary of each
# page and what takes more work are less direct, and nothing found is lost. One
# that cannot run here is offered nowhere.
@pytest.mark.asyncio
async def test_2360_the_whole_text_of_a_pdf_is_offered_first():
    ways = await _ways(False, [
        ["extract", "join"],
        ["extract"],
        ["extract", "join", "summarize"],
        ["extract", "summarize"],
        ["pictures", "read", "join"],
        ["pictures", "read"],
    ])
    placed = ways.arrange([True] * 6)
    assert placed.first == [0, 1, 2]
    assert placed.offered() == [0, 1, 2, 3, 4, 5]
    assert placed.left_out == [] and placed.taken is None

    placed = ways.arrange([False] + [True] * 5)
    assert placed.left_out == [0]
    assert 0 not in placed.offered()


# TEST2361: one CSV is read as a CSV before it is read as plain text, and
# converted before it is merged with nothing; several CSVs are merged and
# converted alike. A plain reading is offered first only where no closer one can
# run here.
@pytest.mark.asyncio
async def test_2361_one_file_is_read_closely_and_merged_with_nothing_last():
    chains = [["merge"], ["wrap"], ["convert"]]
    one = await _ways(False, chains)
    placed = one.arrange([True] * 3)
    assert (placed.first, placed.more) == ([2], [0, 1])
    placed = (await _ways(True, chains)).arrange([True] * 3)
    assert (placed.first, placed.more) == ([0, 2], [1])
    placed = one.arrange([False, True, False])
    assert (placed.first, placed.taken) == ([1], 1)


# TEST2362: what a way gives of several files is said of its results: one for
# each file, several for each, or one of all of them.
@pytest.mark.asyncio
async def test_2362_what_a_way_gives_of_several_files():
    ways = await _ways(True, [["extract", "join"], ["extract"], ["extract", "join", "join"], ["merge"]])

    def given(place):
        (result,) = ways.results(place)
        return (result.each, result.parts, result.joined)

    assert given(0) == (True, 0, True)
    assert given(1) == (True, 1, False)
    assert given(2) == (False, 0, True)
    assert given(3) == (False, 0, False)
