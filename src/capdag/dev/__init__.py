"""Cartridge-development support for the capdag CLI.

This package backs three developer commands and the local-manifest run path:

- :func:`scaffold_cartridge` — ``capdag dev new <path> --lang <language>``: write a
  fresh, runnable cartridge project (one custom cap, one Op that peer-calls a
  model, one manifest) into a new directory, in any language the vendored
  canonical stubs cover. The stubs are the SAME bytes in every capdag
  implementation (see :mod:`capdag.dev.stubs_generated`), so the project you get
  does not depend on which capdag binary you ran.
- :func:`stage_dev_cartridge` — ``capdag dev install <project-dir>``: read the
  project's manifest, then copy it under the per-user cartridge root's reserved
  ``dev`` slug so the capdag host discovers it. Re-running overwrites the same
  version directory — the update step of the edit/reinstall loop.
- :func:`check_media_published` — every media type a dev cap names is the
  fabric's: ``capdag dev install`` refuses a project whose caps name a type the
  host's fabric manifest publishes no definition of.
- :func:`find_dev_cap_by_alias` + :func:`check_no_fabric_conflict` — the
  local-manifest run path: when ``capdag run <alias>`` names a cap the fabric does
  NOT define, a locally installed dev cartridge's OWN manifest answers it, as
  long as the cap does not conflict with the fabric. A dev cap never needs to be
  published to be developed and run locally.

The on-disk layout mirrors every other host exactly:
``{user_cartridge_dir}/dev/v{registry_version}/{channel}/{name}/{version}/``

Mirrors the reference implementation in ``capdag/src/dev.rs``.
"""

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from capdag.bifaci.cartridge_json import (
    CartridgeInstallSource,
    CartridgeJson,
    install_timestamp_now,
    read_cartridge_json_from_dir,
)
from capdag.bifaci import launch
from capdag.bifaci.charter import DEV_SLUG, RegistryFolder
from capdag.bifaci.manifest import CapManifest, ManifestLoadError
from capdag.cap.definition import Cap
from capdag.fabric.registry import FabricRegistry, FabricRegistryError
from capdag.urn.cap_urn import CapUrn

from .stubs_generated import (
    STUB_CONTRACT_VERSION,
    STUB_LANGUAGES,
    STUB_PLACEHOLDER,
    StubFile,
    StubLanguage,
)

__all__ = [
    "DevError",
    "InvalidNameError",
    "AlreadyExistsError",
    "NoEntryError",
    "AmbiguousEntryError",
    "NotDevError",
    "FabricConflictError",
    "UnpublishedMediaError",
    "MediaUncheckedError",
    "VenvWithoutInterpreterError",
    "NoInterpreterError",
    "PROJECT_VENV",
    "STUB_CONTRACT_VERSION",
    "STUB_LANGUAGES",
    "STUB_PLACEHOLDER",
    "StubFile",
    "StubLanguage",
    "languages",
    "language",
    "entry_file",
    "entry_for",
    "valid_cartridge_name",
    "scaffold_cartridge",
    "project_entry",
    "project_interpreter",
    "stub_setup",
    "read_entry_manifest",
    "dev_version_dir",
    "stage_dev_cartridge",
    "find_dev_cap_by_alias",
    "check_no_fabric_conflict",
    "check_media_published",
]


# ---------------------------------------------------------------------------
# Errors — each names the file, entry or conflicting alias so a developer can
# act on it without reproducing the failure.
# ---------------------------------------------------------------------------


class DevError(Exception):
    """Base for every cartridge-development failure."""


class InvalidNameError(DevError):
    """A project name that is not path-safe."""

    def __init__(self, name: str):
        super().__init__(
            f"invalid cartridge name {name!r}: use a lowercase, path-safe name matching "
            "[a-z0-9] with '-' or '_' separators (e.g. sentiment-tagger)"
        )
        self.name = name


