"""A hosted cartridge's life against its host's (docs 13.1, 14.1): it is in a
process group of its own, so a terminal's interrupt reaches only the host; it
ends when its stdin closes, whatever its handlers are reading; and it ends
when its host is killed, even with its stdin held open. (mirrors the
reference's tests/cartridge_lifecycle.rs)

The host is a Python process started by the test in a group of its own: the
test signals and kills that process, never its own group. The cartridge is a
real one, running this runtime.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time

import cbor2
import pytest

from capdag.bifaci.cartridge_runtime import HOST_GONE_GRACE
from capdag.bifaci.frame import Frame, FrameType, MessageId, SeqAssigner, compute_checksum
from capdag.bifaci.io import FrameReader, FrameWriter, handshake
from capdag.bifaci.policy import HostPolicy, NetworkPolicy
from capdag.standard.caps import identity_cap

DRAIN_CAP = 'cap:in="media:enc=utf8;chunk-stream";test-drain;out="media:void"'
TICKS_CAP = 'cap:in="media:tick";test-ticks;out="media:void"'
SLOW_TICKS_CAP = 'cap:in="media:tick";test-slow-ticks;out="media:void"'

_MANIFEST = {
    "name": "LifecycleCartridge",
    "version": "1.0.0",
    "channel": "release",
    "registry_url": None,
    "description": "A cartridge whose handlers read their input whole",
    "cap_groups": [{
        "name": "default",
        "caps": [
            identity_cap().to_dict(),
            {
                "urn": DRAIN_CAP,
                "title": "Drain",
                "aliases": ["drain"],
                "args": [{
                    "media_urn": "media:enc=utf8;chunk-stream", "name": "input", "required": True,
                    "is_sequence": True, "sources": [{"stdin": "media:enc=utf8;chunk-stream"}],
                }],
            },
            {
                "urn": TICKS_CAP,
                "title": "Ticks",
                "aliases": ["ticks"],
                "args": [{
                    "media_urn": "media:tick", "name": "input", "required": True,
                    "is_sequence": True, "streaming": True, "sources": [{"stdin": "media:tick"}],
                }],
            },
            {
                "urn": SLOW_TICKS_CAP,
                "title": "Slow ticks",
                "aliases": ["slow-ticks"],
                "args": [{
                    "media_urn": "media:tick", "name": "input", "required": True,
                    "is_sequence": True, "streaming": True, "sources": [{"stdin": "media:tick"}],
                }],
            },
        ],
    }],
}

_CARTRIDGE = """
import json, threading, time
from capdag.bifaci.cartridge_runtime import WET_KEY_REQUEST, CartridgeRuntime, DiscardOp
from capdag.bifaci.live_feed import LiveFeedItem
from ops import Op, OpMetadata

def open_ticks(selector, sink):
    # An endless feed of the cartridge's own: it runs until a push says the
    # feed is closed.
    def produce():
        index = 0
        while sink.push(LiveFeedItem(payload=b"tick", pts_us=index * 5000,
                                     capture_ts_us=int(time.time() * 1e6))):
            index += 1
            time.sleep(0.005)
    threading.Thread(target=produce, daemon=True).start()
    return None

class SlowTicksOp(Op):
    # Starts late, so the feed keeps what it captures meanwhile, and then reads
    # far slower than the feed goes: it never catches up. It says "reading"
    # once it has begun.
    async def perform(self, dry, wet):
        req = wet.get_required(WET_KEY_REQUEST)
        ticks = req.take_input().recv()
        time.sleep(1.0)
        first = True
        while ticks.recv() is not None:
            if first:
                req.emitter().progress(0.0, "reading")
                first = False
            time.sleep(0.05)

    def metadata(self):
        return OpMetadata.builder("SlowTicksOp").build()

runtime = CartridgeRuntime(json.dumps(MANIFEST).encode("utf-8"))
runtime.register_op_type(DRAIN_CAP, DiscardOp)
runtime.register_op_type(TICKS_CAP, DiscardOp)
runtime.register_op_type(SLOW_TICKS_CAP, SlowTicksOp)
runtime.register_live_family("media:live;ticks", "media:tick", open_ticks)
runtime.run()
"""

_HOST = r"""
import os, signal, subprocess, sys, time
from capdag.bifaci import launch
from capdag.bifaci.io import FrameReader, FrameWriter, handshake

role, cartridge = sys.argv[1], sys.argv[2]
proc = launch.spawn(
    [sys.executable, cartridge], env=dict(os.environ),
    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
)
# The host is ready once its cartridge runs: a cartridge that cannot start
# fails here, with its own error, and is never taken for one a signal ended.
handshake(FrameReader(proc.stdout), FrameWriter(proc.stdin))
if role == "interrupted":
    # A handler, not SIG_IGN, which the cartridge would inherit: the host
    # lives through the interrupt as a CLI host does.
    signal.signal(signal.SIGINT, lambda signum, frame: None)
    print(f"ready {proc.pid}", flush=True)
    # Until the test closes this host's stdin. Then the host says, by its exit
    # status, whether its cartridge was still running: it alone can tell (a
    # cartridge that died is its zombie until it collects it).
    sys.stdin.read()
    # An interrupted Python process takes more than a second to end here: its
    # shutdown waits for the thread reading stdin. One still running after 3 s
    # was not sent the interrupt.
    try:
        ended = proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        ended = None
    if ended is not None:
        sys.stderr.write(f"the cartridge ended while its host ran: {ended}\n")
        raise SystemExit(1)
    proc.kill()
    proc.wait()
