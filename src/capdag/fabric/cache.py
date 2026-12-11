"""Where a fabric registry's definitions are kept on disk, and how an entry is
written and read there.

The cache is shared: every capdag process on a machine that reads the same
fabric reads and writes the same folder, and they run at once (a test run
starts many builds within milliseconds of each other). Two rules follow.

- **One folder per fabric manifest version.** A registry pinned at manifest
  ``N`` keeps everything under ``<registry folder>/v<N>/``::

      <os cache>/capdag/<charter slug>/        the registry's folder; its charter
        v<N>/manifest.json                     manifest N, as the registry served it
        v<N>/media_index.json                  which of manifest N's media are file types and which
                                               live feeds, worked out once from manifest.json (and
                                               its hash)
        v<N>/caps/<sha256 of URN>/<defver>.json
        v<N>/media/<sha256 of URN>/<defver>.json
        v<N>/aliases/<sha256 of name>/<defver>.json
        v<N>/dims/<sha256 of name>/<defver>.json

  capdag releases built against different manifests can be installed side by
  side; each reads and writes only its own ``v<N>``, so none ever reads a
  definition another wrote under other rules.

- **An entry is replaced whole.** It is written to a temporary file in the
  folder it belongs in and renamed over the entry in one step, so a reader
  finds the old entry or the new one, never part of one and never none. On
  Unix the rename is ``rename(2)`` (``os.replace``). On Windows it is a rename
  with POSIX semantics (``SetFileInformationByHandle`` with
  ``FileRenameInfoEx`` and ``FILE_RENAME_FLAG_POSIX_SEMANTICS |
  FILE_RENAME_FLAG_REPLACE_IF_EXISTS``), which hands the name to the new file
  at once; ``os.replace`` there is ``MoveFileExW``, which deletes the old file
  and then renames, so a reader opening the entry meanwhile is refused with
  "Access is denied" or finds no entry. A file system with no POSIX rename
  (FAT, some network shares) is refused with an error naming the file. A
  temporary file is named ``.<entry>.<pid>-<n>.tmp``; one a killed writer
  left behind is never read, and ``capdag cache clear`` removes it.

An entry that is there and cannot be read, or does not parse, or is not the
definition its path names, is corrupt: it is an error naming the file, never
treated as missing.

Before this layout, every manifest version shared the registry's folder
(``<charter slug>/{caps,media,aliases,dims,manifests}``). This library neither
reads nor writes those folders: capdag releases from before it still do.
``capdag cache clear`` removes them.
"""

import hashlib
import itertools
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, TypeVar

#: The folders a manifest version's definitions live in, one per kind.
KIND_FOLDERS = ("caps", "media", "aliases", "dims")

#: The file a manifest version's manifest is kept in, in its folder.
MANIFEST_FILE = "manifest.json"

#: The file a manifest version's media index is kept in, in its folder: which
#: of its manifest's media definitions carry the ``ext=`` tag and which the
#: ``live`` marker, with the hash of the manifest file they were worked out from.
MEDIA_INDEX_FILE = "media_index.json"

#: The file a manifest version's ends-on answers are kept in, in its folder:
#: for each graph node asked about, what the proved ``endsOn`` answers against
#: the media its manifest publishes, with the hash of the manifest file they
#: were worked out from.
ENDS_ON_FILE = "ends_on.json"

#: The folders the shared layout before this one kept in a registry's folder.
#: Nothing reads them; clearing the cache removes them.
LEGACY_FOLDERS = ("caps", "media", "aliases", "dims", "manifests")

T = TypeVar("T")


def _cache_error(message: str) -> Exception:
    # The registry module defines the error and imports this one, so the
    # error class is looked up when it is raised.
    from capdag.fabric.registry import CacheError

    return CacheError(message)


def version_dir(registry_dir: Path, manifest_version: int) -> Path:
    """The folder manifest ``manifest_version`` of a registry keeps its cache
    in."""
    return registry_dir / f"v{manifest_version}"


