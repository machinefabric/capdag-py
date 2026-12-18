"""The watch a hosted cartridge keeps on its host (docs 13.1, "When the host
goes").

A host names its process id in :data:`HOST_PID_ENV` for every cartridge it
starts (:func:`capdag.bifaci.launch.spawn`). The cartridge's runtime watches
that process and, when it ends, stops as it does when its stdin closes. That
is what ends a cartridge whose host was killed or crashed without closing its
stdin cleanly.

How the process is watched, by system:

- Linux: a pidfd (``os.pidfd_open``), readable when the process ends;
- macOS and the BSDs: ``kqueue`` with ``KQ_FILTER_PROC``/``KQ_NOTE_EXIT``;
- Windows: ``OpenProcess`` and ``WaitForSingleObject``;
- where the system refuses those (an old kernel, a sandbox), a poll of the
  process every second.

A cartridge started from a command line has no host and no variable, and
watches nothing. (mirrors the reference's ``bifaci::host_watch``)
"""

from __future__ import annotations

import os
import select
import sys
import threading
import time
from typing import Callable, Optional

from capdag.bifaci.launch import HOST_PID_ENV

#: How often the fallback poll asks whether the host is still running.
POLL_INTERVAL = 1.0


def host_pid_from_env() -> Optional[int]:
    """The host process this cartridge was started by, as
    :data:`HOST_PID_ENV` names it: ``None`` when it names none. Raises
    ``ValueError`` naming the variable when its value is no process id."""
    text = os.environ.get(HOST_PID_ENV)
    if text is None:
        return None
    try:
        pid = int(text)
    except ValueError:
        pid = 0
    if pid <= 0 or str(pid) != text:
        raise ValueError(
            f"{HOST_PID_ENV} must be the host's process id, a positive whole number; it is {text!r}"
        )
    return pid


def watch(pid: int, ended: Callable[[], None]) -> threading.Thread:
    """Call ``ended`` once the process ``pid`` has ended, from a thread of its
    own. A process that has already ended is reported at once."""

    def _watch() -> None:
        if not _wait_natively(pid):
            _poll_until_gone(pid)
        ended()

    thread = threading.Thread(target=_watch, name="capdag-host-watch", daemon=True)
    thread.start()
    return thread


def _wait_natively(pid: int) -> bool:
    """Block until ``pid`` has ended; False when the system offers no way to
    wait on it here."""
    if sys.platform.startswith("linux"):
        return _wait_pidfd(pid)
    if hasattr(select, "kqueue"):
        return _wait_kqueue(pid)
    if os.name == "nt":
        return _wait_windows(pid)
    return False


def _wait_pidfd(pid: int) -> bool:
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return True
    except (OSError, AttributeError):
        return False
    try:
        poller = select.poll()
        poller.register(fd, select.POLLIN)
        while not poller.poll():
            pass
        return True
    finally:
        os.close(fd)


def _wait_kqueue(pid: int) -> bool:
    try:
        queue = select.kqueue()
    except OSError:
        return False
    try:
        change = select.kevent(
            pid,
            filter=select.KQ_FILTER_PROC,
            flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
            fflags=select.KQ_NOTE_EXIT,
        )
        try:
            queue.control([change], 1, None)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        return True
    finally:
        queue.close()


_SYNCHRONIZE = 0x00100000
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_INFINITE = 0xFFFFFFFF
_WAIT_OBJECT_0 = 0
_ERROR_INVALID_PARAMETER = 87
_ERROR_ACCESS_DENIED = 5
_STILL_ACTIVE = 259


def _kernel32():
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    return kernel32


def _wait_windows(pid: int) -> bool:
    import ctypes

    kernel32 = _kernel32()
    process = kernel32.OpenProcess(_SYNCHRONIZE, False, pid)
    if not process:
        # No process has this id: it has ended.
        return ctypes.get_last_error() == _ERROR_INVALID_PARAMETER
    try:
        return kernel32.WaitForSingleObject(process, _INFINITE) == _WAIT_OBJECT_0
    finally:
        kernel32.CloseHandle(process)


def _poll_until_gone(pid: int) -> None:
    while _process_exists(pid):
        time.sleep(POLL_INTERVAL)


def _process_exists(pid: int) -> bool:
    if os.name == "nt":
        # Never os.kill here: on Windows it ends the process.
        import ctypes
        from ctypes import wintypes

        kernel32 = _kernel32()
        process = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not process:
            return ctypes.get_last_error() == _ERROR_ACCESS_DENIED
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(process, ctypes.byref(code)):
                return True
            return code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(process)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # It exists, and this process may not signal it.
        return True
    return True
