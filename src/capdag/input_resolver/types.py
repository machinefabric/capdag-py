"""Core types for input resolution."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional

from capdag.urn.media_urn import MediaUrn


class InputResolverError(Exception):
    """Base exception for input resolution failures."""


class NotFoundError(InputResolverError):
    def __init__(self, path: Path):
        self.path = Path(path)
        super().__init__(f"Path not found: {self.path}")


class PermissionDeniedError(InputResolverError):
    def __init__(self, path: Path):
        self.path = Path(path)
        super().__init__(f"Permission denied: {self.path}")


class InvalidGlobError(InputResolverError):
    def __init__(self, pattern: str, reason: str):
        self.pattern = pattern
        self.reason = reason
        super().__init__(f"Invalid glob pattern '{pattern}': {reason}")


class IoError(InputResolverError):
    def __init__(self, path: Path, error: Exception):
        self.path = Path(path)
        self.error = error
        super().__init__(f"IO error at {self.path}: {error}")


class EmptyInputError(InputResolverError):
    def __init__(self):
        super().__init__("No input paths provided")


class NoFilesResolvedError(InputResolverError):
    def __init__(self):
        super().__init__("No files found after resolving all inputs")


class InspectionFailedError(InputResolverError):
    def __init__(self, path: Path, reason: str):
        self.path = Path(path)
        self.reason = reason
        super().__init__(f"Inspection failed for {self.path}: {reason}")


@dataclass(frozen=True)
class InspectionFailure:
    """A cartridge asked what a file is that failed: its id, and why."""

    cartridge: str
    reason: str


class NotInspectedError(InputResolverError):
    """The file could not be inspected: a cartridge owning one of its
    candidates was asked what it is and failed, so nothing was decided.
    ``failures`` are each one, in the order the cartridges were asked."""

    def __init__(self, path: Path, failures: List[InspectionFailure]):
        self.path = Path(path)
        self.failures = list(failures)
        said = f"{self.path} could not be inspected"
        for i, failure in enumerate(self.failures):
            joint = ":" if i == 0 else ";"
            said += f"{joint} the cartridge '{failure.cartridge}' failed: {failure.reason}"
        super().__init__(said)


class SymlinkCycleError(InputResolverError):
    def __init__(self, path: Path):
        self.path = Path(path)
        super().__init__(f"Symlink cycle detected at: {self.path}")


class NoExtensionError(InputResolverError):
    """The file has no extension to tell its type from."""

    def __init__(self, path: Path):
        self.path = Path(path)
        super().__init__(f"{self.path} has no extension to tell its type from")


class UnknownExtensionError(InputResolverError):
    """The fabric declares no file media type for the file's extension."""

    def __init__(self, path: Path, extension: str):
        self.path = Path(path)
        self.extension = extension
        super().__init__(
            f"the fabric declares no file type for the extension .{extension} of {self.path}"
        )


class FabricUnavailableError(InputResolverError):
    """The fabric's file media types could not be loaded."""

    def __init__(self, path: Path, reason: str):
        self.path = Path(path)
        self.reason = reason
        super().__init__(f"the type of {self.path} cannot be told: {reason}")


class TwoKindsError(InputResolverError):
    """Two of the file's standing candidates are kinds no file is at once:
    nothing in its bytes proves either, or its bytes prove both."""

    def __init__(self, path: Path, first: str, second: str, proven: bool):
        self.path = Path(path)
        self.first = first
        self.second = second
        self.proven = proven
        why = "its bytes prove both" if proven else "nothing in its bytes proves either"
        super().__init__(f"{self.path} could be '{first}' or '{second}': {why}, and no file is both")


class NamesNoSourceError(InputResolverError):
    """A file known only by its extension is the join of the extension's
    kinds, and this join has a shape that is no file type, so no plan begins
    on it: the extension names no source."""

    def __init__(self, extension: str, kinds: "list[MediaUrn]", join: MediaUrn):
        self.extension = extension
        self.kinds = list(kinds)
        self.join = join
        named = [f"'{kind}'" for kind in self.kinds]
        if len(named) == 1:
            listed = named[0]
        else:
            listed = f"one of {', '.join(named[:-1])} and {named[-1]}"
        super().__init__(
            f"a .{extension} file names no source: by its extension alone it is {listed}, "
            f"whose join '{join}' has a shape that is no file type"
        )


@dataclass(frozen=True)
class InputItem:
    kind: str
    value: Path | str

    @staticmethod
    def file(path: Path | str) -> "InputItem":
        return InputItem("file", Path(path))

    @staticmethod
    def directory(path: Path | str) -> "InputItem":
        return InputItem("directory", Path(path))

    @staticmethod
    def glob(pattern: str) -> "InputItem":
        return InputItem("glob", pattern)

    @staticmethod
    def from_string(value: str) -> "InputItem":
        if any(ch in value for ch in "*?["):
            return InputItem.glob(value)
        path = Path(value)
        if path.is_dir():
            return InputItem.directory(path)
        return InputItem.file(path)


class ContentStructure:
    SCALAR_OPAQUE = "scalar/opaque"
    SCALAR_RECORD = "scalar/record"
    LIST_OPAQUE = "list/opaque"
    LIST_RECORD = "list/record"

    @staticmethod
    def is_list(value: str) -> bool:
        return value in (ContentStructure.LIST_OPAQUE, ContentStructure.LIST_RECORD)

    @staticmethod
    def is_record(value: str) -> bool:
        return value in (ContentStructure.SCALAR_RECORD, ContentStructure.LIST_RECORD)


@dataclass
class ResolvedFile:
    path: Path
    media_urn: str
    size_bytes: int
    content_structure: str


@dataclass
class ResolvedInputSet:
    files: list[ResolvedFile]
    is_sequence: bool
    common_media: Optional[str]

    @classmethod
    def new(cls, files: list[ResolvedFile]) -> "ResolvedInputSet":
        is_sequence = len(files) > 1
        common_media: Optional[str] = None
        if files:
            first = MediaUrn.from_string(files[0].media_urn)
            if all(first.is_equivalent(MediaUrn.from_string(f.media_urn)) for f in files[1:]):
                common_media = files[0].media_urn
        return cls(files=files, is_sequence=is_sequence, common_media=common_media)

    def is_homogeneous(self) -> bool:
        """Returns True if all files share the same (equivalent) media URN."""
        return self.common_media is not None