elif role == "killed":
    # The cartridge's stdin is held open by another process, so its closing
    # cannot end the cartridge: only the backstop can.
    if os.name == "nt":
        holder = subprocess.Popen(["ping", "-n", "120", "127.0.0.1"], stdin=proc.stdin,
                                  stdout=subprocess.DEVNULL)
    else:
        holder = subprocess.Popen(["sleep", "120"], stdin=proc.stdin)
    print(f"ready {proc.pid} {holder.pid}", flush=True)
    time.sleep(120)
else:
    raise SystemExit(f"no host role {role!r}")
"""


def _cartridge_script(tmp_path):
    script = tmp_path / "cartridge.py"
    script.write_text(
        f"MANIFEST = {json.dumps(_MANIFEST)!r}\nMANIFEST = __import__('json').loads(MANIFEST)\n"
        f"DRAIN_CAP = {DRAIN_CAP!r}\nTICKS_CAP = {TICKS_CAP!r}\nSLOW_TICKS_CAP = {SLOW_TICKS_CAP!r}\n" + textwrap.dedent(_CARTRIDGE),
        encoding="utf-8",
    )
    return script


def _start_host(tmp_path, role):
    """Start a host in a process group of its own, playing ``role``; the pids
    it says once its cartridge runs."""
    host_script = tmp_path / "host.py"
    host_script.write_text(textwrap.dedent(_HOST), encoding="utf-8")
    group = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"process_group": 0}
    host = subprocess.Popen(
        [sys.executable, str(host_script), role, str(_cartridge_script(tmp_path))],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, **group,
    )
    line = host.stdout.readline()
    assert line.startswith("ready "), f"the host says it is ready: {line!r}"
    return host, [int(pid) for pid in line.split()[1:]]


def _running(pid: int) -> bool:
    """Whether ``pid`` names a running process (on Linux, a zombie is not one)."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        process = kernel32.OpenProcess(0x1000, False, pid)
        if not process:
            return False
        code = wintypes.DWORD()
        asked = kernel32.GetExitCodeProcess(process, ctypes.byref(code))
        kernel32.CloseHandle(process)
        return bool(asked) and code.value == 259
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        with open(f"/proc/{pid}/stat") as stat:
            return stat.read().rsplit(")", 1)[1].split()[0] != "Z"
    except FileNotFoundError:
        return True


def _ends_within(pid: int, limit: float) -> bool:
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if not _running(pid):
            return True
        time.sleep(0.05)
    return not _running(pid)


def _end(pid: int) -> None:
    """End a process this test started, by its pid."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
        return
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


# TEST7490: a terminal's interrupt goes to its foreground process group, the
# host's: the host lives through it, and so does its cartridge, which is in a
# group of its own and is not sent it.
@pytest.mark.skipif(os.name == "nt", reason="a POSIX process group and SIGINT")
def test_7490_an_interrupt_to_the_hosts_group_does_not_reach_its_cartridge(tmp_path):
    host, (cartridge,) = _start_host(tmp_path, "interrupted")
    os.killpg(host.pid, signal.SIGINT)
    time.sleep(0.5)
    host_ran_on = host.poll() is None
    host.stdin.close()
    status = host.wait(timeout=10)
    if _running(cartridge):
        _end(cartridge)
    assert host_ran_on, "the host lives through the interrupt"
    assert status == 0, (
        "the cartridge was sent the interrupt meant for its host's terminal, which ended it: "
        f"it is in its host's process group (host exit {status})"
    )


# TEST7492: a cartridge whose host is killed ends within 5 s, though its stdin
# is held open: by the watch of its host, and on Windows the job object.
def test_7492_a_cartridge_ends_when_its_host_is_killed(tmp_path):
    host, (cartridge, holder) = _start_host(tmp_path, "killed")
    # Its runtime is watching: the watch starts before its handshake, which the
    # host has completed.
    assert _running(cartridge), "the cartridge runs while its host does"
    host.kill()
    host.wait(timeout=10)
    ended = _ends_within(cartridge, 5.0)
    _end(holder)
    if not ended:
        _end(cartridge)
    assert ended, "the cartridge outlived its killed host by 5 s"


def _start_cartridge(tmp_path):
    """Start the cartridge as this test's own, shake hands and send the
    host's policy (a runtime serves no routed request before it)."""
    child = subprocess.Popen(
        [sys.executable, str(_cartridge_script(tmp_path))],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )
    reader = FrameReader(child.stdout)
    writer = FrameWriter(child.stdin)
    handshake(reader, writer)
    writer.write(Frame.policy(HostPolicy(NetworkPolicy.OFFLINE)))
    return child, reader, writer


