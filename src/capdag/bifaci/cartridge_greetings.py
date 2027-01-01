"""What the cartridges a host started for it said they can do, or why one said
nothing, kept so that what is known of a cartridge is not asked of it again."""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

from capdag.bifaci.cartridge_standing import cap_urns_of
from capdag.bifaci.relay_switch import CartridgeAttachmentError, CartridgeAttachmentErrorKind

logger = logging.getLogger(__name__)

#: The name of the file greetings are kept in, in the folder a host gives. Its form
#: is the same in every language: hosts of two may share it.
GREETINGS_FILE = "cartridge-greetings.json"

#: The form of that file.
_FORMAT = 1


@dataclass(frozen=True)
class GreetingKey:
    """What a greeting is kept under: the SHA-256 of the cartridge's folder, and its
    entry and interpreter as its ``cartridge.json`` has them, which that hash leaves
    out."""

    sha256: str
    entry: str
    interpreter: Optional[str]


@dataclass(frozen=True)
class KeptGreeting:
    """What came of starting a cartridge once: what it can do, or why it did not
    greet."""

    cap_groups: Optional[List[Any]] = None
    failed: Optional[CartridgeAttachmentError] = None


class Greetings:
    """The greetings of a host's cartridges, each kept for the bytes of its folder
    and how it is started: in the file :data:`GREETINGS_FILE` of ``folder``, a folder
    of the host's own data, so that over a restart a known cartridge is attached
    without being started; or, with none, in memory alone. A file that cannot be read
    is said in the log and begun anew: it holds nothing that a greeting does not give
    again."""

    def __init__(self, folder: Optional[Path] = None) -> None:
        self._lock = threading.Lock()
        self._file = None if folder is None else Path(folder) / GREETINGS_FILE
        self._kept: Dict[GreetingKey, KeptGreeting] = {}
        # The file could not be written: what is held has more than it.
        self._unwritten = False
        if self._file is not None:
            self._kept = self._read() or {}

    def of(self, key: GreetingKey) -> Optional[KeptGreeting]:
        """What came of a cartridge's greeting; ``None`` when it has not been
        started."""
        with self._lock:
            return self._kept.get(key)

    def declared(self, sha256: str) -> List[str]:
        """The caps the cartridge of these bytes declared when it greeted, however
        it was started."""
        with self._lock:
            for key, said in self._kept.items():
                if key.sha256 == sha256 and said.failed is None:
                    return cap_urns_of(said.cap_groups)
        return []

    def keep(self, key: GreetingKey, said: KeptGreeting) -> None:
        self._change(lambda kept: kept.update({key: said}))

    def forget(self, key: GreetingKey) -> None:
        """Have a cartridge greeted again."""
        self._change(lambda kept: kept.pop(key, None))

    def forget_failures(self) -> None:
        """Have every cartridge that did not greet tried again."""
        self._drop(lambda key, said: said.failed is not None)

    def within(self, installed: Set[str]) -> bool:
        """Whether every greeting is of these bytes."""
        with self._lock:
            return all(key.sha256 in installed for key in self._kept)

    def retain(self, installed: Set[str]) -> None:
        """Drop the greetings of bytes that are not among these, the SHA-256 of the
        folders installed."""
        self._drop(lambda key, said: key.sha256 not in installed)

    def _drop(self, drops: Callable[[GreetingKey, KeptGreeting], bool]) -> None:
        def change(kept: Dict[GreetingKey, KeptGreeting]) -> None:
            for key in [key for key, said in kept.items() if drops(key, said)]:
                del kept[key]

        self._change(change)

    def _change(self, change: Callable[[Dict[GreetingKey, KeptGreeting]], Any]) -> None:
        """Make a change, and lay it over what the file holds by now: another
        process may keep greetings in it too. Two that write in the same moment can
        lose one, which the next start gives again. While the file cannot be written,
        a change is laid over what is held."""
        with self._lock:
            if self._file is None:
                change(self._kept)
                return
            kept = None if self._unwritten else self._read()
            if kept is not None:
                self._kept = kept
            change(self._kept)
            try:
                self._write()
                self._unwritten = False
            except OSError as e:
                self._unwritten = True
                logger.error(
                    "the greetings of the installed cartridges cannot be kept in %s: after a restart they are "
                    "greeted again: %s", self._file, e,
                )

    def _read(self) -> Optional[Dict[GreetingKey, KeptGreeting]]:
        """What the file holds; ``None`` when there is none that can be read."""
        try:
            return _from_disk(json.loads(self._file.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as e:
            logger.error(
                "the kept greetings of the installed cartridges, %s, cannot be read, and are begun anew: %s", self._file, e
            )
            return None

    def _write(self) -> None:
        """Replace the file, whole."""
        greetings = []
        for key, said in sorted(self._kept.items(), key=lambda each: (each[0].sha256, each[0].entry, each[0].interpreter or "")):
            greeting: Dict[str, Any] = {"sha256": key.sha256, "entry": key.entry, "interpreter": key.interpreter}
            if said.failed is not None:
                greeting["failed"] = {
                    "message": said.failed.message, "at_unix_seconds": said.failed.detected_at_unix_seconds,
                }
            else:
                greeting["greeted"] = {"cap_groups": said.cap_groups}
            greetings.append(greeting)
        self._file.parent.mkdir(parents=True, exist_ok=True)
        beside = tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=self._file.parent, prefix=GREETINGS_FILE + ".", delete=False
        )
        try:
            with beside:
                json.dump({"format": _FORMAT, "greetings": greetings}, beside)
            os.replace(beside.name, self._file)
        except BaseException:
            os.unlink(beside.name)
            raise


def _from_disk(said: Any) -> Dict[GreetingKey, KeptGreeting]:
    """The greetings the file's content states. ``ValueError`` says why it states
    none."""
    if not isinstance(said, dict) or not isinstance(said.get("greetings"), list):
        raise ValueError("it is no file of greetings")
    if said.get("format") != _FORMAT:
        raise ValueError(f"its format is {said.get('format')}, and this is format {_FORMAT}")
    kept = {}
    for at, each in enumerate(said["greetings"]):
        try:
            key = GreetingKey(_text(each["sha256"]), _text(each["entry"]), each["interpreter"] and _text(each["interpreter"]))
            if ("greeted" in each) == ("failed" in each):
                raise ValueError("it is not one of greeted and failed")
            if "failed" in each:
                failed = each["failed"]
                kept[key] = KeptGreeting(failed=CartridgeAttachmentError(
                    CartridgeAttachmentErrorKind.HANDSHAKE_FAILED, _text(failed["message"]), int(failed["at_unix_seconds"])
                ))
            else:
                groups = each["greeted"]["cap_groups"]
                cap_urns_of(groups)
                kept[key] = KeptGreeting(cap_groups=groups)
        except (KeyError, TypeError, AttributeError, ValueError) as e:
            raise ValueError(f"greeting {at} cannot be read: {e!r}") from e
    return kept


def _text(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{value!r} is no text")
    return value
