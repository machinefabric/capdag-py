"""Which of the machines a planner found are offered first.

The planner finds many machines that make what is asked. Whoever offers them
to a person puts them in the one order the proved model decides
(``formal/CapDAG/Offer``: ``arrange``): the plain ways first, the first of them
the one recommended; the less direct ones after them; and apart, those that
cannot run on this machine. This reads what the model asks of each machine from
its steps and their definitions, and decides nothing itself::

    ways = await Ways.new(registry, several_inputs)
    for notation in notations:
        await ways.add(notation)
    arranged = ways.arrange(hosted)

Mirrors Rust's ``planner::ways``.
"""

from __future__ import annotations

import functools
from dataclasses import dataclass
from typing import TYPE_CHECKING, List, Optional

from capdag import _formal
from capdag.cap.definition import Cap
from capdag.urn.cap_urn import CapEffect
from capdag.urn.media_urn import MediaUrn

if TYPE_CHECKING:
    from capdag.cap.registry import FabricRegistry
    from capdag.machine.graph import Machine, MachineEdge, MachineStrand

#: What stands at a result of a way: one value for each input or one made of
#: them all (``each``), how deep in parts (``parts``), and whether a join led
#: to it (``joined``).
Stands = _formal.Stands


@dataclass(frozen=True)
class Arranged:
    """Where each way is put, by its place among those added."""

    #: Listed at once, the recommended one first.
    first: List[int]
    #: Less direct.
    more: List[int]
    #: Not to be run on this machine.
    left_out: List[int]
    #: The only way there is, when it makes something of what it is given: it
    #: may be taken without asking.
    taken: Optional[int]
    #: The steps each way added is said by, as places in :meth:`Ways.cap`: all
    #: of them, but for a last step every way listed first shares.
    worded: List[List[int]]

    def offered(self) -> List[int]:
        """The ways offered, in the order they are offered."""
        return self.first + self.more


@dataclass(frozen=True)
class _Facts:
    """What the model asks of one way."""

    strands: List[_formal.Strand]
    #: Its steps' capabilities, by their places.
    steps: List[int]
    #: What it reads the inputs as, their file type left out.
    reads: List[MediaUrn]


