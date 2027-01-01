"""How a cartridge entry is started.

A scaffolded Python cartridge is ``cartridge.py``, and on Unix its shebang
makes it directly executable. Windows has no shebang: ``CreateProcess`` — and
so every language's ``exec`` — refuses the file outright with

.. code-block:: text

    %1 is not a valid Win32 application

so ``capdag dev install`` could not read a Python project's manifest, and no
scaffolded Python cartridge could be launched on the platform at all. Naming
the interpreter is what the shebang was doing; doing it here does it on both.

One module, because starting a cartridge happens in three places — reading a
manifest, probing its caps, hosting it — and each of them built its own
argument list. All three were wrong in the same way at once, which is what
having three of them buys.
"""

from __future__ import annotations

import ctypes
import errno
import functools
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

#: How an entry that is a SCRIPT is run, by extension.
#:
#: Keyed on the extension rather than on the language, because the callers that
#: need it have a PATH and not a language: ``project_entry`` finds an entry by
#: looking, and what it finds is a filename.
INTERPRETERS = {".py": "python3", ".js": "node"}


def executable_suffix() -> str:
    """What a COMPILED entry is called on this platform.

    A scaffolded Rust cartridge declares ``target/release/<name>`` and Cargo
    writes ``target/release/<name>.exe``. Looking for the declared spelling
    found nothing on Windows, so a project that had built perfectly reported
    that it had no entry.
    """
    return ".exe" if os.name == "nt" else ""


def script_interpreter(entry: str | Path) -> str | None:
    """The interpreter a SCRIPT entry's extension names (``python3`` for a
    ``.py``), or ``None`` for an entry that is a program itself."""
    return INTERPRETERS.get(Path(entry).suffix.lower())


def launcher(entry: str | Path, interpreter: str | Path | None) -> list[str]:
    """The command that runs ``entry``, without the entry's own arguments.

    A compiled entry runs itself, so the command is one word. A script entry
    runs under ``interpreter`` when one is given: the absolute path its install
    recorded (``CartridgeJson.interpreter``), which is how a Python cartridge
    whose runtime is in its project's venv runs from any shell and under any
    host. With none, it runs under the interpreter its extension names, found
    on PATH.
    """
    entry = Path(entry)
    named = script_interpreter(entry)
    if named is None:
        return [str(entry)]
    if interpreter is not None:
        return [str(interpreter), str(entry)]
    if os.name == "nt" and named == "python3":
        # `python3` is the name everywhere except a Windows install, which
        # ships `python.exe` and no `python3.exe`. This interpreter is the last
        # answer rather than the first: a cartridge is a separate process on
        # purpose, and reaching for `sys.executable` first would host every
        # Python cartridge inside whatever happened to be running capdag.
        for candidate in ("python3", "python"):
            if shutil.which(candidate):
                return [candidate, str(entry)]
        return [sys.executable, str(entry)]
    return [named, str(entry)]


def path_interpreter(entry: str | Path) -> Path | None:
    """The absolute path of the interpreter a script entry runs under when its
    install recorded none, as PATH resolves it. ``None`` for a compiled entry,
    and for a script whose interpreter no PATH directory holds."""
    argv = launcher(entry, None)
    if len(argv) == 1:
        return None
    found = shutil.which(argv[0])
    return Path(found).absolute() if found else None


def command(entry: str | Path, interpreter: str | Path | None, *arguments: str) -> list[str]:
    """The full argument list that runs a cartridge entry, under the
    interpreter its install recorded when it is a script (see
    :func:`launcher`)."""
    return [*launcher(entry, interpreter), *arguments]


#: The variable a host names its own process id in, for each cartridge it
#: starts. The cartridge's runtime watches that process and, when it ends,
#: stops as it does when its stdin closes (docs 13.1). A cartridge run from a
#: command line, with no host, has no such variable and watches nothing.
HOST_PID_ENV = "CAPDAG_HOST_PID"