def _close_stdin_and_wait(child, reader):
    """Close the cartridge's stdin; how long it took to exit, and its status,
    or None when it was still running 3 s later. What it still writes is read,
    as a host that closed its side reads to the end."""
    threading.Thread(target=lambda: child.stdout.read(), daemon=True).start()
    child.stdin.close()
    closed = time.monotonic()
    try:
        status = child.wait(timeout=3.0)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()
        return None
    return time.monotonic() - closed, status


# TEST7491: a cartridge whose handler reads its input whole while the host
# streams a feed into it, with no end, exits within 3 s of its stdin closing,
# with status 0: the handler's input ends and it returns.
def test_7491_a_handler_reading_a_feed_whole_does_not_outlive_stdin(tmp_path):
    child, reader, writer = _start_cartridge(tmp_path)
    rid = MessageId.new_uuid()
    seq = SeqAssigner()

    def send(frame):
        seq.assign(frame)
        writer.write(frame)

    send(Frame.req(rid, DRAIN_CAP, b"", "application/cbor"))
    send(Frame.stream_start_unbounded(rid, "input", "media:enc=utf8;chunk-stream", True))
    for index in range(3):
        payload = cbor2.dumps(bytes([index]) * 16)
        send(Frame.chunk(rid, "input", index, payload, index, compute_checksum(payload)))
    # The runtime takes the request before it sees its stdin end (frames are
    # taken in order); the pause lets the handler be reading when it does.
    time.sleep(0.5)
    exited = _close_stdin_and_wait(child, reader)
    assert exited is not None, "the cartridge outlived its closed stdin by 3 s"
    took, status = exited
    assert status == 0, f"it exits with status 0 after {took:.2f}s: {status}"


# TEST7493: a cartridge whose handler reads a live feed it opened itself (a
# family of its own, here endless ticks) with no stop condition exits within
# 3 s of its stdin closing, with status 0: the feed is closed.
def test_7493_a_handler_reading_its_own_live_feed_does_not_outlive_stdin(tmp_path):
    child, reader, writer = _start_cartridge(tmp_path)
    rid = MessageId.new_uuid()
    seq = SeqAssigner()

    def send(frame):
        seq.assign(frame)
        writer.write(frame)

    selector = cbor2.dumps(json.dumps({"params": {}}))
    send(Frame.req(rid, TICKS_CAP, b"", "application/cbor"))
    send(Frame.stream_start(rid, "ref", "media:live;ticks"))
    send(Frame.chunk(rid, "ref", 0, selector, 0, compute_checksum(selector)))
    send(Frame.stream_end(rid, "ref", 1))
    send(Frame.end(rid))
    # The feed is opened and drained by the handler, which answers nothing
    # until it ends: the pause lets it run.
    time.sleep(0.5)
    exited = _close_stdin_and_wait(child, reader)
    assert exited is not None, "the cartridge outlived its closed stdin by 3 s"
    took, status = exited
    assert status == 0, f"it exits with status 0 after {took:.2f}s: {status}"


# TEST7494: what a feed kept for a handler that started late is dropped when
# the host goes, not delivered: a handler with many seconds of it still to read
# sees its input end at once, and the cartridge exits with status 0 because the
# handler returned, before the grace for one that does not is over.
def test_7494_what_a_feed_kept_is_dropped_when_the_host_goes(tmp_path):
    child, reader, writer = _start_cartridge(tmp_path)
    rid = MessageId.new_uuid()
    seq = SeqAssigner()

    def send(frame):
        seq.assign(frame)
        writer.write(frame)

    selector = cbor2.dumps(json.dumps({"params": {}}))
    send(Frame.req(rid, SLOW_TICKS_CAP, b"", "application/cbor"))
    send(Frame.stream_start(rid, "ref", "media:live;ticks"))
    send(Frame.chunk(rid, "ref", 0, selector, 0, compute_checksum(selector)))
    send(Frame.stream_end(rid, "ref", 1))
    send(Frame.end(rid))
    # A second of ticks is kept by the time the handler reads its first.
    while True:
        frame = reader.read()
        assert frame is not None, "the cartridge runs until its handler reads"
        assert frame.frame_type != FrameType.ERR, f"the handler reads: {frame.error_message()}"
        if frame.id == rid and frame.log_message() == "reading":
            break
    exited = _close_stdin_and_wait(child, reader)
    assert exited is not None, "the cartridge outlived its closed stdin by 3 s"
    took, status = exited
    assert status == 0, f"it exits with status 0 after {took:.2f}s: {status}"
    assert took < 0.75 * HOST_GONE_GRACE, (
        f"it exited after {took:.2f}s, the grace of {HOST_GONE_GRACE} s for a handler that does not "
        "return: what the feed kept was still being delivered"
    )
