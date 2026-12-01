"""Orchestrator executor — progress mapping primitives.

Mirrors Rust's orchestrator/executor.rs progress subdivision logic.

A ``CapProgressFn`` is a callable with signature
``(progress: float, cap_urn: str, msg: str) -> None`` where ``progress``
is in [0.0, 1.0].
"""

from __future__ import annotations

import math
from typing import Callable

# Callback for reporting per-cap progress.
# Parameters: (progress 0.0-1.0, cap URN string, human-readable message)
CapProgressFn = Callable[[float, str, str], None]


def _clamp(value: float, low: float, high: float) -> float:
    if value < low:
        return low
    if value > high:
        return high
    return value


def map_progress(child_progress: float, base: float, weight: float) -> float:
    """Map child progress [0.0, 1.0] into parent range [base, base + weight].

    This is the canonical progress mapping formula. Every place in the system
    that subdivides progress must use this function — no ad-hoc derivations.

    All child progress values are clamped to [0.0, 1.0] before mapping.
    The mapped result is ``base + clamp(child_progress, 0.0, 1.0) * weight``.
    """
    return base + _clamp(child_progress, 0.0, 1.0) * weight


class ProgressMapper:
    """Wraps a ``CapProgressFn`` with a progress range subdivision."""

    def __init__(self, parent: CapProgressFn, base: float, weight: float) -> None:
        """Create a mapper that maps child [0.0, 1.0] into parent [base, base + weight]."""
        self.base = base
        self.weight = weight
        self.parent = parent

    def report(self, child_progress: float, cap_urn: str, msg: str) -> None:
        """Report child progress. The value is clamped to [0.0, 1.0] and mapped."""
        overall = map_progress(child_progress, self.base, self.weight)
        self.parent(overall, cap_urn, msg)

    def as_cap_progress_fn(self) -> CapProgressFn:
        """Convert into a ``CapProgressFn`` for passing to APIs that expect one."""

        def _fn(p: float, cap_urn: str, msg: str) -> None:
            self.report(p, cap_urn, msg)

        return _fn

    def sub_mapper(self, sub_base: float, sub_weight: float) -> "ProgressMapper":
        """Create a sub-mapper over a part of this mapper's range: the part
        from ``sub_base`` of it, ``sub_weight`` long, each a fraction of this
        range.

        ``sub_base`` is clamped to [0, 1], and ``sub_weight`` to [0, 1] and
        then to what remains after ``sub_base``, so the part always lies within
        this mapper's range and never reports into a sibling's share. Example:
        of a mapper over [0.2, 0.8] (base=0.2, weight=0.6),
        ``sub_mapper(0.5, 0.5)`` maps to [0.5, 0.8] and ``sub_mapper(0.8, 0.5)``
        to [0.68, 0.8]. A NaN ``sub_base`` or ``sub_weight`` is refused with a
        ``ProgressRangeError`` naming it.
        """
        for argument, value in (("sub_base", sub_base), ("sub_weight", sub_weight)):
            if math.isnan(value):
                raise ProgressRangeError(argument, value)
        sub_base = _clamp(sub_base, 0.0, 1.0)
        sub_weight = min(_clamp(sub_weight, 0.0, 1.0), 1.0 - sub_base)
        return ProgressMapper(
            self.parent,
            map_progress(sub_base, self.base, self.weight),
            sub_weight * self.weight,
        )


class ProgressRangeError(ValueError):
    """A part of a progress range that names no part of it: the argument of
    ``ProgressMapper.sub_mapper`` that is not a number."""

    def __init__(self, argument: str, value: float) -> None:
        self.argument = argument
        self.value = value
        super().__init__(
            f"a progress sub-range's {argument} is NaN, which is not a number"
        )