def spawn(argv: list[str], env: dict, **popen_args) -> subprocess.Popen:
    """Start a cartridge from ``argv`` (one :func:`command` made) so that a
    terminal's signals reach only its host and it does not outlive its host.

    - It runs in a process group of its own (on Windows, with
      ``CREATE_NEW_PROCESS_GROUP``): a terminal's Ctrl-C, Ctrl-\\ and hangup go
      to the terminal's foreground group, which is its host's. The host turns
      a Ctrl-C into the run's stop, which reaches the cartridge through the
      protocol. Its stdio are pipes to the host, never the terminal.
    - It is told this process's id in :data:`HOST_PID_ENV`, which its runtime
      watches. No parent-death signal is set on Linux: that needs code run
      between fork and exec, which is not safe in a threaded process.
    - On Windows it is put in one job object this process holds, made to end
      every process in it when its last handle closes: when this process
      ends, however it ends, Windows ends the cartridge. Nested in it is a job
      object of the cartridge's own, which :func:`end` closes: what the cartridge
      left running ends with it. The process is made suspended, and begins only once
      it is in both: what it starts as its first act is in them too.
    """
    env = {**env, HOST_PID_ENV: str(os.getpid())}
    group = own_group()
    if os.name == "nt":
        group["creationflags"] |= _CREATE_SUSPENDED
    proc = subprocess.Popen(argv, env=env, **group, **popen_args)
    if os.name != "nt":
        with _GROUPS_LOCK:
            _OWN_GROUPS.add(proc.pid)
    if os.name == "nt":
        try:
            _assign_to_jobs(proc)
            _resume(proc)
        except OSError:
            end_group(proc)
            proc.kill()
            proc.wait()
            raise
    return proc


def end(proc: subprocess.Popen) -> None:
    """End a cartridge's process at once, one :func:`spawn` started, and with it
    every process it left in its group: one of those may hold its output or its
    stderr open, and would outlive it. One that has left the group goes on, so
    nothing waits for an end of a pipe without a limit. On Windows its own job object
    takes the place of the group, and nothing leaves it."""
    end_group(proc)
    proc.kill()


def collect(proc: subprocess.Popen, limit: float) -> int:
    """Wait for a cartridge's process to exit by itself, end what it left, and collect
    it: its exit code, as ``subprocess`` says it. ``subprocess.TimeoutExpired`` when it
    runs after ``limit`` seconds still. What it left in its group is ended before it is
    collected: until then no other process, and no other group, can have its id."""
    if os.name == "nt":
        # Its id is its own as long as ``proc`` has it open.
        returncode = proc.wait(timeout=limit)
        end_group(proc)
        return returncode
    until, pause = time.monotonic() + limit, 0.0005
    while proc.returncode is None and not _has_exited(proc.pid):
        left = until - time.monotonic()
        if left <= 0:
            raise subprocess.TimeoutExpired(proc.args, limit)
        pause = min(2 * pause, left, 0.05)
        time.sleep(pause)
    end_group(proc)
    return proc.wait()


def _has_exited(pid: int) -> bool:
    """Whether a process this one started has exited. It is left to be collected.
    ``os.waitid`` is not there on macOS before Python 3.13: the system's is."""
    by_pid, wnohang, wexited, wnowait = 1, 1, 4, 0x20 if sys.platform == "darwin" else 0x01000000
    # A siginfo_t, of 128 bytes at most: its signal, an errno, and how it ended.
    said = (ctypes.c_int * 32)()
    if _libc().waitid(by_pid, ctypes.c_uint(pid), said, wnohang | wexited | wnowait) != 0:
        number = ctypes.get_errno()
        if number == errno.EINTR:
            return False
        raise OSError(number, os.strerror(number))
    # CLD_EXITED, CLD_KILLED, CLD_DUMPED. macOS says so of one that is stopped, too.
    return said[0] != 0 and said[2] in (1, 2, 3)


@functools.lru_cache(maxsize=None)
def _libc() -> Any:
    return ctypes.CDLL(None, use_errno=True)


def end_group(proc: subprocess.Popen) -> None:
    """End what is left of the process group that ``proc`` leads, itself included, or,
    on Windows, of its own job object: once, since a second time the id may be
    another's. It is called before ``proc`` is collected."""
    if os.name == "nt":
        with _JOBS_LOCK:
            own = _OWN_JOBS.pop(proc.pid, None)
        if own is not None:
            _kernel32().CloseHandle(own)
    else:
        with _GROUPS_LOCK:
            if proc.pid not in _OWN_GROUPS:
                return
            _OWN_GROUPS.remove(proc.pid)
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass  # None is left; macOS says so of one that is not collected yet.


_GROUPS_LOCK = threading.Lock()
#: The ids of the process groups of the cartridges that are not ended. Each is the id
#: of the process that leads it, and nobody else's as long as that is not collected: it
#: is ended, and leaves this, before.
_OWN_GROUPS: set = set()


