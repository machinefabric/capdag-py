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

import os
import shutil
import sys
from pathlib import Path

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
