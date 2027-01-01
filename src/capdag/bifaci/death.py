"""How a cartridge died: what its output and its process said of it."""

import signal
import sys
from dataclasses import dataclass

from capdag.bifaci.io import CborError, UnexpectedEofError

# How long a cartridge whose output ended on its own is given to exit before
# the host takes it to be still running. A crashing process closes its output
# before it can be collected, so the end of the stream usually arrives first;
# asked at once, a crash read as a process still running. Mirrors the
# reference host's EXIT_WAIT_LIMIT.
EXIT_WAIT_LIMIT = 5.0


@dataclass(frozen=True)
class StreamEnd:
    """How a cartridge's output stream ended, as its reader saw it."""
    # "closed": between two frames. "broken": a read failed, or the stream
    # ended part way through a frame. "malformed": the cartridge wrote
    # something that is not a frame.
    kind: str
    error: str = ""

    @staticmethod
    def closed() -> "StreamEnd":
        return StreamEnd("closed")

    @staticmethod
    def from_read_error(error: BaseException) -> "StreamEnd":
        # A failed read is raised as the base CborError ("Read failed: …");
        # every subclass but UnexpectedEofError says the bytes were not a frame.
        if isinstance(error, UnexpectedEofError) or type(error) is CborError:
            return StreamEnd("broken", str(error))
        if isinstance(error, CborError):
            return StreamEnd("malformed", str(error))
        # The stream object itself failed (closed under the reader, an OS error).
        return StreamEnd("broken", f"{type(error).__name__}: {error}")


_WINDOWS_EXCEPTIONS = {
    0x80000003: "STATUS_BREAKPOINT",
    0xC0000005: "STATUS_ACCESS_VIOLATION",
    0xC000001D: "STATUS_ILLEGAL_INSTRUCTION",
    0xC0000094: "STATUS_INTEGER_DIVIDE_BY_ZERO",
    0xC00000FD: "STATUS_STACK_OVERFLOW",
    0xC0000374: "STATUS_HEAP_CORRUPTION",
    0xC0000409: "STATUS_STACK_BUFFER_OVERRUN",
    0xC0000417: "STATUS_INVALID_CRUNTIME_PARAMETER",
    0xC0000420: "STATUS_ASSERTION_FAILURE",
}
_WINDOWS_STATUSES = {
    0xC0000135: "STATUS_DLL_NOT_FOUND",
    0xC0000139: "STATUS_ENTRYPOINT_NOT_FOUND",
    0xC000013A: "STATUS_CONTROL_C_EXIT",
    0xC0000142: "STATUS_DLL_INIT_FAILED",
}


def describe_windows_exit_code(code: int) -> str:
    """A Windows process's exit code, in words: a crash names the exception it
    ended with, a process the loader could not start the status that stopped
    it, and anything else is the program's own exit code."""
    code &= 0xFFFFFFFF
    if code in _WINDOWS_EXCEPTIONS:
        return f"exception 0x{code:08X} ({_WINDOWS_EXCEPTIONS[code]})"
    if code in _WINDOWS_STATUSES:
        return f"status 0x{code:08X} ({_WINDOWS_STATUSES[code]})"
    if code >= 0x80000000:
        return f"exit code {code - 0x100000000} (0x{code:08X})"
    return f"exit code {code}"


def describe_exit(returncode: int) -> str:
    """How a process ended, from its ``returncode``: its exit code, the signal
    that killed it, or on Windows the exception it ended with."""
    if sys.platform == "win32":
        return describe_windows_exit_code(returncode)
    if returncode < 0:
        number = -returncode
        try:
            return f"killed by signal {number} ({signal.Signals(number).name})"
        except ValueError:
            return f"killed by signal {number}"
    return f"exit code {returncode}"


def death_report(cartridge: str, stream: StreamEnd, process_end: tuple) -> str:
    """What happened to a cartridge that died without the host ending it: how
    its output ended and how its process did, in one sentence naming it.

    ``process_end`` is ``("exited", returncode)``, ``("killed",)`` (still
    running when the host gave up on it), ``("unknown", error)`` or
    ``("no_process",)`` (an attached cartridge)."""
    waited = int(EXIT_WAIT_LIMIT)
    if process_end[0] == "killed":
        if stream.kind == "closed":
            return (
                f"Cartridge {cartridge} closed its output and was still running "
                f"{waited}s later, so it was killed."
            )
        if stream.kind == "broken":
            return (
                f"Cartridge {cartridge} stopped answering: reading its output failed: "
                f"{stream.error}, and it was still running {waited}s later, so it was killed."
            )
        return f"Cartridge {cartridge} wrote output that is not a frame ({stream.error}), so it was killed."
    if process_end[0] == "exited":
        ended = f"Cartridge {cartridge} exited unexpectedly ({describe_exit(process_end[1])})"
    elif process_end[0] == "no_process":
        ended = f"Cartridge {cartridge} disconnected unexpectedly"
    else:
        ended = (
            f"Cartridge {cartridge} stopped unexpectedly, and was killed because whether it "
            f"had exited could not be read ({process_end[1]})"
        )
    if stream.kind == "closed":
        return f"{ended}."
    if stream.kind == "broken":
        return f"{ended}: reading its output failed: {stream.error}."
    return f"{ended}: its output is not a frame: {stream.error}."
