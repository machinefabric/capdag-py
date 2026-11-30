"""A cartridge's own log, carried to its host as LOG frames (capdag.bifaci.cartridge_log)."""

import asyncio
import json
import logging
import os
import subprocess
import sys
import textwrap

import pytest

from capdag.bifaci import cartridge_log
from capdag.bifaci.frame import AttributionClass


class _Emitter:
    """A request's emitter: the LOG frames it was asked to send."""

    def __init__(self):
        self.sent = []

    def emit_log(self, level, attribution_class, message, arg_urn=None):
        self.sent.append((level, attribution_class, message))


@pytest.fixture
def logger():
    """A logger with the cartridge's handler at info, apart from the root."""
    logger = logging.getLogger("fixture.index")
    logger.propagate = False
    handler = cartridge_log.LogFrameHandler(level=cartridge_log.logging_level("info"))
    logger.addHandler(handler)
    logger.setLevel(cartridge_log.TRACE)
    yield logger
    logger.removeHandler(handler)
    logger.propagate = True


# TEST7280: a record logged while a request is handled is a LOG frame on that
# request: its level, its message, and the internal class; records below the
# level the host asked for are not sent.
def test_7280_a_record_in_a_request_is_its_log_frame(logger):
    emitter = _Emitter()
    with cartridge_log.in_request(emitter):
        logger.warning("the copy is removed path=%s", "/m")
        logger.info("fetched")
        logger.debug("not sent")
    assert emitter.sent == [
        ("warn", AttributionClass.INTERNAL, "the copy is removed path=/m"),
        ("info", AttributionClass.INTERNAL, "fetched"),
    ]


# TEST7281: a record logged under no request goes nowhere, and each request's
# records go to that request alone.
def test_7281_a_record_outside_a_request_goes_nowhere(logger):
    first, second = _Emitter(), _Emitter()
    logger.warning("before any request")
    with cartridge_log.in_request(first):
        logger.warning("first")
    with cartridge_log.in_request(second):
        logger.warning("second")
    logger.warning("after them")
    assert first.sent == [("warn", AttributionClass.INTERNAL, "first")]
    assert second.sent == [("warn", AttributionClass.INTERNAL, "second")]


# TEST7282: the level variable takes the six level words and nothing else,
# and a host names its own level as one of them.
def test_7282_level_words(monkeypatch):
    for level in cartridge_log.LEVELS:
        monkeypatch.setenv(cartridge_log.LOG_LEVEL_ENV, level)
        assert cartridge_log.level_from_env() == level
    monkeypatch.delenv(cartridge_log.LOG_LEVEL_ENV)
    assert cartridge_log.level_from_env() == "warn"
    for wrong in ("WARN", "warning", ""):
        monkeypatch.setenv(cartridge_log.LOG_LEVEL_ENV, wrong)
        with pytest.raises(ValueError, match=cartridge_log.LOG_LEVEL_ENV):
            cartridge_log.level_from_env()
    host = logging.getLogger("capdag.test.level")
    for level in (logging.ERROR, logging.WARNING, logging.INFO, logging.DEBUG, cartridge_log.TRACE):
        host.setLevel(level)
        assert cartridge_log.host_level(host) in cartridge_log.LEVELS


# TEST7283: a task the handler starts logs to the handler's request.
def test_7283_a_task_the_handler_starts_logs_to_its_request(logger):
    emitter = _Emitter()

    async def handler():
        async def task():
            logger.warning("from the task")

        await asyncio.create_task(task())

    with cartridge_log.in_request(emitter):
        asyncio.run(handler())
    assert emitter.sent == [("warn", AttributionClass.INTERNAL, "from the task")]


def _cartridge_script(tmp_path):
    """A cartridge that runs the runtime as a cartridge does, and logs from a
    request the way a handler would, in place of the CBOR session, which
    needs a host: each LOG frame its request is sent is printed on stdout as
    JSON."""
    script = tmp_path / "cartridge.py"
    script.write_text(
        textwrap.dedent(
            """
            import json, logging, sys, warnings
            from capdag.bifaci import cartridge_log
            from capdag.bifaci.cartridge_runtime import CartridgeRuntime

            class Printed:
                def emit_log(self, level, attribution_class, message, arg_urn=None):
                    print(json.dumps([level, attribution_class.as_str(), message]), flush=True)

            def run_cbor_mode(self):
                with cartridge_log.in_request(Printed()):
                    logging.getLogger("fixture").warning("logged by the cartridge")
                    logging.getLogger("fixture").info("not sent at warn")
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


# TEST7284: a cartridge started with a level the variable does not name stops
# before its handshake: it exits failing and sends nothing.
def test_7284_an_unknown_level_stops_the_cartridge_before_its_handshake(tmp_path):
    refused = _run_cartridge(_cartridge_script(tmp_path), "loud")
    assert refused.returncode != 0
    assert refused.stdout == ""


# TEST8076: the runtime sends what the cartridge logs in a request, and
# Python's warnings, as LOG frames at the level it was started with, and
# nothing below it; it writes none of it on stderr.
def test_8076_the_runtime_sends_records_and_warnings_as_log_frames(tmp_path):
    done = _run_cartridge(_cartridge_script(tmp_path), "warn")
    assert done.returncode == 0, done.stderr
    sent = [json.loads(line) for line in done.stdout.splitlines()]
    assert ["warn", "internal", "logged by the cartridge"] in sent, sent
    assert not any(message == "not sent at warn" for _, _, message in sent), sent
    assert any(level == "warn" and "a deprecation" in message for level, _, message in sent), sent
    assert "logged by the cartridge" not in done.stderr
