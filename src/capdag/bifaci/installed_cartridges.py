"""The cartridges installed under a root, for a host that lives on. Mirrors the
reference's ``installed_cartridges``.

:func:`~capdag.bifaci.cartridge_discovery.discover_cartridges` answers once
every cartridge it starts has greeted it or run out of time, which is right for
a caller that asks once. A host that serves meanwhile asks an
:class:`InstalledCartridges`: it looks at the disk, greets what it has not
greeted yet beside its caller, and says what is known now. A cartridge that
never answers holds a look up for :data:`GREETING_PATIENCE` in its life and no
other cartridge at all.

A cartridge is started for what it can do once, for as long as what is installed
stays the same, however often it is looked for. Which cartridge is greeted, and
when, and what is gone by until it has answered, are the proved model's
(``formal/CapDAG/Bifaci/Greet.lean``, ``Installed``); here the files are read,
the cartridges started and the time kept."""

from __future__ import annotations

import hashlib
import os
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Union

from capdag import _formal
from capdag.bifaci import launch
from capdag.bifaci.cartridge_discovery import (
    GREETED_TOGETHER,
    DiscoveredCartridge,
    DiscoveryIdentity,
    ToGreet,
    greet_cartridge,
    scan_cartridges,
)
from capdag.bifaci.cartridge_repo import CartridgeChannel
from capdag.bifaci.cartridge_start import CARTRIDGE_START_TIMEOUT
from capdag.bifaci.host_check import HOST_PATIENCE

#: How long a look waits for a cartridge it found, in seconds, from when it was
#: first found: what a host's check waits for a silent cartridge. One started
#: that long ago without an answer no longer counts among those greeted together
#: either, so however many are silent, the next is greeted.
GREETING_PATIENCE = HOST_PATIENCE


@dataclass(frozen=True)
class KnownCartridge:
    """Classified: by what is on disk, or by what it said when it was started."""

    known: DiscoveredCartridge


@dataclass(frozen=True)
class GreetingCartridge:
    """Being greeted."""

    version_dir: Path
    id: str
    channel: CartridgeChannel
    registry_url: Optional[str]
    version: str
    #: What was known of the cartridge installed in its place before (an earlier
    #: version, or this one before its files changed or it was to be greeted
    #: anew), which stands until it answers.
    known: Optional[DiscoveredCartridge]


#: An installed cartridge, as far as it is known. ``known`` is what a host goes
#: by now, ``None`` for one that has yet to say anything.
InstalledCartridge = Union[KnownCartridge, GreetingCartridge]


def _files(folder: Path) -> str:
    """The files in ``folder`` as they are, in words that differ when one changes."""
    found = []
    # What cannot be looked at is left out; the next look differs if that changes.
    for parent, _, names in os.walk(folder):
        for name in names:
            path = os.path.join(parent, name)
            try:
                is_ = os.lstat(path)
            except OSError:
                continue
            found.append((path, is_.st_size, is_.st_mtime_ns))
    return hashlib.sha256(repr(sorted(found)).encode("utf-8", "surrogateescape")).hexdigest()