class AlreadyExistsError(DevError):
    """A scaffold target that already exists. Scaffolding never overwrites."""

    def __init__(self, path: Path):
        super().__init__(f"'{path}' already exists — pick a new name or remove it first")
        self.path = path


class NoEntryError(DevError):
    """A project with no cartridge entry for any known language."""

    def __init__(self, project: Path):
        super().__init__(
            f"no cartridge entry found in '{project}'. Looked for "
            f"{_entry_candidates_description(project)}. A compiled cartridge must be BUILT "
            "before it is installed — the host launches the binary, not the sources. "
            "Create the project with `capdag dev new`."
        )
        self.project = project


class VenvWithoutInterpreterError(DevError):
    """A project venv with no interpreter in it."""

    def __init__(self, venv: Path, interpreter: Path):
        super().__init__(
            f"the project's venv '{venv}' has no interpreter at '{interpreter}': make it "
            f"again with `{_venv_creation_command()}`"
        )
        self.venv = venv
        self.interpreter = interpreter


class NoInterpreterError(DevError):
    """A script entry in a project with no venv, whose interpreter no PATH
    directory holds."""

    def __init__(self, entry: Path, interpreter: str):
        super().__init__(
            f"the cartridge entry '{entry}' is run by {interpreter}, and the project has no "
            f"venv ({PROJECT_VENV}) and no PATH directory holds {interpreter}: make the venv "
            f"with `{_venv_creation_command()}` and install capdag in it"
        )
        self.entry = entry
        self.interpreter = interpreter


class AmbiguousEntryError(DevError):
    """A project carrying more than one language's entry."""

    def __init__(self, project: Path, found: List[Path]):
        listed = ", ".join(str(p) for p in found)
        super().__init__(
            f"'{project}' contains more than one cartridge entry ({listed}) — capdag cannot "
            "tell which one to install. A project is ONE cartridge; remove the build outputs "
            "of the language you are not developing."
        )
        self.project = project
        self.found = found


class NotDevError(DevError):
    """A manifest that declares a registry URL, i.e. a published cartridge."""

    def __init__(self, registry_url: str):
        super().__init__(
            f"this project's manifest declares registry_url {registry_url!r}, so it is a "
            "PUBLISHED cartridge, not a dev one. `capdag dev install` stages only dev cartridges "
            "(registry_url null). Publish it through the cartridge registry instead, or set "
            "registry_url to null for local development."
        )
        self.registry_url = registry_url


class FabricConflictError(DevError):
    """A dev cap whose alias already means a different cap upstream."""

    def __init__(self, alias: str, dev_urn: str, fabric_urn: str):
        super().__init__(
            f"the dev cap {dev_urn!r} claims alias {alias!r}, which the fabric already "
            f"resolves to {fabric_urn!r}. Rename the dev cap's alias — a dev cartridge may "
            "not shadow a published cap."
        )
        self.alias = alias
        self.dev_urn = dev_urn
        self.fabric_urn = fabric_urn


class UnpublishedMediaError(DevError):
    """A dev cap naming media the host's fabric publishes no definition of:
    one line for each such shape."""

    def __init__(self, lines: List[str]):
        super().__init__("\n".join(lines))
        self.lines = lines


class MediaUncheckedError(DevError):
    """A dev cap whose media could not be checked against the host's fabric."""

    def __init__(self, cap_urn: str, error: FabricRegistryError):
        super().__init__(
            f"whether the media cap '{cap_urn}' names are published could not be checked: {error}"
        )
        self.cap_urn = cap_urn
        self.error = error


# ---------------------------------------------------------------------------
# The vendored stub contract.
# ---------------------------------------------------------------------------


def languages() -> List[StubLanguage]:
    """Every language ``capdag dev new`` can scaffold, in contract order.

    A mirror that offered a subset would silently make ``capdag dev new --lang rust``
    mean different things depending on which capdag binary you happened to run.
    """
    return STUB_LANGUAGES


