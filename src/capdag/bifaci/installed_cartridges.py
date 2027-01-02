"""What is installed in a folder, kept decided for the host that holds it."""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any, Callable, List, Optional, Set

from capdag import _formal as model
from capdag.bifaci.cartridge_address import CartridgeAddress
from capdag.bifaci.cartridge_discovery import (
    DiscoveredCartridge,
    DiscoveryIdentity,
    DiscoveryPolicy,
    Greeter,
    GreetingEnd,
    Look,
    awaits_greeting,
    look,
)
from capdag.bifaci.cartridge_greetings import Greetings
from capdag.bifaci.cartridge_start import CARTRIDGE_START_TIMEOUT
from capdag.bifaci.host_runtime import CartridgeProcessHandle, Roster
from capdag.bifaci.relay_switch import CartridgeAttachmentErrorKind

logger = logging.getLogger(__name__)


class InstalledCartridges:
    """Looks at the folder ``root`` when it is told to, greets beside the looks the
    cartridges that have not greeted, and hands ``host`` the whole picture, each
    cartridge with where it stands, whenever one is decided anew. It hands over
    nothing before the first :meth:`look`.

    A cartridge that has not greeted yet holds back itself alone. Nothing waits for
    it: a look starts no cartridge, and every other one is used meanwhile. What the
    host attached of the same cartridge before, an earlier version or other bytes,
    goes on standing in its place until it is decided
    (``CapDAG.Registry.Standing.formerStays``), as long as it can still be called:
    its process runs, or its own files are still there.

    ``policy`` is asked whenever a cartridge is decided, also as a greeting ends
    beside everything else: it must bear that while its owner changes what it says.
    ``limit`` is the seconds each cartridge has to greet. One that did not greet when
    the host last ran is tried again."""

    def __init__(
        self,
        root: Path,
        identity: DiscoveryIdentity,
        policy: DiscoveryPolicy,
        greetings: Greetings,
        host: CartridgeProcessHandle,
        limit: float = CARTRIDGE_START_TIMEOUT,
    ) -> None:
        self._root = Path(root)
        self._identity = identity
        self._policy = policy
        self._greetings = greetings
        self._greeter = Greeter(greetings, limit)
        self._host = host
        # Held by the look under way: another waits its turn.
        self._looking = threading.Lock()
        self._lock = threading.Lock()
        self._look: Optional[Look] = None
        self._picture: List[DiscoveredCartridge] = []
        # The greetings that have ended since the last look began: what it read of
        # their folders may be older.
        self._ended_meanwhile: List[GreetingEnd] = []
        self._closed = False
        greetings.forget_failures()

    def look(self) -> None:
        """Look at the folder and hand over what was found. It starts no cartridge
        and waits for none. ``RuntimeError`` when a folder that is there cannot be
        read: the picture stands as it was."""
        with self._looking:
            with self._lock:
                if self._closed:
                    return
                self._ended_meanwhile = []
            found = look(self._root, self._identity)
            found.read_others(self._greetings)
            with self._lock:
                for end in self._ended_meanwhile:
                    found.greeted(end)
                found.carry_over(self._picture, self._greetings)
                self._look = found
                found.retain_greetings(self._picture, self._greetings)
                self._settle_locked()

    def refresh(self) -> None:
        """A person asks anew: a cartridge that did not greet, or that could not be
        started for a call, is tried again, and stays refused meanwhile."""
        self._greetings.forget_failures()
        self.look()
        with self._lock:
            if not self._closed:
                self._host.try_again()

    def policy_changed(self) -> None:
        """Decide every cartridge anew by what the policy says now, without a look
        at the folder. One that did not greet, or that could not be started for a
        call, and is enabled again is tried again."""
        with self._lock:
            if self._look is not None:
                self._settle_locked()

    def close(self) -> None:
        """End the handing over. A greeting that goes on ends by itself, and none is
        begun."""
        with self._lock:
            self._closed = True

    def _settle_locked(self) -> None:
        """Decide every cartridge by what is known now, hand the picture over, and
        have those greeted that wait for it. Caller holds ``self._lock``."""
        if self._closed:
            return
        disabled = _disabled_in(self._picture)
        now = self._look.stands(self._policy, self._greetings)
        if self._forget_failures_of(disabled, now):
            now = self._look.stands(self._policy, self._greetings)
        self._picture = beside_former(self._picture, now, self._still_callable)
        self._host.sync_roster(Roster.of(self._picture))
        for cartridge in disabled - _disabled_in(self._picture):
            self._host.try_again(cartridge)
        self._greet_locked(self._look.await_greeting(self._policy, self._greetings))

    def _greet_locked(self, awaiting: List[Any]) -> None:
        self._greeter.greet(awaiting, self._awaited, self._greeted)

    def _awaited(self, scanned: Any) -> bool:
        """Whether a cartridge waits for its greeting still, now that there is a place
        for it: it may be disabled, refused or gone since. One that does not is let go
        in the same step, so that whoever has it wait again later has it greeted, and so
        that another folder with the same bytes, which waited for this one, has its
        turn."""
        with self._lock:
            awaiting = [] if self._closed else self._look.await_greeting(self._policy, self._greetings)
            for each in awaiting:
                if each.found.version_dir == scanned.found.version_dir and (
                    each.installation.is_still(scanned.installation) or each.greets_as() == scanned.greets_as()
                ):
                    return True
            self._greeter.release(scanned.installation)
            self._greet_locked(awaiting)
            return False

    def _greeted(self, end: GreetingEnd) -> None:
        """The greeting of a cartridge has ended: it is decided. Where another
        installation has landed in its folder meanwhile, the host looks again."""
        with self._lock:
            self._greeter.release(end.installation)
            if not end.replaced:
                self._look.greeted(end)
                self._ended_meanwhile.append(end)
                self._settle_locked()
        if end.replaced:
            try:
                self.look()
            except RuntimeError as e:
                logger.error(
                    "the installed cartridges cannot be looked at again after one was replaced while it was being "
                    "started: %s", e,
                )

    def _still_callable(self, former: DiscoveredCartridge) -> bool:
        """Whether a cartridge that stood before can still be called; it is made to
        say what it can no longer do: one whose folder holds other files by now is
        served by the process it has, and is not started again."""
        former.files_gone = not self._look.holds(former)
        return not former.files_gone or self._host.runs(former.address())

    def _forget_failures_of(self, disabled: Set[CartridgeAddress], now: List[DiscoveredCartridge]) -> bool:
        """Forget why a cartridge did not greet when it was among the disabled and is
        enabled now; whether there was one."""
        again = [
            scanned for scanned, stands in zip(self._look.scanned, now)
            if stands.address() in disabled and _failed_to_greet(stands.standing)
        ]
        for scanned in again:
            self._greetings.forget(scanned.greets_as())
        return bool(again)


