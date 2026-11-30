"""A cartridge's own log: what its code and the runtime under it log, carried
to the host on the cartridge's stderr.

Mirrors ``capdag::bifaci::cartridge_log``. LOG frames belong to a request;
what a cartridge logs outside one goes to its stderr, which every host drains
for the process's whole life. On that stream a line is either a **log
record** — one JSON object on one line whose ``capdag_log`` key holds its
level (``error``, ``warn``, ``info``, ``debug`` or ``trace``), with ``target``
and ``message`` text — or a **raw line**, anything else.

The host starts a cartridge with the level it listens at in
:data:`LOG_LEVEL_ENV` (``off``, ``error``, ``warn``, ``info``, ``debug`` or
``trace``); the cartridge writes records at that level and above, ``warn``
when it is not set. The host logs each record at its level as the
cartridge's, each raw line at debug, and a line that names ``capdag_log`` but
is no well-formed record at warning, quoting it.

In Python the record writer is a :mod:`logging` handler on the root logger,
which :func:`install_cartridge_logging` installs when the cartridge starts;
Python's ``warnings`` and an uncaught exception, in any thread, are logged
through it too.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
from dataclasses import dataclass
from typing import Optional, TextIO, Union

LOG_LEVEL_ENV = "CAPDAG_CARTRIDGE_LOG"
RECORD_KEY = "capdag_log"

# Python's logging has no trace level; this is the one these records use.
TRACE = 5
logging.addLevelName(TRACE, "TRACE")

# The levels, in the order Rust's are: each a record level but "off".
LEVELS = ("off", "error", "warn", "info", "debug", "trace")
DEFAULT_LEVEL = "warn"

# A record level → the logging level it is logged at.
_LOGGING_LEVEL = {
    "error": logging.ERROR,
    "warn": logging.WARNING,
    "info": logging.INFO,
    "debug": logging.DEBUG,
    "trace": TRACE,
}

# The logger a host logs what its cartridges wrote on.
HOST_LOGGER = "capdag.cartridge"


def level_of_logging(level: int) -> str:
    """The record level a logging level is: ``trace`` below DEBUG."""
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
    """The level a host listens at for its cartridges' records: what it
    starts each with, so a cartridge writes what the host would log and no
    more."""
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


def quoted(text: str) -> str:
    """What a cartridge wrote on stderr, as a failure quotes it: each log
    record as ``<level> <target>: <message>``, each other line as it is."""
    lines = []
    for line in text.rstrip().splitlines():
        read = read_line(line)
        if isinstance(read, LogRecord):
            lines.append(read.quoted())
        else:
            lines.append(line)
    return "\n".join(lines)


@dataclass(frozen=True)
class LogRecord:
    """One log record of a cartridge. ``level`` is never ``off``."""

    level: str
    target: str
    message: str

    def to_line(self) -> str:
        """The record as its one line, without the line's end."""
        if self.level not in _LOGGING_LEVEL:
            raise ValueError(f"a log record has a level, not {self.level!r}")
        return json.dumps(
            {RECORD_KEY: self.level, "target": self.target, "message": self.message},
            ensure_ascii=False,
            separators=(",", ":"),
        )

    def quoted(self) -> str:
        """The record as a failure that quotes a cartridge's stderr shows
        it: ``<level> <target>: <message>``."""
        return f"{self.level} {self.target}: {self.message}"


@dataclass(frozen=True)
class Malformed:
    """A line that names ``capdag_log`` but is no record: what is wrong."""

    what: str


class Raw:
    """Anything else."""


RAW = Raw()


