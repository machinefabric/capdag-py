"""A stand-in is a cartridge a test installs: a launcher in a folder of its own, which
notes that it was started, and this module, which the launcher runs. It takes the
steps the folder's ``steps`` lists, one a line, and then plays the cartridge:

    sleep <seconds>     waits
    await <path>        waits until the path is there
    hang                is alive and does no more, longer than any test waits
    stubborn            hangs, and heeds no request to end
    exit <code>         ends
    say <words>         writes to stderr
    need <path>         ends with 3 unless the path is there
    log <path>          writes a line that is never the same to a file
    calls <path>        writes such a line at every call it answers from then on
    leave <where> <what> <file>
                        leaves a process running, whose id it writes to the file:
                        in its "group" or "away" from it, where the system has a way
                        out of it, holding its "out", its "err", "both" or "none"
    # <words>           nothing: it makes the folder's bytes others

It is played as "serves", which answers every call with what it was sent, or
"garbles", which greets and then echoes something else.
"""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

#: The launcher, by the name that its system starts.
ENTRY = "cart.cmd" if os.name == "nt" else "cart"

#: How many times longer than here what a test waits for, and what a stand-in does,
#: may take: a Windows guest starts a process slowly.
PACE = 6 if os.name == "nt" else 1

_ROOT = Path(__file__).resolve().parent.parent


def place(directory, how, steps=""):
    """Write a stand-in in ``directory`` that takes ``steps`` before it plays ``how``,
    and give its entry."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "steps").write_text(steps, encoding="utf-8")
    entry = directory / ENTRY
    runs = [sys.executable, str(Path(__file__).resolve()), how, str(directory / "steps")]
    if os.name == "nt":
        # One line, so that nothing more is read of a launcher that was replaced.
        entry.write_text(f'@(echo started>>"{directory}.starts") & ' + " ".join(f'"{each}"' for each in runs) + "\n")
    else:
        entry.write_text(
            f"#!/bin/sh\necho started >> '{directory}.starts'\nexec " + " ".join(f"'{each}'" for each in runs) + "\n"
        )
        entry.chmod(0o755)
    return entry


def times_started(directory):
    """How many times the cartridge in ``directory`` was started."""
    starts = directory.parent / f"{directory.name}.starts"
    return starts.read_text().count("started") if starts.exists() else 0


def ended(file):
    """Wait until the process a stand-in left, by the file its id is in, has
    ended."""
    from capdag.bifaci.host_watch import _process_exists

    left, deadline = int(file.read_text()), time.monotonic() + 5 * PACE
    while _process_exists(left):
        assert time.monotonic() < deadline, "what a cartridge left ends with it"
        time.sleep(0.02)


#: The files a line is written to at every call.
_CALLS = []


def _write_line(path):
    with open(path, "a") as file:
        file.write(f"{time.time_ns()} {os.getpid()}\n")


def _take(step, rest):
    if step == "sleep":
        time.sleep(float(rest) * PACE)
    elif step == "await":
        while not os.path.exists(rest):
            time.sleep(0.02)
    elif step in ("hang", "stubborn"):
        if step == "stubborn":
            for name in ("SIGTERM", "SIGINT", "SIGHUP", "SIGBREAK"):
                if hasattr(signal, name):
                    signal.signal(getattr(signal, name), signal.SIG_IGN)
        time.sleep(30 * PACE)
        sys.exit(0)
    elif step == "exit":
        sys.exit(int(rest))
    elif step == "say":
        print(rest, file=sys.stderr, flush=True)
    elif step == "need":
        if not os.path.exists(rest):
            sys.exit(3)
    elif step == "log":
        _write_line(rest)
    elif step == "calls":
        _CALLS.append(rest)
    elif step == "leave":
        where, holds, file = rest.split(" ", 2)
        left = subprocess.Popen(
            [sys.executable, "-c", f"import time; time.sleep({30 * PACE})"],
            stdin=subprocess.DEVNULL,
            stdout=None if holds in ("out", "both") else subprocess.DEVNULL,
            stderr=None if holds in ("err", "both") else subprocess.DEVNULL,
            start_new_session=where == "away",
        )
        Path(file).write_text(str(left.pid))
    elif step not in ("", "#"):
        sys.exit(f"there is no step '{step}'")


def _play(how):
    sys.path.insert(0, str(_ROOT))
    from capdag.bifaci.frame import Frame, FrameType, compute_checksum
    from capdag.bifaci.io import FrameReader, FrameWriter, handshake_accept
    from capdag.bifaci.pools import PoolState
    from tests.definitions import IDENTITY_CAP_JSON

    reader, writer = FrameReader(sys.stdin.buffer), FrameWriter(sys.stdout.buffer)
    manifest = (
        '{"name":"standin","version":"1.0.0","channel":"release","registry_url":null,"description":"Stands in",'
        '"cap_groups":[{"name":"default","caps":[' + IDENTITY_CAP_JSON + '],"adapter_urns":[]}]}'
    )
    handshake_accept(reader, writer, manifest.encode(), {"cap:effect=none": PoolState(), "all": PoolState()})
    call, body = None, bytearray()
    while (frame := reader.read()) is not None:
        if frame.frame_type == FrameType.REQ:
            call, body = frame, bytearray()
        elif frame.frame_type == FrameType.CHUNK:
            body.extend(frame.payload)
        elif frame.frame_type == FrameType.END:
            for path in _CALLS:
                _write_line(path)
            said = b"\x43not" if how == "garbles" else bytes(body)
            for answer in (
                Frame.stream_start(call.id, "answer", "media:"),
                Frame.chunk(call.id, "answer", 0, said, 0, compute_checksum(said)),
                Frame.stream_end(call.id, "answer", 1),
                Frame.end(call.id, None),
            ):
                answer.routing_id = call.routing_id
                writer.write(answer)


if __name__ == "__main__":
    for line in Path(sys.argv[2]).read_text(encoding="utf-8").splitlines():
        _take(*line.partition(" ")[::2])
    _play(sys.argv[1])