def language(selector: str) -> Optional[StubLanguage]:
    """Look a language up by its id (``python``).

    Returns ``None`` for anything else; the caller turns that into an error that
    lists what IS available, which is the only useful thing to say.
    """
    for candidate in STUB_LANGUAGES:
        if candidate.id == selector:
            return candidate
    return None


def _render(template: str, name: str) -> str:
    """Substitute the project name into a stub's text.

    The placeholder appears in file CONTENTS, in destination PATHS, and in the
    entry — a compiled cartridge's binary is named after the project — so one
    function serves all three rather than three call sites each remembering.
    """
    return template.replace(STUB_PLACEHOLDER, name)


def entry_for(lang: StubLanguage, name: str) -> str:
    """The executable the host launches, relative to the project directory."""
    return _render(lang.entry, name)


def entry_file(lang: StubLanguage, name: str) -> str:
    """The same entry, as it is spelled ON DISK for this platform.

    The declaration is one string for every platform, so the platform's part is
    added here: an entry with an extension already has one, and an entry with
    none is a compiled program, which on Windows is ``<name>.exe``.
    """
    entry = entry_for(lang, name)
    return entry if Path(entry).suffix else entry + launch.executable_suffix()


def valid_cartridge_name(name: str) -> bool:
    """Whether a name is safe as a directory, a cap alias and a media-URN
    fragment all at once."""
    if not name:
        return False
    first = name[0]
    if not (first.islower() and first.isascii() and first.isalpha()) and not (
        first.isascii() and first.isdigit()
    ):
        return False
    for ch in name:
        is_lower = ch.isascii() and ch.isalpha() and ch.islower()
        is_digit = ch.isascii() and ch.isdigit()
        if not is_lower and not is_digit and ch not in "-_":
            return False
    return True


# ---------------------------------------------------------------------------
# new — scaffold a project.
# ---------------------------------------------------------------------------


