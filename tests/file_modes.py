"""Running a test's file reads where every file's mode binds them.

Root reads and searches past a file's mode through CAP_DAC_OVERRIDE and
CAP_DAC_READ_SEARCH, so a test that needs a mode to deny a read proves
nothing when the suite runs as root unless the read runs without them.
"""

import ctypes
import os
import sys
import threading

import pytest

# The capability ABI of capget(2)/capset(2), version 3: a header naming the
# thread, then two 32-bit words of each set.
_LINUX_CAPABILITY_VERSION_3 = 0x20080522
_CAP_DAC_OVERRIDE = 1
_CAP_DAC_READ_SEARCH = 2


class _CapUserHeader(ctypes.Structure):
    _fields_ = [("version", ctypes.c_uint32), ("pid", ctypes.c_int32)]


class _CapUserData(ctypes.Structure):
    _fields_ = [
        ("effective", ctypes.c_uint32),
        ("permitted", ctypes.c_uint32),
        ("inheritable", ctypes.c_uint32),
    ]


def _drop_file_mode_override_on_this_thread():
    libc = ctypes.CDLL(None, use_errno=True)
    header = _CapUserHeader(_LINUX_CAPABILITY_VERSION_3, 0)
    data = (_CapUserData * 2)()
    if libc.capget(ctypes.byref(header), data) != 0:
        errno = ctypes.get_errno()
        raise OSError(errno, f"capget on this thread: {os.strerror(errno)}")
    data[0].effective &= ~(1 << _CAP_DAC_OVERRIDE | 1 << _CAP_DAC_READ_SEARCH)
    if libc.capset(ctypes.byref(header), data) != 0:
        errno = ctypes.get_errno()
        raise OSError(
            errno,
            "capset dropping CAP_DAC_OVERRIDE and CAP_DAC_READ_SEARCH: "
            f"{os.strerror(errno)}",
        )


def with_file_modes_enforced(fn):
    """Return fn(), run where the kernel holds it to every file's mode.

    On Linux fn runs on an OS thread of its own whose effective capabilities
    lack CAP_DAC_OVERRIDE and CAP_DAC_READ_SEARCH, so the thread is held to
    every file's mode whoever the process runs as; an ordinary user holds
    neither, so for it the drop changes nothing. capset(2) with pid 0 changes
    only the calling thread, and the thread ends when fn returns, so nothing
    else ever runs on it without the capabilities. Whatever fn raises is
    raised here.

    Root reads a file whatever its mode, and only Linux lets one thread of a
    process give that up, so elsewhere a run as root is refused rather than
    passed.
    """
    if not sys.platform.startswith("linux"):
        if os.geteuid() == 0:
            pytest.fail(
                f"this test cannot mean anything as root on {sys.platform}: "
                "root reads a file whatever its mode; run the suite as an "
                "ordinary user"
            )
        return fn()

    outcome = {}

    def run():
        try:
            _drop_file_mode_override_on_this_thread()
        except OSError as e:
            outcome["setup"] = e
            return
        try:
            outcome["value"] = fn()
        except BaseException as e:  # handed to the caller as raised
            outcome["raised"] = e

    thread = threading.Thread(target=run, name="file-modes-enforced")
    thread.start()
    thread.join()
    if "setup" in outcome:
        pytest.fail(
            "file modes could not be enforced on a thread of this test: "
            f"{outcome['setup']}"
        )
    if "raised" in outcome:
        raise outcome["raised"]
    return outcome["value"]
