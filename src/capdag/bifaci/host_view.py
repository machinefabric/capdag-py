"""What a switch makes of what a host announces (14.2 §Joining).

The host that holds a cartridge decides whether it may be used, and announces
all it holds, whole: its last announcement is what is so. The switch decides one
thing, whether the host answers, and writes down nothing about a cartridge. It
asks by calling the identity capability of a cartridge the host attaches, over
the relay's own routing, as any other request. Which one it asks, when it asks
the next as well, what counts as an answer and where calls go is the proved
model's (``formal/CapDAG/Bifaci/Announce.lean``). This module holds what the
switch keeps of a host; :class:`~capdag.bifaci.relay_switch.RelaySwitch` sends
the questions and asks the model."""

import threading
from dataclasses import dataclass, field
from typing import Dict, Optional

from capdag import _formal as model
from capdag.bifaci.cartridge_address import CartridgeAddress
from capdag.bifaci.cartridge_start import IDENTITY_PROBE_TIMEOUT
from capdag.bifaci.io import IdentityEcho

#: How long a host is given to answer before the next of its attached cartridges
#: is asked as well, and, once all were asked and none answered, before the
#: questions begin again, in seconds.
HOST_ASK_INTERVAL = 10.0


@dataclass(frozen=True)
class HostClock:
    """The times a switch asks its hosts by, in seconds."""

    #: :data:`HOST_ASK_INTERVAL`.
    ask_next: float = HOST_ASK_INTERVAL
    #: How long one question waits for its answer.
    silence: float = IDENTITY_PROBE_TIMEOUT


@dataclass(eq=False)
class HostQuestion:
    """A question put to a host: its identity request in the switch's request
    table, and what has come of the echo."""

    master_idx: int
    cartridge: CartridgeAddress
    #: ``(xid, rid)``, the request's key.
    key: tuple
    echo: IdentityEcho = field(default_factory=IdentityEcho)
    #: Ends the question when nothing has answered it in time.
    silence: Optional[threading.Timer] = None


@dataclass
class HostState:
    """What the switch holds of a host on its present connection."""

    view: model.HostView = field(default_factory=model.host_opened)
    #: The open questions, by the cartridge asked.
    questions: Dict[str, HostQuestion] = field(default_factory=dict)
    #: The cartridges asked that gave no answer, with why, in the order they
    #: were asked; empty once the host has answered.
    no_answers: Dict[str, str] = field(default_factory=dict)
    #: Why the last announcement could not be read.
    malformed: str = ""
    #: When the host is next asked though an answer may still come.
    tick: Optional[threading.Timer] = None


def timer(seconds: float, then) -> threading.Timer:
    """A started timer that keeps no process alive."""
    started = threading.Timer(seconds, then)
    started.daemon = True
    started.start()
    return started