class _Going:
    """A greeting that goes on, and can be stopped."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stopped = False
        self._process: Optional[subprocess.Popen] = None
        self.late: Optional[threading.Timer] = None

    def started(self, process: subprocess.Popen) -> None:
        with self._lock:
            self._process = process
            if self._stopped:
                launch.stop_group(process)

    def stop(self) -> None:
        with self._lock:
            self._stopped = True
            if self._process is not None:
                launch.stop_group(self._process)
        self.done()

    def done(self) -> None:
        if self.late is not None:
            self.late.cancel()


class InstalledCartridges:
    """See the module. Every method may be called from any thread."""

    def __init__(self, limit: float = CARTRIDGE_START_TIMEOUT) -> None:
        """Giving each cartridge it starts ``limit`` seconds to greet."""
        self._limit = limit
        #: Held while anything below is read or changed; notified at each answer.
        self._changed = threading.Condition()
        self._installed = _formal.nothing()
        #: The cartridge in each version directory asked.
        self._cartridges: Dict[str, ToGreet] = {}
        #: When each greeting's cartridge was found.
        self._found: Dict[int, float] = {}
        #: The greetings going on.
        self._going: Dict[int, _Going] = {}
        #: The last answer of each cartridge.
        self._answers: Dict[str, DiscoveredCartridge] = {}

    def look(self, cartridges_root: Path, identity: DiscoveryIdentity) -> List[InstalledCartridge]:
        """What is installed under ``cartridges_root``, classified as
        ``discover_cartridges`` does. Cartridges found for the first time are
        waited for, :data:`GREETING_PATIENCE` at most; one that takes longer is
        a :class:`GreetingCartridge`, and :meth:`wait_for_news` says when a later
        look knows more."""
        return self._look(cartridges_root, identity, False)

    def look_anew(self, cartridges_root: Path, identity: DiscoveryIdentity) -> List[InstalledCartridge]:
        """:meth:`look`, greeting every cartridge anew that has answered, for
        whoever asks to try again."""
        return self._look(cartridges_root, identity, True)

    @property
    def news(self) -> int:
        """How many cartridges answered that a look said were still being
        greeted."""
        with self._changed:
            return self._installed.news

    def wait_for_news(self, seen: int, timeout: Optional[float] = None) -> bool:
        """Wait until there is :attr:`news` beyond ``seen``; false when there is
        none within ``timeout`` seconds."""
        with self._changed:
            return self._changed.wait_for(lambda: self._installed.news != seen, timeout)

    def close(self) -> None:
        """Stop every greeting that goes on."""
        with self._changed:
            self._carry_out(_formal.look(GREETED_TOGETHER, False, [], self._installed))

    def _look(self, root: Path, identity: DiscoveryIdentity, anew: bool) -> List[InstalledCartridge]:
        with self._changed:
            # Scanned and taken up as one, so of two looks the later scan stands.
            places = self._take_up(scan_cartridges(root, identity), anew)
            while True:
                now = time.monotonic()
                left = [
                    self._found[asked.nth] + GREETING_PATIENCE - now
                    for asked in self._installed.asked
                    if not isinstance(asked.stage, _formal.StageAnswered)
                ]
                waits = max(left, default=0.0)
                if waits <= 0:
                    break
                self._changed.wait(waits)
            looked = [self._stands(place) for place in places]
            self._installed = _formal.told(self._installed)
            return [found for found in looked if found is not None]

    def _stands(self, place: Union[DiscoveredCartridge, str]) -> Optional[InstalledCartridge]:
        """How the cartridge at ``place`` stands now; ``None`` when a later look
        found it gone."""
        if not isinstance(place, str):
            return KnownCartridge(place)
        asked = next((asked for asked in self._installed.asked if asked.found.place == place), None)
        if asked is None:
            return None
        goes_by = _formal.goes_by(self._installed, asked)
        if isinstance(goes_by, _formal.GoesByItsAnswer):
            return KnownCartridge(self._answers[asked.found.cartridge])
        greeted = self._cartridges[place]
        return GreetingCartridge(
            version_dir=greeted.version_dir,
            id=greeted.cartridge.name,
            channel=CartridgeChannel(greeted.cartridge.channel),
            registry_url=greeted.cartridge.registry_url,
            version=greeted.cartridge.version,
            known=(
                self._answers[asked.found.cartridge]
                if isinstance(goes_by, _formal.GoesByTheLastAnswer)
                else None
            ),
        )

    def _take_up(
        self, scanned: List[Union[DiscoveredCartridge, ToGreet]], anew: bool
    ) -> List[Union[DiscoveredCartridge, str]]:
        """Take up what a scan found: each as classified, or by its version
        directory."""
        self._cartridges = {str(found.version_dir): found for found in scanned if isinstance(found, ToGreet)}
        found = [
            _formal.Found(place=place, cartridge=str(greeted.version_dir.parent), files=_files(greeted.version_dir))
            for place, greeted in self._cartridges.items()
        ]
        self._carry_out(_formal.look(GREETED_TOGETHER, anew, found, self._installed))
        return [str(found.version_dir) if isinstance(found, ToGreet) else found for found in scanned]

    def _carry_out(self, installed: _formal.Installed) -> None:
        """The model stands at ``installed`` now: stop the greetings that are not
        to go on, and start those that are to and do not."""
        now = time.monotonic()
        self._found = {asked.nth: self._found.get(asked.nth, now) for asked in installed.asked}
        self._answers = {name: answer for name, answer in self._answers.items() if name in installed.answers}
        running = {asked.nth: asked for asked in _formal.running(installed)}
        for nth in [nth for nth in self._going if nth not in running]:
            self._going.pop(nth).stop()
        for nth, asked in running.items():
            if nth not in self._going:
                self._start(nth, self._cartridges[asked.found.place])
        self._installed = installed

    def _start(self, nth: int, greeted: ToGreet) -> None:
        going = self._going[nth] = _Going()
        going.late = threading.Timer(GREETING_PATIENCE, self._late, (nth,))
        going.late.daemon = True
        going.late.start()
        threading.Thread(target=self._greet, args=(nth, greeted, going), daemon=True).start()

    def _late(self, nth: int) -> None:
        with self._changed:
            self._carry_out(_formal.installed_late(GREETED_TOGETHER, nth, self._installed))

    def _greet(self, nth: int, greeted: ToGreet, going: _Going) -> None:
        """The ``nth`` greeting."""
        answer = greet_cartridge(greeted, self._limit, going.started)
        with self._changed:
            asked = _formal.awaited(nth, self._installed)
            if asked is None:
                # Of a cartridge that is gone or changed.
                return
            self._answers[asked.found.cartridge] = answer
            self._carry_out(_formal.answered(GREETED_TOGETHER, nth, self._installed))
            self._changed.notify_all()
