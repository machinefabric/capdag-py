"""LiveCapFab — Precomputed capability graph for path finding

This module provides a live, incrementally-updated graph of capabilities
for efficient path finding and reachability queries.

Design Principles:
1. Typed URNs: Store MediaUrn and CapUrn directly, not strings.
2. Exact matching: For target matching, use is_equivalent() not conforms_to().
   A node that may have several shapes (``…;fmt=json;?list;?record``) ends on
   the bookends its shapes are, read complete (``MediaUrn.ends_on``), and a
   route reaching it reaches each of them.
3. Satisfaction for traversal: a node, read complete, satisfies the next cap's
   input (satisfies()).
4. Deterministic ordering: paths sorted by cap step count (fewest first), then total specificity (highest first), then step order.
5. ForEach is synthesized dynamically in get_outgoing_edges() when is_sequence=True
   and there are scalar consumers; it is never pre-inserted as a real graph edge.
6. Collect is not synthesized — it pairs implicitly with ForEach at execution time.
"""

from __future__ import annotations

import functools
import threading
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Dict, List, Optional, Set, Tuple

from capdag.urn.cap_urn import (
    CapUrn,
    CapUrnError,
    RouteStep,
    StepUse,
    route_answer,
    route_step_use,
    routes_in_order,
    step_reaches,
)
from capdag.planner.error import SourceNotAFileTypeError
from capdag.urn.media_urn import MediaUrn


class StepTokenError(ValueError):
    """The only way a :class:`StepToken` can fail to exist."""


class StepToken(str):
    """The stable identity of one step of a resolved strand — the ONLY address by
    which a step, or an argument value destined for it, is ever named.

    This is a distinct type rather than a bare ``str`` so that an unidentified
    step is not a state the program can be in. There is exactly one way to make a
    token (:meth:`mint`) and exactly one way to recover one that was already
    minted (:meth:`parse`, which refuses an empty id). Decoding a persisted
    strand goes through ``parse``, so a stored ``""`` fails to load rather than
    loading into a strand whose steps cannot be addressed.

    Nothing derives a token. Not from a position — a strand is a DAG, and
    parallel branches merging downstream have no ordinal, so two identical caps
    on separate branches differ only by token. Not from notation — a plan holds
    strictly more than the notation it was planned from, and reducing one back to
    the other discards exactly the identities this type exists to carry. A token
    comes from the plan that minted it or it does not exist.

    Subclassing ``str`` keeps a token usable everywhere the wire needs its text
    (dict keys, JSON, format strings) without a second representation to keep in
    step; the construction rules above are what make it a type rather than an
    alias.
    """

    __slots__ = ()

    def __new__(cls, raw: str) -> "StepToken":
        if not raw:
            raise StepTokenError(
                "a strand step token_id is empty; a step without a token came "
                "from no plan and cannot be addressed"
            )
        return super().__new__(cls, raw)

    @staticmethod
    def mint() -> "StepToken":
        """Mint a fresh identity. This is how every step in production is born."""
        return StepToken(str(uuid.uuid4()))

    @staticmethod
    def parse(raw: str) -> "StepToken":
        """Recover an already-minted token — from decoding, from a protocol
        message, from a persisted run. An empty id is not a token: it names no
        step, so a value bound to it could never be delivered."""
        return StepToken(raw)


class LiveMachinePlanEdgeType(Enum):
    """Type of edge in the capability graph."""
    CAP = "cap"
    FOR_EACH = "for_each"
    COLLECT = "collect"


class LiveMachinePlanEdge:
    """An edge in the live capability graph."""

    __slots__ = (
        "from_spec", "to_spec", "edge_type",
        "cap_urn", "cap_title", "specificity_val",
        "input_is_sequence", "output_is_sequence", "output_urn",
    )

    def __init__(
        self,
        from_spec: MediaUrn,
        to_spec: MediaUrn,
        edge_type: LiveMachinePlanEdgeType,
        cap_urn: Optional[CapUrn] = None,
        cap_title: str = "",
        specificity_val: int = 0,
        input_is_sequence: bool = False,
        output_is_sequence: bool = False,
        output_urn: Optional[MediaUrn] = None,
    ):
        self.from_spec = from_spec
        self.to_spec = to_spec
        self.edge_type = edge_type
        self.cap_urn = cap_urn
        self.cap_title = cap_title
        self.specificity_val = specificity_val
        self.input_is_sequence = input_is_sequence
        # Whether the output this edge reaches produces a sequence.
        self.output_is_sequence = output_is_sequence
        # The output this edge reaches, when it is not the cap's main one: that
        # output's media URN, its identity in the definition. None: the main
        # output.
        self.output_urn = output_urn

    def main_cap(self) -> Optional[Tuple[CapUrn, MediaUrn]]:
        """The cap this edge runs and what it takes, when the edge gives the
        cap's main output; None otherwise."""
        if self.edge_type == LiveMachinePlanEdgeType.CAP and self.output_urn is None:
            return self.cap_urn, self.from_spec
        return None

    def title(self) -> str:
        if self.edge_type == LiveMachinePlanEdgeType.CAP:
            return self.cap_title
        elif self.edge_type == LiveMachinePlanEdgeType.FOR_EACH:
            return "ForEach (iterate over list)"
        elif self.edge_type == LiveMachinePlanEdgeType.COLLECT:
            return "Collect (gather results)"
        return ""

    def specificity(self) -> int:
        if self.edge_type == LiveMachinePlanEdgeType.CAP:
            return self.specificity_val
        return 0

    def is_cap(self) -> bool:
        return self.edge_type == LiveMachinePlanEdgeType.CAP

    def get_cap_urn(self) -> Optional[CapUrn]:
        if self.edge_type == LiveMachinePlanEdgeType.CAP:
            return self.cap_urn
        return None

    def route_step(self) -> Optional[RouteStep]:
        """The edge as the proved model reads a step of a route; None for a
        Collect, which the model does not hold and no search synthesizes."""
        if self.edge_type == LiveMachinePlanEdgeType.CAP:
            return RouteStep.cap(self.cap_urn, self.to_spec, self.input_is_sequence, self.output_is_sequence)
        if self.edge_type == LiveMachinePlanEdgeType.FOR_EACH:
            return RouteStep.for_each()
        return None


class ArgSourceRef:
    """The producer of one of a cap step's inputs.

    A `Strand` is a DAG of steps: an input is fed either by the strand's own
    input (an input anchor) or by another cap step's output. There are no
    positional assumptions — every input names its producer explicitly, so
    fan-out (one producer feeding several caps' main inputs) and convergence
    (one cap fed by several producers) are both expressible.
    """

    STRAND_INPUT = "strand_input"
    STEP = "step"

    __slots__ = ("kind", "token_id")

    def __init__(self, kind: str, token_id: Optional[str] = None):
        self.kind = kind
        self.token_id = token_id

    @staticmethod
    def strand_input() -> "ArgSourceRef":
        """Fed by the strand's input anchor — the strand's own input flows into this arg."""
        return ArgSourceRef(ArgSourceRef.STRAND_INPUT)

    @staticmethod
    def step(token_id: str) -> "ArgSourceRef":
        """Fed by another cap step's output, identified by that step's stable token."""
        return ArgSourceRef(ArgSourceRef.STEP, StepToken.parse(token_id))

    def is_strand_input(self) -> bool:
        return self.kind == ArgSourceRef.STRAND_INPUT

    def __eq__(self, other) -> bool:
        return (
            isinstance(other, ArgSourceRef)
            and self.kind == other.kind
            and self.token_id == other.token_id
        )

    def __hash__(self) -> int:
        return hash((self.kind, self.token_id))

    def __repr__(self) -> str:
        if self.kind == ArgSourceRef.STEP:
            return f"ArgSourceRef.Step({self.token_id!r})"
        return "ArgSourceRef.StrandInput"