def _disabled_in(picture: List[DiscoveredCartridge]) -> Set[CartridgeAddress]:
    """Each cartridge a picture has disabled."""
    return {
        each.address() for each in picture
        if getattr(each, "error", None) is not None and each.error.kind is CartridgeAttachmentErrorKind.DISABLED
    }


def _failed_to_greet(standing: Any) -> bool:
    return isinstance(standing, model.StandingRefused) and isinstance(standing.why, model.RefusedForNoGreeting)


def beside_former(
    before: List[DiscoveredCartridge], now: List[DiscoveredCartridge], callable_still: Callable[[DiscoveredCartridge], bool]
) -> List[DiscoveredCartridge]:
    """The picture now, in which what stood of a cartridge in the picture before goes
    on standing in place of one that has not greeted yet, where the model says so
    (``CapDAG.Registry.Standing.formerStays``). ``callable_still`` says whether one
    can still be called."""

    def stands(each: DiscoveredCartridge) -> DiscoveredCartridge:
        if not awaits_greeting(each.standing):
            return each
        for former in before:
            if (former.registry_url, former.channel, former.id) != (each.registry_url, each.channel, each.id):
                continue
            same = former.address() == each.address()
            if model.former_stays(former.standing, same, callable_still(former), each.standing):
                return former
        return each

    return [stands(each) for each in now]
