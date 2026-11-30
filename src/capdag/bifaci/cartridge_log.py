"""A cartridge's own log: what its code, and the libraries it uses, log with
:mod:`logging` while it handles a request, carried to the host as that
request's LOG frames.

Mirrors ``capdag::bifaci::cartridge_log``. A cartridge writes nothing on
stderr: what anyone sees of a cartridge is the frames it sends. The runtime
handles each request with the request's emitter in :data:`REQUEST` (a
context variable, so the asyncio tasks a handler starts carry it, and a
thread it starts carries it when started under ``contextvars.copy_context``),
and the handler the runtime puts on the root logger turns every record logged
under it into a LOG frame on that request: the record's level as the frame's
level, its message as the frame's message, and ``internal`` as its
attribution class, since a record is the cartridge reporting on its own
working. A handler that means another class, or one argument, says so through
its emitter's ``emit_log``, which takes the class typed. A record logged
under no request goes nowhere. Python's ``warnings`` are logged through it
too.

The host passes the level it listens at in :data:`LOG_LEVEL_ENV` when it
starts the cartridge (``off``, ``error``, ``warn``, ``info``, ``debug`` or
``trace``); records at that level and above are sent, and without the
variable, those at ``warn`` and above. A value that names no level stops the
cartridge before its handshake.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import os
from typing import Any, Iterator, Optional

from capdag.bifaci.frame import AttributionClass

LOG_LEVEL_ENV = "CAPDAG_CARTRIDGE_LOG"

# Python's logging has no trace level; this is the one these logs use.
TRACE = 5
logging.addLevelName(TRACE, "TRACE")

# The levels of LOG_LEVEL_ENV, in order.
LEVELS = ("off", "error", "warn", "info", "debug", "trace")
DEFAULT_LEVEL = "warn"

# A level word → the logging level it is.
_LOGGING_LEVEL = {
    "error": logging.ERROR,
    "warn": logging.WARNING,
    "info": logging.INFO,
    "debug": logging.DEBUG,
    "trace": TRACE,
}

# The logger a host logs what its cartridges wrote on stderr on, and whose
# level it starts them at.
HOST_LOGGER = "capdag.cartridge"

#: The emitter of the request being handled, which sends its LOG frames.
REQUEST: contextvars.ContextVar[Optional[Any]] = contextvars.ContextVar("capdag_request", default=None)


def level_of_logging(level: int) -> str:
    """The level word a logging level is: ``trace`` below DEBUG."""
    if level >= logging.ERROR:
        return "error"
    if level >= logging.WARNING:
        return "warn"
    if level >= logging.INFO:
        return "info"
    if level >= logging.DEBUG:
        return "debug"
    return "trace"


def logging_level(level: str) -> int:
    """The logging level a level of :data:`LOG_LEVEL_ENV` is; ``off`` is
    above every level."""
    if level == "off":
        return logging.CRITICAL + 10
    return _LOGGING_LEVEL[level]


def level_from_env() -> str:
    """The level named in :data:`LOG_LEVEL_ENV`, or ``warn`` when it is not set.

    :raises ValueError: naming the variable, when it names no level.
    """
    value = os.environ.get(LOG_LEVEL_ENV)
    if value is None:
        return DEFAULT_LEVEL
    if value not in LEVELS:
        raise ValueError(
            f"{LOG_LEVEL_ENV}={value!r} names no level; it takes off, error, warn, info, debug or trace"
        )
    return value


def host_level(logger: Optional[logging.Logger] = None) -> str:
    """The level a host listens at: what it starts each cartridge with, so a
    cartridge sends what the host would log and no more. Always one of the
    variable's words."""
    logger = logger or logging.getLogger(HOST_LOGGER)
    if logger.disabled or not logger.isEnabledFor(logging.CRITICAL):
        return "off"
    for level in ("trace", "debug", "info", "warn", "error"):
        if logger.isEnabledFor(_LOGGING_LEVEL[level]):
            return level
    return "off"


def child_env() -> dict:
    """The environment a cartridge is started with: this process's, and the
    level this host listens at in :data:`LOG_LEVEL_ENV`."""
    return {**os.environ, LOG_LEVEL_ENV: host_level()}


@contextlib.contextmanager
def in_request(emitter: Any) -> Iterator[None]:
    """Handle a request whose LOG frames ``emitter`` sends: every record
    logged in this context becomes one of them."""
    token = REQUEST.set(emitter)
    try:
        yield
    finally:
        REQUEST.reset(token)


class LogFrameHandler(logging.Handler):
    """The handler that sends each record logged under a request as its LOG
    frame, and drops a record logged under none."""

    _exceptions = logging.Formatter()

    def emit(self, record: logging.LogRecord) -> None:
        emitter = REQUEST.get()
        if emitter is None:
            return
        try:
            message = record.getMessage()
            if record.exc_info:
                message = f"{message}\n{self._exceptions.formatException(record.exc_info)}"
            if not message.strip():
                return  # A LOG frame says something.
            emitter.emit_log(level_of_logging(record.levelno), AttributionClass.INTERNAL, message)
        except Exception:
            self.handleError(record)

    def handleError(self, record: logging.LogRecord) -> None:
        """A record whose LOG frame cannot be sent (its request's output has
        closed) goes nowhere: a cartridge writes nothing on stderr, and a
        failure to send a frame never makes another."""


def install_cartridge_logging(level: str) -> None:
    """Put the handler that sends this cartridge's records, at ``level`` and
    above, as the LOG frames of the requests they are logged under on the
    root logger. A root logger that already has a handler (one the cartridge
    put there itself) is refused, since what it logs would reach no one.

    :raises RuntimeError: when the root logger already has a handler.
    """
    root = logging.getLogger()
    if root.handlers:
        raise RuntimeError(
            "the cartridge's log could not be installed: the root logger already has a handler. "
            "The cartridge runtime installs the process's log handler itself; a cartridge does not install its own"
        )
    handler = LogFrameHandler(level=logging_level(level))
    root.addHandler(handler)
    root.setLevel(logging_level(level))
    logging.captureWarnings(True)