@dataclass
class CapInput:
    """One input to a cap step: the cap argument it feeds (by the argument's
    slot media URN) and the producer of that input.

    A cap step lists ALL of its data-flow inputs — the primary (stdin/main)
    input and every convergence input — with no positional ordering
    assumptions. The PRIMARY input is the one whose `arg_urn` is the cap's
    stdin argument URN; it threads the step's `from_spec` runtime media. Arg
    URNs into one cap are all distinct, so `arg_urn` alone identifies the slot.
    """

    arg_urn: MediaUrn
    source: ArgSourceRef


class StrandStepType(Enum):
    """Type of step in a capability chain path."""
    CAP = "cap"
    FOR_EACH = "for_each"
    COLLECT = "collect"


class StrandStep:
    """Information about a single step in a capability chain path."""

    __slots__ = (
        "token_id", "step_type", "from_spec", "to_spec",
        "cap_urn", "step_title", "specificity_val",
        "media_def",
        "input_is_sequence", "output_is_sequence", "output_urn",
        "inputs",
    )

    def __init__(
        self,
        step_type: StrandStepType,
        from_spec: MediaUrn,
        to_spec: MediaUrn,
        cap_urn: Optional[CapUrn] = None,
        step_title: str = "",
        specificity_val: int = 0,
        media_def: Optional[MediaUrn] = None,
        input_is_sequence: bool = False,
        output_is_sequence: bool = False,
        inputs: Optional[List["CapInput"]] = None,
        token_id: Optional[str] = None,
        output_urn: Optional[MediaUrn] = None,
    ):
        # Stable per-step identity, minted once when the step is created (the
        # very source of a resolved strand) unless the caller preserves an
        # existing one (e.g. deserialization). It is the single key that ties
        # this element of the realized graph to every live update the run
        # emits for it, so a repeated cap URN in one strand is never
        # ambiguous.
        self.token_id = (
            StepToken.parse(token_id) if token_id is not None else StepToken.mint()
        )
        self.step_type = step_type
        self.from_spec = from_spec
        self.to_spec = to_spec
        self.cap_urn = cap_urn
        self.step_title = step_title
        self.specificity_val = specificity_val
        self.media_def = media_def
        self.input_is_sequence = input_is_sequence
        # Whether the output this step takes produces a sequence.
        self.output_is_sequence = output_is_sequence
        # The output this step takes, when it is not the cap's main one: that
        # output's media URN, its identity in the definition (never its name,
        # which is a label). None: the main output. Only meaningful for CAP
        # steps.
        self.output_urn = output_urn
        # ALL of this cap step's data-flow inputs — the primary (stdin) input
        # plus any convergence inputs — each naming its producer explicitly.
        # Only meaningful for CAP steps; None for ForEach/Collect.
        self.inputs = inputs

    def title(self) -> str:
        if self.step_type == StrandStepType.CAP:
            return self.step_title
        elif self.step_type == StrandStepType.FOR_EACH:
            return "ForEach"
        elif self.step_type == StrandStepType.COLLECT:
            return "Collect"
        return ""

    def specificity(self) -> int:
        if self.step_type == StrandStepType.CAP:
            return self.specificity_val
        return 0

    def get_cap_urn(self) -> Optional[CapUrn]:
        if self.step_type == StrandStepType.CAP:
            return self.cap_urn
        return None

    def is_cap(self) -> bool:
        return self.step_type == StrandStepType.CAP


class Strand:
    """Information about a complete capability chain path."""

    __slots__ = (
        "steps", "source_media_urn", "target_media_urn",
        "total_steps", "cap_step_count", "description",
    )

    def __init__(
        self,
        steps: List[StrandStep],
        source_media_urn: MediaUrn,
        target_media_urn: MediaUrn,
        total_steps: int,
        cap_step_count: int,
        description: str,
    ):
        self.steps = steps
        self.source_media_urn = source_media_urn
        self.target_media_urn = target_media_urn
        self.total_steps = total_steps
        self.cap_step_count = cap_step_count
        self.description = description

    def route_steps(self) -> List[RouteStep]:
        """The strand's steps as the proved model reads a route; a Collect, which
        the model does not hold and no search synthesizes, is left out."""
        steps = []
        for step in self.steps:
            if step.is_cap():
                steps.append(RouteStep.cap(step.cap_urn, step.to_spec, bool(step.input_is_sequence), bool(step.output_is_sequence)))
            elif step.step_type == StrandStepType.FOR_EACH:
                steps.append(RouteStep.for_each())
        return steps

    def knit(self, registry) -> "Machine":
        """Convert this resolved path to a Machine via the cap registry.

        The registry is required for source-to-cap-arg assignment matching.
        Raises MachineAbstractionError on resolution failure.
        """
        from capdag.machine.graph import Machine
        return Machine.from_strand(self, registry)

    def to_machine_notation(self, registry) -> str:
        """Serialize to ALIASED one-line machine notation — the "store aliased"
        form used for path generation and persistence.

        Each cap is rendered by its registered display alias (shortest name,
        ties alphabetical) when one exists, referenced directly in the wiring
        with no header; un-aliased caps keep their synthetic ``edge_N`` token +
        ``[edge_N cap:...]`` header. The canonical alias-independent identity
        still comes from the no-arg ``Machine.to_machine_notation``.

        The registry is required both for source-to-cap-arg assignment matching
        and for reverse-resolving URNs to aliases.
        """
        return self.knit(registry).to_machine_notation_aliased(registry, "bracketed")


class ReachableTargetInfo:
    """Information about a reachable target from a source media type: a node a
    route reaches, one target however many file types it may be.
    ``media_def`` is what its routes give, and ``bookends`` the file types it
    ends on, in structural order: one, or one for each shape it may have;
    empty for a target that ends on a live output alone. ``output`` is the
    live output the target feeds, by its reference: a route reaching it as a
    sequence ends on that output's content; None when it feeds none."""

    __slots__ = ("media_def", "bookends", "output", "display_name", "min_path_length", "path_count")

    def __init__(
        self,
        media_def: MediaUrn,
        display_name: str,
        min_path_length: int,
        path_count: int,
        bookends: Optional[List[MediaUrn]] = None,
        output: Optional[MediaUrn] = None,
    ):
        self.media_def = media_def
        self.bookends: List[MediaUrn] = list(bookends) if bookends is not None else []
        self.output = output
        self.display_name = display_name
        self.min_path_length = min_path_length
        self.path_count = path_count


# ---------------------------------------------------------------------------
# PathFindingEvent hierarchy
# ---------------------------------------------------------------------------