def read_line(line: str) -> Union[LogRecord, Malformed, Raw]:
    """Read one line of a cartridge's stderr (without its end)."""
    try:
        value = json.loads(line)
    except ValueError:
        return RAW
    if not isinstance(value, dict) or RECORD_KEY not in value:
        return RAW
    level = value[RECORD_KEY]
    if not isinstance(level, str) or level not in _LOGGING_LEVEL:
        return Malformed(
            f"its {RECORD_KEY} is {json.dumps(level)}, not one of error, warn, info, debug, trace"
        )
    for key in ("target", "message"):
        if key not in value:
            return Malformed(f"it has no {key}")
        if not isinstance(value[key], str):
            return Malformed(f"its {key} is {json.dumps(value[key])}, not text")
    for key in value:
        if key not in (RECORD_KEY, "target", "message"):
            return Malformed(f"it has a key {json.dumps(key)} a record does not have")
    return LogRecord(level=level, target=value["target"], message=value["message"])


def forward_line(cartridge: str, line: str, logger: Optional[logging.Logger] = None) -> str:
    """Log one line of a cartridge's stderr as a host does, and return it as
    the cartridge's death report quotes it: a record as
    ``<level> <target>: <message>``, anything else as it is."""
    logger = logger or logging.getLogger(HOST_LOGGER)
    read = read_line(line)
    extra = {"cartridge": cartridge}
    if isinstance(read, LogRecord):
        logger.log(
            _LOGGING_LEVEL[read.level],
            "%s: %s",
            cartridge,
            read.message,
            extra={**extra, "origin": read.target},
        )
        return read.quoted()
    if isinstance(read, Malformed):
        logger.warning(
            "%s: the cartridge wrote a log record that is not well formed (%s): %s",
            cartridge,
            read.what,
            line,
            extra=extra,
        )
        return line
    logger.debug("%s: [cartridge stderr] %s", cartridge, line, extra=extra)
    return line


class RecordHandler(logging.Handler):
    """Writes each log record to stderr as a record line (``records``) or as a
    line a person reads (``lines``: ``[warn] message``)."""

    def __init__(self, mode: str, stream: Optional[TextIO] = None) -> None:
        if mode not in ("records", "lines"):
            raise ValueError(f"a cartridge's log is written as records or lines, not {mode!r}")
        super().__init__()
        self.mode = mode
        self._stream = stream

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
            if record.exc_info:
                message = f"{message}\n{logging.Formatter().formatException(record.exc_info)}"
            level = level_of_logging(record.levelno)
            if self.mode == "records":
                line = LogRecord(level=level, target=record.name, message=message).to_line()
            else:
                line = f"[{level}] {message}"
            stream = self._stream or sys.stderr
            # One write of the whole line, so lines from threads never interleave.
            stream.write(line + "\n")
            stream.flush()
        except Exception:
            self.handleError(record)


def install_cartridge_logging(mode: str, level: str) -> None:
    """Install the handler that writes this cartridge's log to stderr at
    ``level``: on the root logger, which every logger of the cartridge and
    the libraries it uses reaches. Python's ``warnings`` are logged through
    it, and an uncaught exception, in the main thread or any other, is logged
    as an error with its traceback.

    :raises RuntimeError: when the root logger already has a handler — one the
        cartridge installed itself, whose records would not reach the host.
    """
    root = logging.getLogger()
    if root.handlers:
        raise RuntimeError(
            "the cartridge's log could not be installed: the root logger already has a handler. "
            "The cartridge runtime installs it itself; a cartridge does not configure its own"
        )
    root.addHandler(RecordHandler(mode))
    root.setLevel(logging_level(level))
    logging.captureWarnings(True)

    def log_uncaught(kind, value, traceback) -> None:
        logging.getLogger("panic").error("uncaught %s", kind.__name__, exc_info=(kind, value, traceback))

    def log_uncaught_in_thread(args: threading.ExceptHookArgs) -> None:
        if args.exc_type is SystemExit:
            return
        thread = args.thread.name if args.thread is not None else "<unnamed>"
        logging.getLogger("panic").error(
            "uncaught %s in thread %r",
            args.exc_type.__name__,
            thread,
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = log_uncaught
    threading.excepthook = log_uncaught_in_thread
