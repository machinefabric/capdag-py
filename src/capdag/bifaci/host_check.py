"""The check a relay switch makes of a cartridge host before it routes to it.

The switch calls the identity cap of the host's cartridges and compares the
echoes. Which cartridge is checked next, and when the host is ready, is the
proved model's (``formal/CapDAG/Bifaci/Ready.lean``); :class:`HostCheck` keeps
what that is decided from: the checks made, what each came to, and the time. It
sends and reads nothing: a host being joined is checked on its connection, one
already joined through the switch's routing, and both say here which probe was
sent and which frame came. Mirrors the reference ``host_check.rs``."""

import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, List, Optional, Tuple, Union

from capdag import _formal
from capdag.bifaci.cartridge_address import CartridgeAddress
from capdag.bifaci.cartridge_start import IDENTITY_PROBE_TIMEOUT
from capdag.bifaci.frame import Frame, Limits, MessageId
from capdag.bifaci.io import FrameReader, HandshakeError, IdentityEcho

#: How long a host is asked one cartridge at a time, in seconds, from its first
#: check. Past it every attached cartridge not yet asked is asked at once, so
#: cartridges that say nothing cost their host this long and no longer, however
#: many there are. A cartridge that works is started and answers in far less,
#: so a host whose first one works starts no other for its check.
HOST_PATIENCE = 2.0


@dataclass(frozen=True)
class CheckCartridges:
    """Check these cartridges, side by side."""

    targets: List[CartridgeAddress]


@dataclass(frozen=True)
class WaitUntil:
    """Wait for a frame, at most until then (``time.monotonic``)."""

    until: float


@dataclass(frozen=True)
class HostReady:
    """The host is ready."""


@dataclass(frozen=True)
class HostUnanswered:
    """The host answered no check at all, with why for each."""

    why: str


HostNext = Union[CheckCartridges, WaitUntil, HostReady, HostUnanswered]


@dataclass(frozen=True)
class CheckFailure:
    """A cartridge that did not pass its check, and why."""

    cartridge: CartridgeAddress
    why: str


#: A request, by its XID and RID.
RequestKey = Tuple[MessageId, MessageId]


@dataclass
class _Check:
    cartridge: CartridgeAddress
    key: RequestKey
    asked: float
    standing: "_formal.Standing"
    echo: IdentityEcho = field(default_factory=IdentityEcho)


class HostCheck:
    """The checks made of one host."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._checks: List[_Check] = []
        self._reasons: List[str] = []

    def next(self, cartridges: List[Any]) -> HostNext:
        """What to do next, of a host that holds ``cartridges`` now."""
        now = self._clock()
        patience_ends = self._checks[0].asked + HOST_PATIENCE if self._checks else None
        spent = patience_ends is not None and patience_ends <= now
        # Each cartridge the host lists, and then each checked that it no
        # longer lists: its check still ends, and still says of the host
        # whether it answers.
        addresses = [CartridgeAddress.of(record) for record in cartridges]
        standings: List[_formal.Standing] = []
        for address, record in zip(addresses, cartridges):
            check = next((check for check in self._checks if check.cartridge == address), None)
            if check is not None:
                standings.append(check.standing)
            elif record.attachment_error is None:
                standings.append(_formal.StandingUnasked())
            else:
                standings.append(_formal.StandingRefused())
        standings.extend(check.standing for check in self._checks if check.cartridge not in addresses)
        step = _formal.ready_next(spent, standings)
        if isinstance(step, _formal.NextReady):
            return HostReady()
        if isinstance(step, _formal.NextUnanswered):
            return HostUnanswered("; ".join(self._reasons))
        if isinstance(step, _formal.NextCheck):
            return CheckCartridges([addresses[place] for place in step.places])
        limits = [check.asked + IDENTITY_PROBE_TIMEOUT for check in self._open()]
        if patience_ends is not None and not spent:
            limits.append(patience_ends)
        return WaitUntil(min(limits))

    def asked(self, cartridge: CartridgeAddress, key: RequestKey) -> None:
        """``cartridge`` is asked, by the request ``key``."""
        self._checks.append(_Check(cartridge, key, self._clock(), _formal.StandingAsked()))

    def answered(self, frame: Frame) -> List[CheckFailure]:
        """A frame came: the failure it says of the check it answers, if any.
        One that answers none under way says nothing."""
        check = next((check for check in self._open() if check.key[1] == frame.id), None)
        if check is None:
            return []
        try:
            if check.echo.accept(frame):
                check.standing = _formal.StandingPassed()
            return []
        except HandshakeError as e:
            check.standing = _formal.StandingFailed()
            return [self._failed(check, f"identity verification failed: {e}")]

    def overdue(self) -> List[CheckFailure]:
        """End the checks nothing has answered in time."""
        now = self._clock()
        failures = []
        for check in self._open():
            if check.asked + IDENTITY_PROBE_TIMEOUT <= now:
                check.standing = _formal.StandingSilent()
                failures.append(
                    self._failed(check, f"identity verification timed out after {IDENTITY_PROBE_TIMEOUT:g} s")
                )
        return failures

    def unanswered(self) -> List[Tuple[CartridgeAddress, RequestKey]]:
        """The checks nothing has answered yet: the cartridge and the request."""
        return [(check.cartridge, check.key) for check in self._open()]

    def _open(self) -> List[_Check]:
        return [check for check in self._checks if isinstance(check.standing, _formal.StandingAsked)]

    def _failed(self, check: _Check, why: str) -> CheckFailure:
        self._reasons.append(why)
        return CheckFailure(check.cartridge, why)


class ReadAhead:
    """A connection's reader on a thread of its own, so a frame can be waited
    for up to a time: a read of the stream itself cannot be given up without
    losing part of a frame. It reads on after the wait, and hands every frame,
    and the stream's end, over in order."""

    def __init__(self, reader: FrameReader) -> None:
        self._reader = reader
        self._read: "queue.Queue[Tuple[Optional[Frame], Optional[Exception]]]" = queue.Queue()
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self) -> None:
        while True:
            try:
                frame = self._reader.read()
            except Exception as e:  # handed to whoever reads
                self._read.put((None, e))
                return
            self._read.put((frame, None))
            if frame is None:
                return

    def set_limits(self, limits: Limits) -> None:
        self._reader.set_limits(limits)

    def read(self) -> Optional[Frame]:
        """The next frame, or ``None`` at the end of the stream."""
        return self._take(None)

    def read_until(self, until: float) -> Optional[Frame]:
        """The next frame, or ``None`` at the end of the stream. Raises
        ``queue.Empty`` when none has come by ``until`` (``time.monotonic``)."""
        return self._take(max(0.0, until - time.monotonic()))

    def _take(self, timeout: Optional[float]) -> Optional[Frame]:
        frame, error = self._read.get(timeout=timeout)
        if error is not None:
            raise error
        return frame