class Ways:
    """The machines that make one thing, as they are put in order: added in the
    planner's order, then arranged. Made by :meth:`new`."""

    def __init__(self, registry: "FabricRegistry", many: bool, abstracts: List[Cap]):
        self._registry = registry
        self._many = many
        # The narrowest first: a capability is a case of the nearest one above it.
        self._abstracts = abstracts
        # The capabilities of the ways, each once: the model knows a step by
        # its capability's place here.
        self._caps: List[Cap] = []
        self._ways: List[_Facts] = []

    @classmethod
    async def new(cls, registry: "FabricRegistry", many: bool) -> "Ways":
        """No ways yet. ``many``: they are given several inputs."""

        def narrowest_first(a: Cap, b: Cap) -> int:
            by_width = b.urn.specificity() - a.urn.specificity()
            if by_width != 0:
                return by_width
            return -1 if a.urn < b.urn else (1 if b.urn < a.urn else 0)

        abstracts = [cap for cap in await registry.get_cached_caps() if cap.is_abstract]
        return cls(registry, many, sorted(abstracts, key=functools.cmp_to_key(narrowest_first)))

    async def add(self, notation: str) -> int:
        """Add a way by its machine's notation, after those the planner gave
        before it. Its place is how many were added before it.

        The notation, and not the machine at hand: a machine made of a route
        holds at its input the source the route was planned from, the same for
        every way, while one read from its text holds what its steps read it
        as, which is what tells a close reading from a loose one."""
        from capdag.machine.graph import Machine

        machine = Machine.from_string(notation, self._registry)
        strands: List[_formal.Strand] = []
        numbers: List[int] = []
        for strand in machine.strands():
            steps = []
            for edge in strand.edges():
                cap = await self._registry.get_cap(edge.cap_urn.to_string())
                number = self._number(cap)
                above = next((kind for kind in self._abstracts if cap.urn.conforms_to(kind.urn)), None)
                kind = number if above is None else self._number(above)
                numbers.append(number)
                steps.append(_step(strand, edge, cap, number, kind))
            strands.append(_formal.Strand(steps=steps, ends=list(strand.output_anchor_ids())))
        self._ways.append(_Facts(strands, numbers, _reads(machine)))
        return len(self._ways) - 1

    def cap(self, place: int) -> Cap:
        """The capability at a place of the table the ways name their steps by."""
        return self._caps[place]

    def steps(self, place: int) -> List[int]:
        """The steps of the way at ``place``, in order, as places in :meth:`cap`."""
        return list(self._ways[place].steps)

    def results(self, place: int) -> List[Stands]:
        """What the way at ``place`` gives: what stands at each of its results."""
        return _formal.results(self._many, self._ways[place].strands)

    def passing_step(self, place: int) -> Optional[Cap]:
        """The first step of the way at ``place`` that passes on what it is
        given, all of it or some, and makes nothing of it."""
        return next((self._caps[at] for at in self._ways[place].steps if _passes(self._caps[at])), None)

    def arrange(self, hosted: List[bool]) -> Arranged:
        """Put the ways in order. ``hosted`` says of each, in the order they
        were added, whether every cartridge it needs is on this machine or has
        a build for it."""
        if len(hosted) != len(self._ways):
            raise ValueError(f"whether it can run here is said of {len(hosted)} ways, and {len(self._ways)} were added")
        # Ways that read the same are told apart once.
        readings: List[List[MediaUrn]] = []
        reading_of: List[int] = []
        for way in self._ways:
            if way.reads not in readings:
                readings.append(way.reads)
            reading_of.append(readings.index(way.reads))
        here = {reading for reading, hosts in zip(reading_of, hosted) if hosts}
        closest = [
            not any(_closer(readings[other], reading) for other in here) for reading in readings
        ]
        ways = [
            _formal.describe(self._many, hosts, closest[reading], way.strands)
            for way, hosts, reading in zip(self._ways, hosted, reading_of)
        ]
        placed = _formal.arrange(not self._many, ways)
        shared = _formal.shared_end([ways[k] for k in placed.first])
        return Arranged(
            first=placed.first,
            more=placed.more,
            left_out=placed.left_out,
            taken=placed.taken,
            worded=[_formal.worded(shared, way.steps) for way in ways],
        )

    def _number(self, cap: Cap) -> int:
        for place, known in enumerate(self._caps):
            if known.urn.is_equivalent(cap.urn):
                return place
        self._caps.append(cap)
        return len(self._caps) - 1


def _passes(cap: Cap) -> bool:
    """Whether a step's output is its input as it is: it makes nothing of it."""
    return cap.urn.effect_kind() == CapEffect.NONE


def _step(strand: "MachineStrand", edge: "MachineEdge", cap: Cap, number: int, kind: int) -> _formal.Step:
    """A step, as the model asks of it."""

    def several(urn: MediaUrn, declared) -> bool:
        return any(d.is_sequence and urn.is_equivalent(MediaUrn.from_string(d.media_urn)) for d in declared)

    takes = [
        _formal.Taken(
            node=binding.source.node,
            several=several(binding.cap_arg_media_urn, cap.get_args()),
            inside=any(o.output_media_urn.conforms_to(binding.cap_arg_media_urn) for o in edge.outputs),
        )
        for binding in edge.assignment
        if not binding.source.is_constant
    ]
    gives = [
        _formal.Given(node=output.node, several=several(output.output_media_urn, cap.get_outputs()))
        for output in edge.outputs
    ]
    same_type = (
        len(takes) == 1
        and len(gives) == 1
        and strand.node_urn(takes[0].node).is_equivalent(strand.node_urn(gives[0].node))
    )
    return _formal.Step(cap=number, kind=kind, passes=_passes(cap), same_type=same_type, takes=takes, gives=gives)


def _reads(machine: "Machine") -> List[MediaUrn]:
    """What a machine reads its inputs as. That a value is a file of some type
    is left out: a step that takes prose reads a ``.txt`` as closely as one that
    takes the file."""
    return [media.without_tag("ext") for strand in machine.strands() for media in strand.input_anchors()]


def _closer(a: List[MediaUrn], b: List[MediaUrn]) -> bool:
    """Whether a way that reads the inputs as ``a`` reads them more closely than
    one that reads them as ``b``, as the model decides it (``reads_closer``)."""
    return _formal.reads_closer([m._urn.formal for m in a], [m._urn.formal for m in b])