def own_group() -> dict:
    """The ``subprocess`` arguments that start a cartridge in a process group
    of its own: ``process_group=0`` on Unix, ``CREATE_NEW_PROCESS_GROUP`` on
    Windows."""
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"process_group": 0}


_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

_CREATE_SUSPENDED = 0x00000004
_TH32CS_SNAPTHREAD = 0x00000004
_THREAD_SUSPEND_RESUME = 0x0002

_JOBS_LOCK = threading.Lock()
#: The job object every cartridge of this process is in: made on first use, and never
#: closed by this process.
_HOST_JOB = None
#: The job object of each cartridge that has not been ended, by its process id. It is
#: nested in the host's, and holds what the cartridge leaves running too.
_OWN_JOBS: dict = {}


def _kernel32():
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    return kernel32


def _new_job():
    """A job object made with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``: when its last
    handle closes, every process in it ends."""
    from ctypes import wintypes

    class _BasicLimits(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64),
            ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class _IoCounters(ctypes.Structure):
        _fields_ = [(name, ctypes.c_uint64) for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
        )]

    class _ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", _BasicLimits),
            ("IoInfo", _IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel32 = _kernel32()
    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        raise OSError(
            "a job object, which ends cartridges with their host, could not be made: "
            f"{ctypes.WinError(ctypes.get_last_error())}"
        )
    limits = _ExtendedLimits()
    limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not kernel32.SetInformationJobObject(
        job, _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION, ctypes.byref(limits), ctypes.sizeof(limits),
    ):
        why = ctypes.WinError(ctypes.get_last_error())
        kernel32.CloseHandle(job)
        raise OSError(f"a job object could not be made to end the cartridges in it: {why}")
    return job


def _assign_to_jobs(proc: subprocess.Popen) -> None:
    """Put ``proc`` in the job object every cartridge of this process is in, and in
    one of its own nested in it."""
    global _HOST_JOB

    kernel32 = _kernel32()
    with _JOBS_LOCK:
        if _HOST_JOB is None:
            _HOST_JOB = _new_job()
        own = _new_job()
        # The host's first: a job object is nested in the one its process is in.
        for job in (_HOST_JOB, own):
            if not kernel32.AssignProcessToJobObject(job, int(proc._handle)):
                why = ctypes.WinError(ctypes.get_last_error())
                kernel32.CloseHandle(own)
                raise OSError(
                    "the cartridge could not be put in a job object, which ends it with its host and what it "
                    f"leaves with it: {why}"
                )
        _OWN_JOBS[proc.pid] = own


def _resume(proc: subprocess.Popen) -> None:
    """Have a process that was made suspended begin. It has one thread, which
    ``subprocess`` does not give out: it is found among the system's."""
    from ctypes import wintypes

    class _ThreadEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ThreadID", wintypes.DWORD),
            ("th32OwnerProcessID", wintypes.DWORD),
            ("tpBasePri", wintypes.LONG),
            ("tpDeltaPri", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
        ]

    def cannot(what: str) -> OSError:
        return OSError(
            f"the cartridge (pid {proc.pid}), made suspended, cannot begin: {what}: "
            f"{ctypes.WinError(ctypes.get_last_error())}"
        )

    kernel32 = _kernel32()
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    for walk in (kernel32.Thread32First, kernel32.Thread32Next):
        walk.restype = wintypes.BOOL
        walk.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ThreadEntry)]
    kernel32.OpenThread.restype = wintypes.HANDLE
    kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.ResumeThread.restype = wintypes.DWORD
    kernel32.ResumeThread.argtypes = [wintypes.HANDLE]

    threads = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPTHREAD, 0)
    if threads == wintypes.HANDLE(-1).value:
        raise cannot("the threads cannot be listed")
    try:
        entry = _ThreadEntry()
        entry.dwSize = ctypes.sizeof(entry)
        found = kernel32.Thread32First(threads, ctypes.byref(entry))
        while found and entry.th32OwnerProcessID != proc.pid:
            found = kernel32.Thread32Next(threads, ctypes.byref(entry))
        if not found:
            raise cannot("it has no thread")
        thread = kernel32.OpenThread(_THREAD_SUSPEND_RESUME, False, entry.th32ThreadID)
        if not thread:
            raise cannot("its thread cannot be opened")
        try:
            if kernel32.ResumeThread(thread) == 0xFFFFFFFF:
                raise cannot("its thread cannot be resumed")
        finally:
            kernel32.CloseHandle(thread)
    finally:
        kernel32.CloseHandle(threads)