@dataclass
class PathFindingEventDepthComplete:
    """Emitted when one IDDFS depth pass is complete."""
    depth: int
    max_depth: int
    nodes_explored: int
    paths_found: int


@dataclass
class PathFindingEventPathFound:
    """Emitted when a path is found."""
    path: Strand


@dataclass
class PathFindingEventComplete:
    """Emitted when path finding is fully done."""
    total_paths: int
    total_nodes_explored: int


PathFindingEvent = (
    PathFindingEventDepthComplete
    | PathFindingEventPathFound
    | PathFindingEventComplete
)


_STEP_RANK = {
    StrandStepType.CAP: 0,
    StrandStepType.FOR_EACH: 1,
    StrandStepType.COLLECT: 2,
}


def _cmp(a, b) -> int:
    return (a > b) - (a < b)


def _optional_media_key(media: Optional[MediaUrn]) -> tuple:
    """The main output (None) before any named one, as the reference orders
    an absent output URN."""
    return (0,) if media is None else (1, media.ordering_key())


def _compare_steps(a: StrandStep, b: StrandStep) -> int:
    """Structural order of two strand steps: a cap before a ForEach before a
    Collect; caps by their cap URNs' structural order and then the output
    they take; ForEach and Collect by their media definition; then each
    step's from_spec and to_spec by the media URN's structural order."""
    rank = _cmp(_STEP_RANK[a.step_type], _STEP_RANK[b.step_type])
    if rank != 0:
        return rank
    if a.step_type == StrandStepType.CAP:
        detail = _cmp(a.cap_urn.ordering_key(), b.cap_urn.ordering_key()) or _cmp(
            _optional_media_key(a.output_urn), _optional_media_key(b.output_urn)
        )
    else:
        detail = _cmp(a.media_def.ordering_key(), b.media_def.ordering_key())
    if detail != 0:
        return detail
    return _cmp(a.from_spec.ordering_key(), b.from_spec.ordering_key()) or _cmp(
        a.to_spec.ordering_key(), b.to_spec.ordering_key()
    )


def _compare_paths(a: Strand, b: Strand) -> int:
    """Path order: fewest cap steps first (ForEach and Collect do not count),
    then the highest sum of step specificities, then the steps compared
    structurally in turn, the shorter path first when one is a prefix of the
    other. No URN is compared as text."""
    by_count = _cmp(a.cap_step_count, b.cap_step_count)
    if by_count != 0:
        return by_count
    by_specificity = _cmp(
        sum(s.specificity() for s in b.steps), sum(s.specificity() for s in a.steps)
    )
    if by_specificity != 0:
        return by_specificity
    for step_a, step_b in zip(a.steps, b.steps):
        by_step = _compare_steps(step_a, step_b)
        if by_step != 0:
            return by_step
    return _cmp(len(a.steps), len(b.steps))