def scaffold_cartridge(name: str, lang: StubLanguage, parent_dir: Path) -> Path:
    """Write a new cartridge project named ``name`` under ``parent_dir``.

    Fails hard if the name is not path-safe or the target already exists — never
    overwrites existing work, and never half-writes: a failure part-way names
    the exact file it could not write.
    """
    if not valid_cartridge_name(name):
        raise InvalidNameError(name)
    parent_dir = Path(parent_dir)
    project_dir = parent_dir / name
    if project_dir.exists():
        raise AlreadyExistsError(project_dir)
    project_dir.mkdir(parents=True)

    for file in lang.files:
        dest = project_dir / _render(file.dest, name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(_render(file.contents, name), encoding="utf-8")
        if file.executable:
            dest.chmod(dest.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return project_dir


# ---------------------------------------------------------------------------
# Entry discovery.
# ---------------------------------------------------------------------------


def _project_name(project_dir: Path) -> str:
    """The name a scaffolded directory carries: its own directory name.

    ``capdag dev new <path>`` creates the directory ``<path>``, its last part the
    name, and every rendered path is seeded from that name, so the directory IS
    the name. Reading it back is how ``capdag dev install`` knows what a compiled
    entry is called without being told. The name is the CANONICAL directory's:
    ``capdag dev new`` tells you to run ``capdag dev install`` in the project's
    own folder, where the path given is ``.``.
    """
    return Path(project_dir).resolve().name


def _entry_candidates_description(project_dir: Path) -> str:
    """Name every entry path that WOULD have been accepted, turning "no entry
    found" into an instruction."""
    name = _project_name(project_dir)
    return ", ".join(f"{entry_file(l, name)} ({l.display})" for l in STUB_LANGUAGES)


def project_entry(project_dir: Path) -> Path:
    """The project's entry, discovered across every scaffoldable language.

    A project is ONE cartridge, so finding two entries is an error rather than a
    silent pick: installing whichever language happened to sort first would be a
    coin flip the developer never sees.

    The entry is returned as an absolute path: from the project's own folder a
    compiled entry is ``./<name>``, which a path join spells as the bare name,
    and a bare name is looked up on PATH rather than run.
    """
    project_dir = Path(project_dir)
    name = _project_name(project_dir)
    absolute = project_dir.absolute()
    found = [
        absolute / entry_file(l, name)
        for l in STUB_LANGUAGES
        if (absolute / entry_file(l, name)).is_file()
    ]
    if len(found) == 1:
        return found[0]
    if not found:
        raise NoEntryError(project_dir)
    raise AmbiguousEntryError(project_dir, found)


#: The folder of a project's own venv: where ``capdag dev new``'s next steps
#: make it, and where ``capdag dev install`` looks for the interpreter that has
#: the cartridge's runtime.
PROJECT_VENV = ".venv"


def _venv_interpreter(venv: Path) -> Path:
    """Where a venv keeps its interpreter on this platform."""
    if os.name == "nt":
        return venv / "Scripts" / "python.exe"
    return venv / "bin" / "python"


def _venv_creation_command() -> str:
    """The command that makes a project's venv on this platform, as
    ``capdag dev new`` prints it."""
    interpreter = "python" if os.name == "nt" else "python3"
    return f"{interpreter} -m venv {PROJECT_VENV}"


def stub_setup(lang: StubLanguage) -> Tuple[str, ...]:
    """The commands a project of ``lang`` runs before its build on this
    platform: what installs the runtime it imports, where the build does not."""
    return tuple(lang.setup_windows if os.name == "nt" else lang.setup_unix)


def project_interpreter(project_dir: Path, entry: Path) -> Optional[Path]:
    """The interpreter a project's ``entry`` runs under, as an absolute path,
    when the entry is a script: the one in the project's venv
    (:data:`PROJECT_VENV`) when it has one, else the one PATH holds. ``None``
    for a compiled entry, which runs itself.

    This is the interpreter that has the cartridge's runtime installed, so
    ``capdag dev install`` reads the manifest with it and records it
    (``CartridgeJson.interpreter``): every host then starts the cartridge under
    it, whatever shell or app starts it. A venv is never activated for this —
    activated, its own ``capdag`` script would come before the reference one on
    PATH.
    """
    named = launch.script_interpreter(entry)
    if named is None:
        return None
    # Not resolved: a venv's interpreter is a link to the base interpreter, and
    # it is the venv's path that makes it the venv's.
    venv = (Path(project_dir) / PROJECT_VENV).absolute()
    if venv.exists():
        interpreter = _venv_interpreter(venv)
        if not interpreter.is_file():
            raise VenvWithoutInterpreterError(venv, interpreter)
        return interpreter
    found = launch.path_interpreter(entry)
    if found is None:
        raise NoInterpreterError(Path(entry), named)
    return found


# ---------------------------------------------------------------------------
# Reading a project's manifest.
# ---------------------------------------------------------------------------


def read_entry_manifest(entry: Path, interpreter: Optional[Path]) -> CapManifest:
    """Run a cartridge entry's ``manifest`` subcommand and parse the printed
    ``CapManifest`` JSON. A script entry runs under ``interpreter`` when one is
    given (:func:`project_interpreter`), the one with its runtime.

    Every cartridge in every language prints the same wire shape, which is what
    lets capdag read a Rust project's manifest from Python without knowing or
    caring which language wrote it.
    """
    entry = Path(entry)
    try:
        # Through the launcher: a scaffolded Python cartridge is a `.py`,
        # and Windows cannot execute one. See `capdag.bifaci.launch`.
        completed = subprocess.run(
            launch.command(entry, interpreter, "manifest"), capture_output=True, check=False
        )
    except OSError as error:
        raise DevError(
            f"could not run the cartridge entry '{entry}' to read its manifest: {error}. "
            "Make sure it is executable and its dependencies are importable."
        ) from error
    if completed.returncode != 0:
        stderr = completed.stderr.decode("utf-8", errors="replace").strip()
        raise DevError(
            f"the cartridge entry '{entry}' exited {completed.returncode} when asked for "
            f"its manifest: {stderr}"
        )
    try:
        return CapManifest.from_advertised(completed.stdout)
    except ManifestLoadError as error:
        if error.unparseable:
            raise DevError(
                f"the cartridge entry '{entry}' printed a manifest capdag cannot parse: "
                f"{error.reason}"
            ) from error
        raise DevError(
            f"the cartridge entry '{entry}' printed a manifest with an invalid cap "
            f"definition: {error.reason}"
        ) from error


# ---------------------------------------------------------------------------
# dev install — stage a project under the `dev` slug.
# ---------------------------------------------------------------------------


def dev_version_dir(
    user_cartridge_dir: Path, registry_version: int, channel: str, name: str, version: str
) -> Path:
    """``dev/v{registry_version}/{channel}/{name}/{version}/`` under the root."""
    return Path(user_cartridge_dir) / DEV_SLUG / f"v{registry_version}" / channel / name / version


#: Project entries the install copy skips.
#:
#: Developer scratch, plus build trees: a compiled cartridge's intermediates are
#: gigabytes of object files and dependency sources the host never reads — only
#: the linked entry matters, and :func:`stage_dev_cartridge` copies that
#: explicitly after the walk.
_IGNORED_PROJECT_ENTRIES = frozenset(
    {
        ".venv",
        "__pycache__",
        ".git",
        ".pytest_cache",
        "cartridge.json",
        "target",
        ".build",
        ".swiftpm",
        "node_modules",
    }
)


def _is_ignored_project_entry(name: str) -> bool:
    return name in _IGNORED_PROJECT_ENTRIES or name.endswith(".pyc")


def _copy_project_tree(src: Path, dst: Path) -> None:
    for entry in sorted(src.iterdir(), key=lambda p: p.name):
        if _is_ignored_project_entry(entry.name):
            continue
        target = dst / entry.name
        if entry.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            _copy_project_tree(entry, target)
        else:
            shutil.copy2(entry, target)


def stage_dev_cartridge(
    project_dir: Path,
    manifest: CapManifest,
    user_cartridge_dir: Path,
    registry_version: int,
    fabric_manifest_version: int,
) -> Path:
    """Copy a project under the ``dev`` slug and write its ``cartridge.json``.

    ``manifest`` must already have been read from the project (via
    :func:`read_entry_manifest`) and is verified here to be a dev cartridge
    (``registry_url`` null); this staging step does not itself re-run the entry.
    """
    if manifest.registry_url is not None:
        raise NotDevError(manifest.registry_url)

    project_dir = Path(project_dir)
    version_dir = dev_version_dir(
        user_cartridge_dir, registry_version, manifest.channel, manifest.name, manifest.version
    )

    # The entry is discovered in the PROJECT, then recorded relative to the
    # install — a compiled cartridge's entry lives under its build directory
    # (target/release/<name>), and the two are the same relative path.
    entry_path = project_entry(project_dir)
    interpreter = project_interpreter(project_dir, entry_path)
    relative_entry = str(entry_path.relative_to(project_dir.absolute()))

    # Update semantics: replace the version directory wholesale so a removed
    # file in the project does not linger in a stale install.
    if version_dir.exists():
        shutil.rmtree(version_dir)
    version_dir.mkdir(parents=True)

    _copy_project_tree(project_dir, version_dir)

    # The entry is copied explicitly because a compiled one lives INSIDE a build
    # tree the walk above deliberately skips. Doing it here rather than
    # exempting the whole tree keeps the install to the sources plus the one
    # binary the host actually launches.
    installed_entry = version_dir / relative_entry
    if not installed_entry.is_file():
        installed_entry.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(entry_path, installed_entry)
    installed_entry.chmod(
        installed_entry.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
    )

    CartridgeJson(
        name=manifest.name,
        version=manifest.version,
        channel=manifest.channel,
        registry_url=None,
        entry=relative_entry,
        installed_at=install_timestamp_now(),
        installed_from=CartridgeInstallSource.DEV,
        fabric_manifest_version=fabric_manifest_version,
        interpreter=str(interpreter) if interpreter is not None else None,
    ).write_to_dir(version_dir)

    return version_dir


# ---------------------------------------------------------------------------
# The local-manifest run path.
# ---------------------------------------------------------------------------


def find_dev_cap_by_alias(
    user_cartridge_dir: Path, registry_version: int, alias: str
) -> Optional[Tuple[Cap, Path]]:
    """Search every installed dev cartridge's own manifest for a cap carrying
    ``alias``, returning ``(cap, version_dir)``.

    Returns ``None`` when no dev cartridge claims the alias — an ordinary
    outcome, not an error: the caller then reports the alias as unknown to both
    the fabric and the dev slug.
    """
    dev_root = Path(user_cartridge_dir) / DEV_SLUG / f"v{registry_version}"
    for version_dir in _walk_version_dirs(dev_root):
        # A version directory with no cartridge.json is not an install — it is a
        # leftover directory. Skipping it is not a fallback: the reader
        # distinguishes "absent" from "unreadable", and only the latter is worth
        # stopping the whole lookup for.
        if not (version_dir / "cartridge.json").is_file():
            continue
        cj = read_cartridge_json_from_dir(version_dir, RegistryFolder())
        manifest = read_entry_manifest(cj.resolve_entry_point(version_dir), cj.interpreter_path())
        for group in manifest.cap_groups:
            for cap in group.caps:
                if alias in cap.get_aliases():
                    return cap, version_dir
    return None


def _walk_version_dirs(dev_root: Path) -> List[Path]:
    """Every ``{channel}/{name}/{version}/`` directory under a dev root.

    A missing root is not an error — no dev cartridge has been installed yet.
    """
    out: List[Path] = []
    for channel in _read_subdirs(dev_root):
        for name in _read_subdirs(channel):
            out.extend(_read_subdirs(name))
    return sorted(out)


def _read_subdirs(directory: Path) -> List[Path]:
    if not directory.is_dir():
        return []
    return sorted(child for child in directory.iterdir() if child.is_dir())


def check_media_published(registry: FabricRegistry, cap: Cap) -> None:
    """Verify a dev cap names only the fabric's types: every shape of every
    media URN it names has a definition in the host's fabric manifest.

    A development cartridge's caps are its own, and the types they name are the
    fabric's; a type a cartridge needs is published in the fabric first.
    Refused with :class:`UnpublishedMediaError` carrying one line for each shape
    the manifest lacks.
    """
    try:
        lines = registry.unpublished_shapes(cap)
    except FabricRegistryError as e:
        raise MediaUncheckedError(cap.urn.to_string(), e) from e
    if lines:
        raise UnpublishedMediaError(lines)


def check_no_fabric_conflict(
    resolve_alias: Callable[[str], Optional[str]], cap: Cap
) -> None:
    """Refuse a dev cap whose alias already means a DIFFERENT cap in the fabric.

    A dev cap providing the same fabric cap (e.g. identity) is not a conflict —
    the comparison is on canonical URNs, not on the alias alone.
    """
    dev_urn = cap.urn.to_string()
    for alias in cap.get_aliases():
        target = resolve_alias(alias)
        if target is None:
            # The fabric does not define this alias — nothing to conflict with.
            continue
        try:
            fabric_urn = CapUrn.from_string(target).to_string()
        except Exception:
            fabric_urn = target
        if fabric_urn != dev_urn:
            raise FabricConflictError(alias, dev_urn, fabric_urn)