def key_hash(key: str) -> str:
    """The hash a definition is filed under, in the cache as in the
    registry."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def entry_path(version_folder: Path, kind: str, key: str, defver: int) -> Path:
    """The file the definition ``key`` (a normalized URN, or an alias or dim
    name) of ``kind`` at ``defver`` is kept in, under a manifest version's
    folder."""
    return _hashed_entry_path(version_folder / kind, key_hash(key), defver)


def _hashed_entry_path(kind_folder: Path, hash_: str, defver: int) -> Path:
    """The file of the entry filed under ``hash_`` at ``defver``, in a kind's
    folder."""
    return kind_folder / hash_ / f"{defver}.json"


class HeldEntries:
    """The entries of one kind a manifest version's folder holds, from one
    listing of the kind's folder: the hash folders in it, each an entry's
    :func:`key_hash`. A manifest pins far more definitions than a cache holds,
    so a reader asks this before opening an entry instead of trying a file for
    every pin."""

    def __init__(self, version_folder: Path, kind: str):
        """List the ``kind`` folder of ``version_folder``. A folder that is
        not there holds nothing; one that cannot be listed is an error naming
        it."""
        self._kind_folder = version_folder / kind
        try:
            self._hashes = frozenset(os.listdir(self._kind_folder))
        except FileNotFoundError:
            self._hashes = frozenset()
        except OSError as e:
            raise _cache_error(f"the cache folder {self._kind_folder} cannot be listed: {e}") from e

    def entry_path(self, key: str, defver: int) -> Optional[Path]:
        """The file the definition ``key`` at ``defver`` is kept in
        (:func:`entry_path`), when the folder holds an entry for ``key``."""
        hash_ = key_hash(key)
        if hash_ not in self._hashes:
            return None
        return _hashed_entry_path(self._kind_folder, hash_, defver)


# Tells apart the temporary files one process writes at once.
_temporary_files = itertools.count()
_temporary_files_lock = threading.Lock()


def _next_temporary() -> int:
    with _temporary_files_lock:
        return next(_temporary_files)


def write_atomically(path: Path, data: bytes) -> None:
    """Put ``data`` at ``path`` whole: written to a temporary file beside it,
    then renamed over it. A reader opening ``path`` meanwhile reads what was
    there before, or ``data``, never part of them. The folder is made when
    missing."""
    folder = path.parent
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        raise _cache_error(f"failed to create the cache folder {folder}: {e}") from e
    temporary = folder / f".{path.name}.{os.getpid()}-{_next_temporary()}.tmp"
    try:
        with open(temporary, "wb") as f:
            f.write(data)
    except OSError as e:
        temporary.unlink(missing_ok=True)
        raise _cache_error(f"failed to write the cache file {temporary}: {e}") from e
    try:
        _rename_over(temporary, path)
    except OSError as e:
        temporary.unlink(missing_ok=True)
        raise _cache_error(f"failed to put the cache file {path} in place: {e}") from e


# How many times a refused rename is asked again, and how long apart: half a
# second in all, far longer than any reader holds an entry.
_RENAME_ATTEMPTS = 50
_RENAME_PAUSE = 0.01


def _rename_over(source: Path, target: Path) -> None:
    """Rename ``source`` over ``target``, replacing it in one step
    (:func:`_replace`).

    On Windows the rename is refused while a reader that does not share the
    entry for deletion has it open (Python's ``open`` does not); that is a
    peer reading the same definition, so the rename is asked again for a
    short bound, after which the refusal is raised as it stands."""
    attempts = 0
    while True:
        try:
            _replace(source, target)
            return
        except OSError as e:
            if not _held_by_another(e) or attempts >= _RENAME_ATTEMPTS:
                raise
            attempts += 1
            time.sleep(_RENAME_PAUSE)


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _CreateFileW = _kernel32.CreateFileW
    _CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _CreateFileW.restype = wintypes.HANDLE
    _SetFileInformationByHandle = _kernel32.SetFileInformationByHandle
    _SetFileInformationByHandle.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD]
    _SetFileInformationByHandle.restype = wintypes.BOOL
    _CloseHandle = _kernel32.CloseHandle
    _CloseHandle.argtypes = [wintypes.HANDLE]
    _CloseHandle.restype = wintypes.BOOL

    _INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
    _DELETE = 0x00010000
    _FILE_SHARE_ALL = 0x1 | 0x2 | 0x4  # FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE
    _OPEN_EXISTING = 3
    _FILE_RENAME_INFO_EX = 22  # FILE_INFO_BY_HANDLE_CLASS FileRenameInfoEx
    _RENAME_REPLACE_IF_EXISTS = 0x1
    _RENAME_POSIX_SEMANTICS = 0x2
    _ERROR_ACCESS_DENIED = 5
    _ERROR_SHARING_VIOLATION = 32
    _ERROR_NOT_SUPPORTED = 50
    _ERROR_INVALID_PARAMETER = 87

    class _FileRenameInfo(ctypes.Structure):
        """FILE_RENAME_INFO up to its name: the flags (a union with
        ReplaceIfExists), the root directory, and the name's length in bytes;
        the name follows at ``FileName``."""

        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("RootDirectory", wintypes.HANDLE),
            ("FileNameLength", wintypes.DWORD),
            ("FileName", wintypes.WCHAR * 1),
        ]

    def _replace(source: Path, target: Path) -> None:
        """Rename ``source`` over ``target`` in one step: a rename with POSIX
        semantics on a handle to ``source``, which passes the name ``target``
        from the file it names to ``source`` at once, while other handles to
        the replaced file go on reading it."""
        handle = _CreateFileW(str(source), _DELETE, _FILE_SHARE_ALL, None, _OPEN_EXISTING, 0, None)
        if handle == _INVALID_HANDLE_VALUE:
            error = ctypes.get_last_error()
            raise ctypes.WinError(error, f"{ctypes.FormatError(error)}: {source}")
        try:
            name = str(target.absolute()).encode("utf-16-le")
            name_at = _FileRenameInfo.FileName.offset
            # The name is followed by a terminating NUL the buffer's zeroes give.
            size = name_at + len(name) + 2
            buffer = ctypes.create_string_buffer(size)
            info = _FileRenameInfo.from_buffer(buffer)
            info.Flags = _RENAME_REPLACE_IF_EXISTS | _RENAME_POSIX_SEMANTICS
            info.FileNameLength = len(name)
            ctypes.memmove(ctypes.addressof(buffer) + name_at, name, len(name))
            if _SetFileInformationByHandle(handle, _FILE_RENAME_INFO_EX, ctypes.addressof(buffer), size):
                return
            error = ctypes.get_last_error()
        finally:
            _CloseHandle(handle)
        if error in (_ERROR_INVALID_PARAMETER, _ERROR_NOT_SUPPORTED):
            raise OSError(
                f"the file system holding {target} cannot replace a file in one step "
                f"(it has no POSIX rename): keep the capdag cache on NTFS ({ctypes.FormatError(error)})"
            )
        raise ctypes.WinError(error, f"{ctypes.FormatError(error)}: {target}")

    def _held_by_another(error: OSError) -> bool:
        """Whether a refused rename is another program holding the entry open
        without sharing it for deletion: "Access is denied" or a sharing
        violation."""
        return getattr(error, "winerror", None) in (_ERROR_ACCESS_DENIED, _ERROR_SHARING_VIOLATION)

else:

    def _replace(source: Path, target: Path) -> None:
        """Rename ``source`` over ``target`` in one step: ``rename(2)``."""
        os.replace(source, target)

    def _held_by_another(error: OSError) -> bool:
        """Never on Unix, where nothing that has a file open holds up its
        replacement."""
        return False


def store_entry(path: Path, entry: Dict[str, Any], what: str) -> None:
    """Serialize ``entry`` (an entry's ``to_dict()``) and put it at ``path``
    whole (:func:`write_atomically`). ``what`` names the kind of entry in the
    error."""
    try:
        data = json.dumps(entry, indent=2).encode("utf-8")
    except (TypeError, ValueError) as e:
        raise _cache_error(f"failed to serialize the {what} cache entry: {e}") from e
    write_atomically(path, data)


def read_entry(path: Path, what: str, parse: Callable[[Any], T]) -> Optional[T]:
    """The entry at ``path``: ``None`` when there is none, ``parse`` of its
    JSON when it parses, and an error naming the file when it is there and
    cannot be read or does not parse. ``what`` names the kind of entry in the
    error."""
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError as e:
        raise _cache_error(f"the cached {what} {path} cannot be read: {e}") from e
    try:
        return parse(json.loads(data))
    # Whatever the parser refuses — not JSON, a field missing or of the wrong
    # type, a URN that does not parse — the file is not an entry.
    except Exception as e:
        raise corrupt(path, what, f"{type(e).__name__}: {e}") from e


def corrupt(path: Path, what: str, detail: str) -> Exception:
    """The error for a cache entry that is there and is not what its path
    says."""
    return _cache_error(
        f"the cached {what} {path} is corrupt: {detail}; "
        f"remove the file, or run `capdag cache clear`"
    )
