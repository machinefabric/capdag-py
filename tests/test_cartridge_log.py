"""A cartridge's own log, carried to its host on stderr (capdag.bifaci.cartridge_log)."""

import io
import json
import logging
import os
import subprocess
import sys
import textwrap

import pytest

from capdag.bifaci import cartridge_log
from capdag.bifaci.cartridge_log import LogRecord, Malformed, RAW, read_line


# TEST7280: a record is one line whose capdag_log key is its level, and reads
# back as the same record.
def test_7280_record_round_trips_through_its_line():
    record = LogRecord(
        level="warn",
        target="modelcartridge::index",
        message='the local copy of "a" is removed: its hash does not match\nsecond line',
    )
    line = record.to_line()
    assert "\n" not in line
    assert json.loads(line)[cartridge_log.RECORD_KEY] == "warn"
    assert read_line(line) == record


# TEST7281: what is not a record is a raw line, and a line that names
# capdag_log but breaks the record's shape is malformed, saying how.
def test_7281_raw_and_malformed_lines():
    assert read_line("thread 'main' panicked at src/main.rs:3:5") is RAW
    assert read_line('{"level":"warn","message":"x"}') is RAW
    assert read_line("[1, 2]") is RAW

    def malformed(line):
        read = read_line(line)
        assert isinstance(read, Malformed), f"{line} read as {read!r}"
        return read.what

    assert "loud" in malformed('{"capdag_log":"loud","target":"t","message":"m"}')
    assert "off" in malformed('{"capdag_log":"off","target":"t","message":"m"}')
    assert "target" in malformed('{"capdag_log":"warn","message":"m"}')
    assert "message" in malformed('{"capdag_log":"warn","target":"t","message":3}')
    assert '"at"' in malformed('{"capdag_log":"warn","target":"t","message":"m","at":1}')


# TEST7282: the level variable takes the six level words and nothing else.
def test_7282_level_words(monkeypatch):
    for level in cartridge_log.LEVELS:
        monkeypatch.setenv(cartridge_log.LOG_LEVEL_ENV, level)
        assert cartridge_log.level_from_env() == level
    monkeypatch.delenv(cartridge_log.LOG_LEVEL_ENV)
    assert cartridge_log.level_from_env() == "warn"
    for wrong in ("WARN", "warning"):
        monkeypatch.setenv(cartridge_log.LOG_LEVEL_ENV, wrong)
        with pytest.raises(ValueError, match=cartridge_log.LOG_LEVEL_ENV):
            cartridge_log.level_from_env()
    logger = logging.getLogger("capdag.test.level")
    logger.setLevel(logging.INFO)
    assert cartridge_log.host_level(logger) == "info"
    logger.setLevel(cartridge_log.TRACE)
    assert cartridge_log.host_level(logger) == "trace"


# TEST7283: a host logs each record a cartridge writes at the record's level
# as that cartridge's, a raw line at debug, and a malformed record at warn
# quoting it; what it keeps for a death report is the record rendered and the
# other lines as they are.
def test_7283_host_forwards_each_line_at_its_level(caplog):
    record = LogRecord(level="warn", target="fixture::index", message="the copy is removed").to_line()
    malformed = '{"capdag_log":"loud","target":"t","message":"m"}'
    with caplog.at_level(logging.DEBUG, logger=cartridge_log.HOST_LOGGER):
        quoted = [
            cartridge_log.forward_line("fixture", record),
            cartridge_log.forward_line("fixture", "thread 'main' panicked"),
            cartridge_log.forward_line("fixture", malformed),
        ]
    assert quoted == ["warn fixture::index: the copy is removed", "thread 'main' panicked", malformed]
    logged = [(r.levelno, r.name, r.cartridge, r.getMessage()) for r in caplog.records]
    assert logged[0] == (logging.WARNING, cartridge_log.HOST_LOGGER, "fixture", "fixture: the copy is removed")
    assert logged[1][0] == logging.DEBUG and "thread 'main' panicked" in logged[1][3]
    assert logged[2][0] == logging.WARNING and "not well formed" in logged[2][3] and "loud" in logged[2][3]
    assert len(logged) == 3


# TEST7284: a cartridge's events are written as records at the level it was
# started with, and nothing below it.
def test_7284_records_are_written_at_the_level_given():
    stream = io.StringIO()
    logger = logging.getLogger("fixture.index")
    logger.propagate = False
    handler = cartridge_log.RecordHandler("records", stream)
    logger.addHandler(handler)
    logger.setLevel(cartridge_log.logging_level("info"))
    try:
        logger.warning("the copy is removed path=%s", "/m")
        logger.info("fetched")
        logger.debug("not written")
    finally:
        logger.removeHandler(handler)
        logger.propagate = True
    read = [read_line(line) for line in stream.getvalue().splitlines()]
    assert read == [
        LogRecord(level="warn", target="fixture.index", message="the copy is removed path=/m"),
        LogRecord(level="info", target="fixture.index", message="fetched"),
    ]


def _cartridge_script(tmp_path):
    """A cartridge that runs the runtime as a cartridge does, and logs from
    where a handler would: in place of the CBOR session, which needs a host."""
    script = tmp_path / "cartridge.py"
    script.write_text(
        textwrap.dedent(
            """
            import logging, warnings
            from capdag.bifaci.cartridge_runtime import CartridgeRuntime

            def run_cbor_mode(self):
                logging.getLogger("fixture").warning("logged by the cartridge")
                logging.getLogger("fixture").info("not written at warn")
                warnings.warn("a deprecation")

            CartridgeRuntime.run_cbor_mode = run_cbor_mode
            CartridgeRuntime.run(CartridgeRuntime.__new__(CartridgeRuntime))
            """
        ),
        encoding="utf-8",
    )
    return script


def _run_cartridge(script, level):
    env = {k: v for k, v in os.environ.items() if k != cartridge_log.LOG_LEVEL_ENV}
    if level is not None:
        env[cartridge_log.LOG_LEVEL_ENV] = level
    return subprocess.run(
        [sys.executable, str(script)], env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120
    )


# TEST7285: a cartridge started with a level the variable does not name stops
# at once, naming the variable.
def test_7285_an_unknown_level_stops_the_cartridge(tmp_path):
    refused = _run_cartridge(_cartridge_script(tmp_path), "loud")
    assert refused.returncode != 0
    assert cartridge_log.LOG_LEVEL_ENV in refused.stderr
    assert "logged by the cartridge" not in refused.stderr


# TEST8076: the runtime writes what the cartridge logs, and Python's warnings,
# as records at the level it was started with, and nothing below it.
def test_8076_runtime_writes_records_at_its_level(tmp_path):
    done = _run_cartridge(_cartridge_script(tmp_path), "warn")
    assert done.returncode == 0, done.stderr
    read = [read_line(line) for line in done.stderr.splitlines()]
    assert LogRecord(level="warn", target="fixture", message="logged by the cartridge") in read, done.stderr
    assert not any(isinstance(r, LogRecord) and r.message == "not written at warn" for r in read), done.stderr
    assert any(
        isinstance(r, LogRecord) and r.target == "py.warnings" and "a deprecation" in r.message for r in read
    ), done.stderr