class LiveCapFab:
    """Precomputed graph of capabilities for path finding.

    Only Cap edges are stored in the graph.  ForEach edges are synthesized
    dynamically in _get_outgoing_edges() when is_sequence=True and there are
    scalar consumers reachable from the source node.
    """

    def __init__(self):
        self._edges: List[LiveMachinePlanEdge] = []
        # Keyed by parsed URNs, told apart by their tags, never their text.
        self._outgoing: Dict[MediaUrn, List[int]] = defaultdict(list)
        self._incoming: Dict[MediaUrn, List[int]] = defaultdict(list)
        self._nodes: Set[MediaUrn] = set()
        self._cap_to_edges: Dict[CapUrn, List[int]] = defaultdict(list)
        # The nodes that end on bookends (sources or targets of a transmute),
        # each with the bookends it ends on: one for each shape the node may
        # have, the published file type that shape is read complete
        # (MediaUrn.ends_on). A node of one shape that is a file type ends on
        # that file type; a node any of whose shapes is no file type ends on
        # none and is not listed. Computed at sync time from the bookends the
        # graph is given (sync_from_caps) or reads from its registry
        # (sync_from_cap_urns, from_fabric).
        self._bookend_nodes: Dict[MediaUrn, List[MediaUrn]] = {}
        # Every bookend this graph knows, in structural order: each media
        # definition it was given, or read from the registry, that lists a
        # file extension. A plan's source is held to them (admits_source), whether
        # or not it is a node.
        self._bookends: List[MediaUrn] = []
        # The content each live feed of the fabric delivers (a live media
        # definition's metadata.content), in structural order: a plan begins
        # on one as a sequence (admits_source).
        self._live_contents: List[MediaUrn] = []
        # Each live output of the fabric, its reference and the content it
        # takes (a live output definition's metadata.content), in reference
        # order: a route whose node is wholly inside one output's content,
        # arriving as a sequence, ends there.
        self._live_outputs: List[Tuple[MediaUrn, MediaUrn]] = []

    def clear(self):
        """Clear the graph completely."""
        self._edges.clear()
        self._outgoing.clear()
        self._incoming.clear()
        self._nodes.clear()
        self._cap_to_edges.clear()
        self._bookend_nodes.clear()
        self._bookends = []
        self._live_contents = []
        self._live_outputs = []

    def is_bookend(self, urn: MediaUrn) -> bool:
        """Whether the given node ends on bookends: every shape it may have is
        a file type, so whatever a route reaching it gives can sit on disk as
        a file.

        Strand bookends (transmute source or target) MUST end on bookends.
        Internal URNs that appear as cap inputs/outputs but do not name a
        concrete file format (wildcards like ``media:enc=utf8``, primitives
        like ``media:integer;numeric``, role markers like
        ``media:enc=utf8;page``) are tracked as nodes for path-finding but end
        on no bookend and never appear as transmute sources/targets.
        """
        return urn in self._bookend_nodes

    def ends_on(self, node: MediaUrn) -> List[MediaUrn]:
        """The bookends ``node`` ends on, one for each shape it may have;
        empty when it ends on none."""
        return list(self._bookend_nodes.get(node, []))

    def bookends(self) -> List[MediaUrn]:
        """Every bookend this graph knows, in structural order: the file types
        a plan may begin on (``admits_source``) and end on, each a media
        definition that lists file extensions. Mirrors Rust's
        ``LiveCapFab::bookends``."""
        return list(self._bookends)

    @staticmethod
    def _reaches(node: MediaUrn, target: MediaUrn) -> bool:
        """Whether a route reaching ``node`` reaches ``target``: what the node
        holds, read complete, is inside the target, read open. A node that may
        also be something outside the target (``…;?list;?record`` for a JSON
        record target) does not reach it: a possibility is no guarantee."""
        return node.satisfies(target)

    def _arrives(self, node: MediaUrn, is_sequence: bool, target: MediaUrn) -> bool:
        """Whether a route arrives at ``target`` at ``node``, holding a sequence
        when ``is_sequence``: the node is inside the target (``_reaches``) and
        ends a plan, all one way: it ends on bookends (``is_bookend``), or,
        arriving as a sequence, it is wholly inside one live output's content
        (``output_fed``). A node inside the target that ends neither way
        (content no file holds, such as JSON a save cap has yet to write) is a
        step on the way, searched past like any other. A target that names a
        live output's reference is that output's content, and only a route
        ending on that output arrives at it. Mirrors Rust
        ``LiveCapFab::arrives``."""
        if any(reference.is_equivalent(target) for reference, _ in self._live_outputs):
            fed = self.output_fed(node)
            return is_sequence and fed is not None and fed.is_equivalent(target)
        return self._reaches(node, target) and (
            self.is_bookend(node) or (is_sequence and self.output_fed(node) is not None)
        )

    def _answer(
        self,
        node: MediaUrn,
        is_sequence: bool,
        last: Optional[Tuple[CapUrn, MediaUrn]],
        target: MediaUrn,
        holds_file: bool,
    ) -> Optional[MediaUrn]:
        """What of a route that ends at ``node``, holding a sequence when
        ``is_sequence``, answers ``target``; None when it does not end there.

        It is what the route gives where it arrives (``_arrives``); and when no
        file type is inside the target (``holds_file``), a route whose last step
        is a save cap, read from its declaration, is answered by the value that
        cap takes: the transcript a ``.json`` file is saved from. The proved
        model decides both (``route_answer``). ``last`` is that step's cap and
        what it takes; None for a step that gives another output of its cap
        than the main one. Mirrors Rust ``LiveCapFab::answer``."""
        if any(reference.is_equivalent(target) for reference, _ in self._live_outputs):
            return node if self._arrives(node, is_sequence, target) else None
        if not self.is_bookend(node) and not (is_sequence and self.output_fed(node) is not None):
            return None
        return route_answer(holds_file, target, node, None if holds_file else last)

    def _route_answer(self, route: Strand, target: MediaUrn) -> MediaUrn:
        """What of ``route``, found for ``target``, answers it: what the route
        gives, or the value its last cap saves. Mirrors Rust
        ``LiveCapFab::route_answer``."""
        if self._reaches(route.target_media_urn, target):
            return route.target_media_urn
        last = route.steps[-1]
        if last.is_cap() and last.output_urn is None and self._reaches(last.from_spec, target):
            return last.from_spec
        # A target that names a live output is its content, which the route gives.
        return route.target_media_urn

    def _a_save_answers(self, node: MediaUrn, target: MediaUrn, holds_file: bool) -> bool:
        """Whether one save of ``node`` answers ``target``. Mirrors Rust
        ``LiveCapFab::a_save_answers``."""
        return (
            not holds_file
            and self._reaches(node, target)
            and any(
                answer is not None and not answer.is_equivalent(edge.to_spec)
                for edge, out_seq in self._get_outgoing_edges(node, False)
                for answer in [self._answer(edge.to_spec, out_seq, edge.main_cap(), target, holds_file)]
            )
        )

    def _in_route_order(self, target: MediaUrn, is_sequence: bool, routes: List[Strand]) -> List[Strand]:
        """The routes to ``target`` in the proved model's order
        (``routes_in_order``): the nearest to what was asked first, measured as
        dispatch ranks caps by what of the route answers the target
        (``_route_answer``); then fewer cap steps, the joins of a route that gives
        one result for the whole not counted; then one result for the whole before
        one for each part; then the higher total specificity. Routes equal in all
        of these keep ``_compare_paths``'
        structural order, which they are handed to the model in."""
        routes = sorted(routes, key=functools.cmp_to_key(_compare_paths))
        order = routes_in_order(
            is_sequence,
            target,
            [(route.route_steps(), self._route_answer(route, target)) for route in routes],
        )
        return [routes[index] for index in order]

    def output_fed(self, node: MediaUrn) -> Optional[MediaUrn]:
        """The live output a route ending at ``node`` feeds, by its reference:
        the one live output whose content ``node``, read complete, is wholly
        inside. None when no output's content holds it, or when several do: a
        node inside different outputs' contents is a step on the way. Mirrors
        Rust ``LiveCapFab::output_fed``."""
        fed = [reference for reference, content in self._live_outputs if node.satisfies(content)]
        return fed[0] if len(fed) == 1 else None

    def set_live_outputs(self, outputs) -> None:
        """The fabric's live outputs, each ``(reference, content)``
        (``FabricRegistry.live_output_defs``). A route may end on one's
        content as a sequence. A graph knows none until it is told. Mirrors
        Rust ``LiveCapFab::set_live_outputs``."""
        distinct = set(outputs)
        self._live_outputs = sorted(
            distinct, key=lambda pair: (MediaUrn.ordering_key(pair[0]), MediaUrn.ordering_key(pair[1]))
        )

    def sync_from_caps(self, caps, bookend_urns: Set[MediaUrn]) -> None:
        """Rebuild the graph from a list of Cap definitions.

        ``bookend_urns`` are the bookends: media definitions that list file
        extensions. Each node in the graph is marked with the bookends among
        them it ends on, once per sync; lookups during traversal make no
        registry call.
        """
        self.clear()
        for cap in caps:
            self.add_cap(cap)
        self._refresh_bookends(bookend_urns)

    def set_bookends(self, bookend_urns: Set[MediaUrn]) -> None:
        """Recompute which nodes end on bookends, and on which, from
        ``bookend_urns``. Public so callers that build the graph
        incrementally via ``add_cap`` (e.g. tests) can refresh the bookend set
        independently of a full sync."""
        self._refresh_bookends(bookend_urns)

    def _refresh_bookends(self, bookend_urns: Set[MediaUrn]) -> None:
        """Recompute which nodes end on bookends, and on which, from the
        supplied registry snapshot."""
        bookends = sorted(bookend_urns, key=MediaUrn.ordering_key)
        self._bookend_nodes = self._nodes_ending_on(self._nodes, bookends)
        self._bookends = bookends

    def set_live_contents(self, contents) -> None:
        """The content each live feed of the fabric delivers: a live media
        definition's ``metadata.content``. A plan begins on one of them as a
        sequence. A graph knows none until it is told. Mirrors Rust
        ``LiveCapFab::set_live_contents``."""
        # A media URN is told apart by its parsed tags, never by its text.
        distinct = set(contents)
        self._live_contents = sorted(distinct, key=MediaUrn.ordering_key)

    def admits_source(self, source: MediaUrn, is_sequence: bool) -> bool:
        """Whether a plan may begin on ``source``, and how: the ``is_sequence``
        to plan it with, given the one the caller asked for. The one place a
        source is admitted: every search asks it before anything is searched.
        Mirrors Rust ``LiveCapFab::admits_source``.

        - A file type is planned as asked: what ``source`` is labelled ends on
          bookends, each shape it may have, read complete, a media definition
          that lists file extensions (``MediaUrn.ends_on``).
        - A live feed's content, equivalent to what a live media definition
          pairs with its feed (``set_live_contents``), is planned as a
          sequence, what a feed delivers, whatever was asked.
        - Any other source, content no live feed delivers, is a step on the
          way that a plan never begins on: it becomes a file only through a
          save cap. It raises ``SourceNotAFileTypeError`` naming it.

        A plan ends only on a bookend, whatever it begins on."""
        if source.ends_on(self._bookends) is not None:
            return is_sequence
        if any(content.is_equivalent(source) for content in self._live_contents):
            return True
        raise SourceNotAFileTypeError(source)

    @staticmethod
    def _nodes_ending_on(
        nodes: Set[MediaUrn], bookends: List[MediaUrn]
    ) -> Dict[MediaUrn, List[MediaUrn]]:
        """Each of ``nodes`` that ends on ``bookends``, with the bookends it
        ends on, each named once."""
        ending: Dict[MediaUrn, List[MediaUrn]] = {}
        for node in nodes:
            ends = node.ends_on(bookends)
            if ends is None:
                continue
            ending[node] = sorted(set(ends), key=MediaUrn.ordering_key)
        return ending

    async def sync_from_cap_urns(self, cap_urns: List[str], registry) -> None:
        """Rebuild the graph from cap URN strings using the registry, each
        node marked with the bookends it ends on, read from the registry as
        the whole fabric's graph reads them (:meth:`bookends_in`), whatever
        the cache holds. When they cannot be had, the registry's error is
        raised.

        A definition the cache does not hold is fetched before the graph is
        built, every one at once, and the fetch writes it to the cache, so
        this graph holds it and a later one finds it cached. A cap the fabric
        manifest defines no definition of is dropped, said once; a fetch that
        fails otherwise raises. Mirrors Rust
        ``LiveCapFab::sync_from_cap_urns``."""
        import asyncio
        import logging
        from capdag.fabric.registry import NotFoundError
        from capdag.standard.caps import identity_urn

        self.clear()

        all_caps = await registry.get_cached_caps()

        # Each advertised cap, in the order advertised: its definition when
        # the cache holds it, else None and the URN to fetch it by.
        advertised = []
        for cap_urn_str in cap_urns:
            cap_urn = CapUrn.from_string(cap_urn_str)

            if cap_urn.is_equivalent(identity_urn()):
                continue

            matching_cap = next(
                (registry_cap for registry_cap in all_caps if cap_urn.is_equivalent(registry_cap.urn)),
                None,
            )
            advertised.append((cap_urn_str, matching_cap))

        to_fetch = [raw for raw, held in advertised if held is None]
        fetched = dict(zip(
            to_fetch,
            await asyncio.gather(*(registry.get_cap(raw) for raw in to_fetch), return_exceptions=True),
        ))

        for raw, held in advertised:
            if held is not None:
                self.add_cap(held)
                continue
            result = fetched[raw]
            if isinstance(result, NotFoundError):
                logging.getLogger(__name__).warning(
                    "[LiveCapFab] dropped: the cartridge advertises '%s', a cap the fabric defines no definition of (%s)",
                    raw,
                    result,
                )
                continue
            if isinstance(result, BaseException):
                raise result
            self.add_cap(result)

        self._refresh_bookends(await self.bookends_in(registry))

    async def bookends_in(self, registry) -> Set[MediaUrn]:
        """The bookends of this graph in ``registry``'s fabric: the media
        definitions the manifest publishes that list file extensions
        (``StoredMediaDef.is_bookend``), whatever their URNs' tags. Each of
        the fabric's file types (``FabricRegistry.file_type_bookends``), so a
        plan may begin on any type a file is detected as, and each one a shape
        of a node is, so a plan may begin or end on any file type a cap takes
        or gives.

        Which published definitions the shapes of the nodes are is the proved
        ``endsOn``'s answer for each node, which the registry works out once
        per node for its manifest and keeps
        (``FabricRegistry.nodes_ending_on_published``).

        Nothing comes from what the cache happens to hold: the definitions not
        cached are fetched. One that cannot be had raises the registry's error
        naming it, never a set with a part of the fabric's file types missing.
        Mirrors Rust ``LiveCapFab::bookends_in``.
        """
        shapes: Set[MediaUrn] = set()
        for node_shapes in registry.nodes_ending_on_published(self._nodes).values():
            shapes.update(node_shapes)
        bookends: Set[MediaUrn] = set(await registry.file_type_bookends())
        for shape in sorted(shapes, key=MediaUrn.ordering_key):
            if shape not in bookends and (await registry.get_media_def(str(shape))).is_bookend():
                bookends.add(shape)
        return bookends

    @classmethod
    async def from_fabric(cls, registry) -> "LiveCapFab":
        """The graph of the whole fabric: every cap the registry's pinned
        manifest names (``FabricRegistry.manifest_caps``), each node marked
        with the bookends it ends on: for each shape it may have, the bookend
        that shape is, read complete.

        Its bookends are read from the registry (:meth:`bookends_in`). It
        knows the content each of the fabric's live feeds delivers
        (``FabricRegistry.live_source_defs``), which a plan begins on as a
        sequence.

        Nothing comes from what the cache happens to hold: the caps and the
        media definitions not cached are fetched. A cap or a definition that
        cannot be had raises the registry's error naming it, never a graph
        with a part of the fabric missing. Mirrors Rust
        ``LiveCapFab::from_fabric``.
        """
        caps = await registry.manifest_caps()
        fab = cls()
        for cap in caps:
            fab.add_cap(cap)
        fab._refresh_bookends(await fab.bookends_in(registry))
        fab.set_live_contents(await cls.live_contents_of(registry))
        fab.set_live_outputs(await cls.live_outputs_of(registry))
        return fab

    @staticmethod
    async def live_outputs_of(registry) -> List[Tuple[MediaUrn, MediaUrn]]:
        """Each live output of ``registry``'s fabric, its reference and the
        content it takes (``FabricRegistry.live_output_defs``)."""
        return [
            (MediaUrn.from_string(reference), MediaUrn.from_string(content))
            for reference, content, _ in await registry.live_output_defs()
        ]

    @staticmethod
    async def live_contents_of(registry) -> List[MediaUrn]:
        """The content each live feed of ``registry``'s fabric delivers
        (``FabricRegistry.live_source_defs``)."""
        return [MediaUrn.from_string(content) for _, content, _ in await registry.live_source_defs()]

    def add_cap(self, cap) -> None:
        """Add a capability as an edge in the graph."""
        from capdag.standard.caps import identity_urn

        # Abstract caps are dispatch umbrellas, backed by no cartridge and never a
        # runnable edge. Nor is a cap whose main input is an instruction a step the
        # planner takes by itself: nothing in a text's type tells a prompt from a
        # report. A machine that names either runs it.
        if cap.is_abstract or cap.takes_instruction():
            return

        in_spec_str = cap.urn.in_spec()
        out_spec_str = cap.urn.out_spec()

        if not in_spec_str or not out_spec_str:
            return

        # Skip identity caps
        if cap.urn.is_equivalent(identity_urn()):
            return

        try:
            from_spec = MediaUrn.from_string(in_spec_str)
        except Exception:
            return

        try:
            to_spec = MediaUrn.from_string(out_spec_str)
        except Exception:
            return

        # A sink (`out=media:void`) produces nothing, so a path cannot go on
        # through it: it has no main output, and declares no other. Every type
        # conforms to `media:`, so an edge to `media:void` would let a path
        # continue from a value that never exists into any cap that takes
        # anything.
        if to_spec.is_void():
            return

        input_is_sequence, output_is_sequence = cap.sequence_shape()
        self._push_cap_edge(cap, from_spec, to_spec, input_is_sequence, output_is_sequence, None)

        # Every other output the cap declares is reachable too: an edge from
        # the cap's input to that output's own type. An output that carries the
        # input unchanged (a router's) has no type of its own to reach.
        main = cap.main_output()
        for output in cap.get_outputs():
            if output.carries is not None:
                continue
            if main is not None and main.media_urn == output.media_urn:
                continue
            output_urn = MediaUrn.from_string(output.media_urn)
            self._push_cap_edge(
                cap, from_spec, output_urn, input_is_sequence, output.is_sequence, output_urn
            )

    def _push_cap_edge(
        self,
        cap,
        from_spec: MediaUrn,
        to_spec: MediaUrn,
        input_is_sequence: bool,
        output_is_sequence: bool,
        output_urn: Optional[MediaUrn],
    ) -> None:
        """Store one edge of `cap`, from its input to one of its outputs."""
        edge_idx = len(self._edges)
        self._edges.append(
            LiveMachinePlanEdge(
                from_spec=from_spec,
                to_spec=to_spec,
                edge_type=LiveMachinePlanEdgeType.CAP,
                cap_urn=cap.urn,
                cap_title=cap.title,
                specificity_val=cap.urn.specificity(),
                input_is_sequence=input_is_sequence,
                output_is_sequence=output_is_sequence,
                output_urn=output_urn,
            )
        )

        self._outgoing[from_spec].append(edge_idx)
        self._incoming[to_spec].append(edge_idx)
        self._nodes.add(from_spec)
        self._nodes.add(to_spec)
        self._cap_to_edges[cap.urn].append(edge_idx)

    def stats(self) -> Tuple[int, int]:
        """Return (node_count, edge_count)."""
        return len(self._nodes), len(self._edges)

    def _get_outgoing_edges(
        self,
        source: MediaUrn,
        is_sequence: bool,
    ) -> List[Tuple[LiveMachinePlanEdge, bool]]:
        """Get all edges reachable from source given is_sequence context.

        Returns a list of (edge, out_is_sequence) pairs.

        For Cap edges:
          - If is_sequence and not edge.input_is_sequence: skip (needs ForEach first).
          - Otherwise: include with out_is_sequence = edge.output_is_sequence.

        Synthesizes a ForEach edge when is_sequence=True and there is at least
        one Cap edge with not input_is_sequence whose from_spec source satisfies.

        A source is what a step gave or a file's detected type, a complete
        thing: what it does not mention it does not have, so it takes an edge
        whose input it satisfies.
        """
        results: List[Tuple[LiveMachinePlanEdge, bool]] = []
        needs_foreach = False

        for edge in self._edges:
            if edge.edge_type != LiveMachinePlanEdgeType.CAP:
                continue
            if not source.satisfies(edge.from_spec):
                continue
            if is_sequence and not edge.input_is_sequence:
                # Sequence data reaching a scalar cap — ForEach must be synthesized.
                needs_foreach = True
                continue
            # The main output's runtime type follows the cap URN's effect: what
            # the cap gives for what it is sent (an effect=patch cap keeps what
            # it does not change). Any other output gives its own type.
            taken = edge
            if edge.output_urn is None:
                try:
                    given = edge.cap_urn.infer_runtime_output_media(source)
                except CapUrnError:
                    continue
                taken = LiveMachinePlanEdge(
                    from_spec=source,
                    to_spec=given,
                    edge_type=edge.edge_type,
                    cap_urn=edge.cap_urn,
                    cap_title=edge.cap_title,
                    specificity_val=edge.specificity_val,
                    input_is_sequence=edge.input_is_sequence,
                    output_is_sequence=edge.output_is_sequence,
                )
            results.append((taken, taken.output_is_sequence))

        # Synthesize a ForEach edge so path finding can iterate into scalar caps.
        if is_sequence and needs_foreach:
            synthetic = LiveMachinePlanEdge(
                from_spec=source,
                to_spec=source,
                edge_type=LiveMachinePlanEdgeType.FOR_EACH,
            )
            results.append((synthetic, False))

        return results

    def get_reachable_targets(
        self,
        source: MediaUrn,
        is_sequence: bool,
        max_depth: int = 10,
    ) -> List[ReachableTargetInfo]:
        """BFS reachability from source. Returns the bookends the reached
        nodes end on, one target each, sorted by (min_path_length,
        display_name). A source a plan may not begin on is refused
        (``admits_source``)."""
        is_sequence = self.admits_source(source, is_sequence)
        # The third key member tracks whether a synthesized ForEach still needs
        # its immediately following scalar-input cap.
        # Keyed by the parsed media URN (told apart by its tags, never its
        # text) with the cardinality flags.
        visited_nodes: Set[Tuple[MediaUrn, bool, bool]] = set()
        # visited maps each reached media URN → ReachableTargetInfo.
        visited: Dict[MediaUrn, ReachableTargetInfo] = {}
        # The targets some route reaches as a sequence, not waiting on a
        # ForEach: they may end on a live output.
        reached_sequence: Set[MediaUrn] = set()
        queue: deque = deque()

        # Seed with outgoing edges from source
        # Each state also carries whether the route so far arrives with a sequence:
        # a value is alone when it is no sequence and no item of a map.
        for edge, out_seq in self._get_outgoing_edges(source, is_sequence):
            if not self._reaches_another(edge, source, is_sequence, is_sequence):
                continue
            queue.append((
                edge.to_spec,
                out_seq,
                edge.edge_type == LiveMachinePlanEdgeType.FOR_EACH,
                self._arrives_as_sequence_after(edge, is_sequence),
                1,
            ))

        while queue:
            current_urn, cur_is_seq, pending_foreach, arrives_seq, depth = queue.popleft()
            if depth > max_depth:
                continue

            node_key = (current_urn, cur_is_seq, pending_foreach, arrives_seq)
            if node_key in visited_nodes:
                if not pending_foreach:
                    current_key = current_urn
                    if current_key in visited:
                        info = visited[current_key]
                        info.path_count += 1
                        if depth < info.min_path_length:
                            info.min_path_length = depth
                continue
            visited_nodes.add(node_key)

            if not pending_foreach:
                current_key = current_urn
                if cur_is_seq:
                    reached_sequence.add(current_key)
                if current_key in visited:
                    info = visited[current_key]
                    info.path_count += 1
                    if depth < info.min_path_length:
                        info.min_path_length = depth
                else:
                    visited[current_key] = ReachableTargetInfo(
                        media_def=current_urn,
                        display_name=str(current_urn),
                        min_path_length=depth,
                        path_count=1,
                    )

            for edge, out_seq in self._get_outgoing_edges(current_urn, cur_is_seq):
                if pending_foreach and not self._can_follow_foreach(edge):
                    continue
                if not self._reaches_another(edge, current_urn, cur_is_seq, arrives_seq):
                    continue
                queue.append((
                    edge.to_spec,
                    out_seq,
                    edge.edge_type == LiveMachinePlanEdgeType.FOR_EACH,
                    self._arrives_as_sequence_after(edge, arrives_seq),
                    depth + 1,
                ))

        # The targets are the reached nodes that end on bookends, each one
        # target however many file types it may be, carrying the bookends it
        # ends on and every route to it; ``visited`` already merged the nodes
        # by equivalence. Reachability in the cap graph includes URNs that
        # exist only as cap-input wildcards (e.g. `media:enc=utf8`,
        # `media:integer;numeric`): such a node ends on no bookend and is no
        # target. A node equivalent to the source is not listed: a round trip
        # offers what the source already is. The bookends are precomputed at
        # sync time from the live media registry — no registry call here.
        targets: List[ReachableTargetInfo] = []
        for reached in visited.values():
            if reached.media_def.is_equivalent(source):
                continue
            bookends = self.ends_on(reached.media_def)
            # A route reaching it as a sequence may end on a live output.
            output = self.output_fed(reached.media_def) if reached.media_def in reached_sequence else None
            if not bookends and output is None:
                continue
            reached.bookends = bookends
            reached.output = output
            targets.append(reached)

        # Sort: min_path_length ascending, then display_name
        results = sorted(
            targets,
            key=lambda r: (r.min_path_length, r.display_name),
        )
        return results

    def _distances_to_exact_target(
        self,
        source: MediaUrn,
        target: MediaUrn,
        holds_file: bool,
        is_sequence: bool,
        max_depth: int,
    ) -> Optional[Dict[Tuple[MediaUrn, bool, bool], int]]:
        """How few steps each search state reachable from the source is from
        the target, for the states the target is reachable from within
        ``max_depth`` of the source; None when no step reaches the target at
        all.

        A state is ``(media, is_sequence, pending_foreach)``, as the path
        search walks it. The states are found forward from the source over the
        edges ``_get_outgoing_edges`` gives, and the distances backward over
        those same steps from the states that arrive at the target
        (``_arrives``), and from those one save of which answers it
        (``_a_save_answers``), one step away. A state missing from the map
        cannot reach the target but by the save that answers it; one at
        distance d cannot reach it in fewer than d steps.
        """
        start = (source, is_sequence, False)
        steps_into: Dict[Tuple[MediaUrn, bool, bool], List[Tuple[MediaUrn, bool, bool]]] = defaultdict(list)
        target_states: Set[Tuple[MediaUrn, bool, bool]] = set()
        saved_from: List[Tuple[MediaUrn, bool, bool]] = []
        seen = {start}
        queue = deque([(source, is_sequence, False, 0)])
        while queue:
            current, current_is_seq, pending_foreach, depth = queue.popleft()
            if depth >= max_depth:
                continue
            from_state = (current, current_is_seq, pending_foreach)
            if not current_is_seq and self._a_save_answers(current, target, holds_file):
                saved_from.append(from_state)
            for edge, out_seq in self._get_outgoing_edges(current, current_is_seq):
                if pending_foreach and not self._can_follow_foreach(edge):
                    continue
                next_pending = edge.edge_type == LiveMachinePlanEdgeType.FOR_EACH
                next_state = (edge.to_spec, out_seq, next_pending)
                steps_into[next_state].append(from_state)
                # The target: a media inside it, reached by a step, not
                # waiting on a ForEach's cap.
                if not next_pending and self._arrives(edge.to_spec, out_seq, target):
                    target_states.add(next_state)
                if next_state not in seen:
                    seen.add(next_state)
                    queue.append((edge.to_spec, out_seq, next_pending, depth + 1))
        distances = {state: 0 for state in target_states}
        for state in saved_from:
            distances.setdefault(state, 1)
        if not distances:
            return None
        # The states nearest the target first.
        backward = deque(sorted(distances, key=distances.__getitem__))
        while backward:
            state = backward.popleft()
            for before in steps_into.get(state, []):
                if before not in distances:
                    distances[before] = distances[state] + 1
                    backward.append(before)
        return distances

    def find_paths_to_exact_target(
        self,
        source: MediaUrn,
        target: MediaUrn,
        is_sequence: bool,
        max_depth: int = 10,
        max_paths: int = 20,
    ) -> List[Strand]:
        """Iterative deepening DFS to the routes to ``target``, read open: a
        route ends where its node, read complete, is inside the target
        (``_reaches``), or its last step saves a value inside it (``_answer``),
        and names what it gives as its ``target_media_urn``.
        It steps only into states the target is within reach of, and returns
        the routes in ``_in_route_order``. A source a plan may not begin on is
        refused (``admits_source``)."""
        is_sequence = self.admits_source(source, is_sequence)
        holds_file = target.holds_file(self._bookends)
        distances = self._distances_to_exact_target(source, target, holds_file, is_sequence, max_depth)
        if distances is None:
            return []
        results: List[Strand] = []

        for depth_limit in range(1, max_depth + 1):
            if len(results) >= max_paths:
                break
            visited: Set[Tuple[MediaUrn, bool, bool]] = set()
            self._iddfs_find(
                original_source=source,
                source_is_sequence=is_sequence,
                current=source,
                target=target,
                holds_file=holds_file,
                is_sequence=is_sequence,
                distances=distances,
                path=[],
                visited=visited,
                depth_limit=depth_limit,
                max_paths=max_paths,
                results=results,
            )

        return self._in_route_order(target, is_sequence, results)

    def find_paths_streaming(
        self,
        source: MediaUrn,
        target: MediaUrn,
        is_sequence: bool,
        max_depth: int,
        max_paths: int,
        cancelled: Optional[threading.Event],
        on_event: Callable[[PathFindingEvent], None],
    ) -> List[Strand]:
        """Iterative deepening DFS that streams events to on_event.

        cancelled: a threading.Event that, if set, will stop the search.
        on_event: called with PathFindingEventDepthComplete after each depth,
                  PathFindingEventPathFound for each found path (after sort),
                  and PathFindingEventComplete at the end.

        A source a plan may not begin on is refused (``admits_source``)
        before any event.
        """
        is_sequence = self.admits_source(source, is_sequence)
        holds_file = target.holds_file(self._bookends)
        distances = self._distances_to_exact_target(source, target, holds_file, is_sequence, max_depth)
        if distances is None:
            return []
        results: List[Strand] = []
        total_nodes_explored = 0

        for depth_limit in range(1, max_depth + 1):
            if len(results) >= max_paths:
                break
            if cancelled is not None and cancelled.is_set():
                break

            visited: Set[Tuple[MediaUrn, bool, bool]] = set()
            paths_before = len(results)

            self._iddfs_find(
                original_source=source,
                source_is_sequence=is_sequence,
                current=source,
                target=target,
                holds_file=holds_file,
                is_sequence=is_sequence,
                distances=distances,
                path=[],
                visited=visited,
                depth_limit=depth_limit,
                max_paths=max_paths,
                results=results,
            )

            nodes_this_depth = len(visited)
            total_nodes_explored += nodes_this_depth
            paths_this_depth = len(results) - paths_before

            on_event(PathFindingEventDepthComplete(
                depth=depth_limit,
                max_depth=max_depth,
                nodes_explored=nodes_this_depth,
                paths_found=paths_this_depth,
            ))

        results = self._in_route_order(target, is_sequence, results)

        on_event(PathFindingEventComplete(
            total_paths=len(results),
            total_nodes_explored=total_nodes_explored,
        ))

        for p in results:
            on_event(PathFindingEventPathFound(path=p))

        return results

    def _iddfs_find(
        self,
        original_source: MediaUrn,
        source_is_sequence: bool,
        current: MediaUrn,
        target: MediaUrn,
        holds_file: bool,
        is_sequence: bool,
        distances: Dict[Tuple[MediaUrn, bool, bool], int],
        path: List[LiveMachinePlanEdge],
        visited: Set[Tuple[MediaUrn, bool, bool]],
        depth_limit: int,
        max_paths: int,
        results: List[Strand],
    ) -> None:
        """Depth-limited DFS from current toward target.

        ``distances`` is ``_distances_to_exact_target``'s: a step into a state
        the target is not within the steps left of is not taken, since no
        route through it ends at the target within the depth limit; a save that
        answers the target is taken as the last step whatever its result's
        distance.
        """
        if len(results) >= max_paths:
            return

        pending_foreach = bool(
            path and path[-1].edge_type == LiveMachinePlanEdgeType.FOR_EACH
        )

        # A route never steps into a state equivalent to one it has been at, its
        # start included, but for a last step that keeps the type and count in
        # hand (``StepUse.LAST``, below).
        vk = (current, is_sequence, pending_foreach)

        # A route ends where something of it answers the target (``_answer``);
        # not at the starting node (a route takes a step), and not on a ForEach,
        # whose scalar cap must come next. The search goes on past a node that
        # arrives while depth remains: a route may pass through nodes inside the
        # target before its end.
        if (
            depth_limit == 0
            and path
            and not pending_foreach
            and self._answer(current, is_sequence, path[-1].main_cap(), target, holds_file) is not None
        ):
            steps = []
            cap_count = 0
            # A fabricated cap's single input is its MAIN (stdin) input, fed by the
            # previous cap step in the path being built, or by the strand input when
            # this is the first cap. Path finding routes solely on main input→output
            # (one main input, one output); non-main args are never routed by the
            # planner, so a fabricated step has exactly one input by construction.
            prev_cap_token: Optional[str] = None
            for edge in path:
                step = self._edge_to_step(edge, prev_cap_token)
                steps.append(step)
                if step.is_cap():
                    cap_count += 1
                    prev_cap_token = step.token_id

            if cap_count > 0:
                desc = " → ".join(step.title() for step in steps)
                results.append(Strand(
                    steps=steps,
                    source_media_urn=original_source,
                    # What the route gives: inside the target asked for, or the
                    # file a value inside it is saved as.
                    target_media_urn=current,
                    total_steps=len(steps),
                    cap_step_count=cap_count,
                    description=desc,
                ))

        if depth_limit == 0:
            return

        visited.add(vk)
        taken = [step for step in (edge.route_step() for edge in path) if step is not None]

        try:
            for edge, out_seq in self._get_outgoing_edges(current, is_sequence):
                if len(results) >= max_paths:
                    return
                if pending_foreach and not self._can_follow_foreach(edge):
                    continue
                next_state = (
                    edge.to_spec,
                    out_seq,
                    edge.edge_type == LiveMachinePlanEdgeType.FOR_EACH,
                )
                distance = distances.get(next_state)
                leads_there = distance is not None and distance <= depth_limit - 1
                if not leads_there and not (
                    depth_limit == 1
                    and self._answer(edge.to_spec, out_seq, edge.main_cap(), target, holds_file) is not None
                ):
                    continue
                # What the planner makes of the step: none where it would join one
                # value or use a cap again; where it keeps the type and count in
                # hand, the last of the route.
                step = edge.route_step()
                use = StepUse.GOES_ON if step is None else route_step_use(source_is_sequence, taken, current, step)
                if use is StepUse.REFUSED:
                    continue
                if use is StepUse.LAST and depth_limit != 1:
                    continue
                if use is StepUse.GOES_ON and next_state in visited:
                    continue
                path.append(edge)
                self._iddfs_find(
                    original_source=original_source,
                    source_is_sequence=source_is_sequence,
                    current=edge.to_spec,
                    target=target,
                    holds_file=holds_file,
                    is_sequence=out_seq,
                    distances=distances,
                    path=path,
                    visited=visited,
                    depth_limit=depth_limit - 1,
                    max_paths=max_paths,
                    results=results,
                )
                path.pop()
        finally:
            visited.discard(vk)

    @staticmethod
    def _reaches_another(edge: LiveMachinePlanEdge, here: MediaUrn, is_sequence: bool, arrives_seq: bool) -> bool:
        """Whether a step reaches a type other than the one in hand: a join of one
        value is no step, and a step that gives back the type and count in hand
        reaches nothing else."""
        step = edge.route_step()
        return step is None or step_reaches(is_sequence, not is_sequence and not arrives_seq, here, step)

    @staticmethod
    def _arrives_as_sequence_after(edge: LiveMachinePlanEdge, before: bool) -> bool:
        """Whether a route arrives with a sequence after a step, given whether it
        did before. Mirrors Rust ``arrives_as_sequence_after_cap``."""
        if edge.edge_type != LiveMachinePlanEdgeType.CAP:
            return before or edge.edge_type == LiveMachinePlanEdgeType.COLLECT
        return edge.output_is_sequence if not before or edge.input_is_sequence else True

    @staticmethod
    def _can_follow_foreach(edge: LiveMachinePlanEdge) -> bool:
        return (
            edge.edge_type == LiveMachinePlanEdgeType.CAP
            and not edge.input_is_sequence
        )

    def _edge_to_step(
        self,
        edge: LiveMachinePlanEdge,
        prev_cap_token: Optional[str] = None,
    ) -> StrandStep:
        """Convert a LiveMachinePlanEdge to a StrandStep.

        `prev_cap_token` is the `token_id` of the most recently emitted CAP
        step in the path being built (skipping over ForEach/Collect), or
        `None` if this is the first cap. It becomes this step's single main
        input's producer.
        """
        if edge.edge_type == LiveMachinePlanEdgeType.CAP:
            in_spec_urn = MediaUrn.from_string(edge.cap_urn.in_spec())
            source = (
                ArgSourceRef.step(prev_cap_token)
                if prev_cap_token is not None
                else ArgSourceRef.strand_input()
            )
            return StrandStep(
                step_type=StrandStepType.CAP,
                from_spec=edge.from_spec,
                to_spec=edge.to_spec,
                cap_urn=edge.cap_urn,
                step_title=edge.cap_title,
                specificity_val=edge.specificity_val,
                input_is_sequence=edge.input_is_sequence,
                output_is_sequence=edge.output_is_sequence,
                output_urn=edge.output_urn,
                inputs=[CapInput(arg_urn=in_spec_urn, source=source)],
            )
        elif edge.edge_type == LiveMachinePlanEdgeType.FOR_EACH:
            return StrandStep(
                step_type=StrandStepType.FOR_EACH,
                from_spec=edge.from_spec,
                to_spec=edge.to_spec,
                media_def=edge.from_spec,
            )
        elif edge.edge_type == LiveMachinePlanEdgeType.COLLECT:
            return StrandStep(
                step_type=StrandStepType.COLLECT,
                from_spec=edge.from_spec,
                to_spec=edge.to_spec,
                media_def=edge.from_spec,
            )
        raise ValueError(f"Unknown edge type: {edge.edge_type}")
