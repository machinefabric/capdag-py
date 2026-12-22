"""Tests for capdag.dev — mirroring the reference capdag tests.

Tests use TEST###: comments matching the Rust implementation for cross-tracking.
"""

import re
import json
import os
import stat
from pathlib import Path

import pytest

from tests.definitions import IDENTITY_CAP_JSON, complete_cap_json

from capdag.bifaci import launch
from capdag.bifaci.manifest import CapManifest
from capdag.cap.definition import Cap
from capdag.fabric.registry import FabricRegistry, StoredMediaDef
from capdag.urn.cap_urn import CapUrn
from capdag.dev import (
    STUB_LANGUAGES,
    STUB_PLACEHOLDER,
    STUB_CONTRACT_VERSION,
    AlreadyExistsError,
    AmbiguousEntryError,
    DevError,
    FabricConflictError,
    InvalidNameError,
    NoEntryError,
    NotDevError,
    PROJECT_VENV,
    VenvWithoutInterpreterError,
    UnpublishedMediaError,
    check_media_published,
    check_no_fabric_conflict,
    entry_file,
    entry_for,
    find_dev_cap_by_alias,
    language,
    languages,
    project_entry,
    project_interpreter,
    read_entry_manifest,
    scaffold_cartridge,
    stage_dev_cartridge,
)
from capdag.dev import _render  # noqa: F401 — exercised through the public API


# TEST7154: EVERY vendored language scaffolds a runnable-shaped project — every
# declared file exists, no placeholder survives anywhere (contents or paths),
# the manifest/alias/media URNs are seeded from the project name, and the
# interpreted languages' entries are executable.
#
# Iterating the contract rather than testing one language is the point: a newly
# vendored language is covered the moment it appears, instead of whenever
# someone remembers to add a test for it.
def test_7154_scaffold_writes_a_runnable_project_in_every_language(tmp_path):
    assert languages(), "the vendored contract must declare at least one language"

    for lang in STUB_LANGUAGES:
        name = f"mood-tagger-{lang.id}"
        proj = scaffold_cartridge(name, lang, tmp_path)
        assert proj == tmp_path / name

        sources = ""
        for file in lang.files:
            dest = proj / file.dest.replace(STUB_PLACEHOLDER, name)
            assert dest.is_file(), f"{lang.id}: declared file {dest} was not written"
            body = dest.read_text(encoding="utf-8")
            assert STUB_PLACEHOLDER not in body, f"{lang.id}: {dest} still contains the placeholder"
            sources += body

            # What `executable` means is "the host can start this", and the
            # two platforms establish that differently. A Unix host runs the
            # file, so it needs the bit. NTFS has no such bit — Python reports
            # 0o666 for every file on it — so asserting one there failed for a
            # project that was perfectly launchable, and would have gone on
            # failing however the scaffold was written.
            #
            # On Windows the same claim is that the launcher resolves an
            # interpreter for it, which is what actually starts a `.py` on a
            # platform with no shebang.
            if file.executable:
                if os.name == "nt":
                    argv = launch.launcher(dest, None)
                    assert len(argv) == 2 and argv[0] != str(dest), (
                        f"{lang.id}: {dest} is declared executable and Windows cannot "
                        f"start it: no interpreter is resolved for {dest.suffix!r}"
                    )
                else:
                    mode = dest.stat().st_mode
                    assert mode & stat.S_IXUSR, (
                        f"{lang.id}: {dest} is declared executable but is not"
                    )

        # The rendered entry path must itself be free of the placeholder — a
        # compiled cartridge's binary is named after the project.
        assert STUB_PLACEHOLDER not in entry_for(lang, name), (
            f"{lang.id}: the entry path was not rendered"
        )

        # The project name reaches the cap it declares, and the types the cap
        # names are the fabric's, in every language: prose in, a label set
        # out, and no type of the project's own.
        assert name in sources, f"{lang.id}: the project name does not reach the cap"
        for published in ("media:enc=utf8;text=prose", "media:enc=utf8;label-set"):
            assert published in sources, f"{lang.id}: the cap does not name {published}"
        assert f"{name}-input" not in sources and f"{name}-tag" not in sources, (
            f"{lang.id}: the cap names a media type of the project's own"
        )
        assert "command=" not in sources, f"{lang.id}: carries the removed `command=` field"


# TEST7155: scaffolding rejects a bad name and refuses to overwrite.
def test_7155_scaffold_guards(tmp_path):
    lang = STUB_LANGUAGES[0]
    with pytest.raises(InvalidNameError):
        scaffold_cartridge("Bad Name", lang, tmp_path)
    scaffold_cartridge("greeter", lang, tmp_path)
    with pytest.raises(AlreadyExistsError):
        scaffold_cartridge("greeter", lang, tmp_path)


def _write_stub_entry(directory: Path, name: str, alias: str, cap_urn: str) -> Path:
    """Write a cartridge entry whose manifest declares the identity cap and a
    complete definition of ``cap_urn``."""
    return _write_stub_entry_with(directory, name, complete_cap_json(cap_urn, name, alias))


def _write_stub_entry_with(directory: Path, name: str, cap_json: str) -> Path:
    """Write a cartridge entry that prints a canned CapManifest on `manifest`,
    exercising the capdag-side staging/parsing/resolution without any cartridge
    runtime. The manifest declares the identity cap and ``cap_json``, the
    definition of the project's own cap exactly as given.

    It is written at the PYTHON entry because that is the one language whose
    entry is a source file with no build step, so a stand-in is discovered by
    exactly the same path a real project would be.

    A PYTHON stand-in, not a bash one. It used to be a bash script named
    `cartridge.py`, which worked because the shebang decided what ran it — and
    the shebang is precisely the mechanism that does not exist on Windows,
    where the entry is refused with `%1 is not a valid Win32 application`. The
    launcher resolves the interpreter from the extension now, so a file
    claiming to be Python is run as Python everywhere, and a stand-in that lied
    about its language would be testing a path no real cartridge takes.
    """
    python = language("python")
    assert python is not None, "the contract must cover python"
    manifest = (
        f'{{"name":"{name}","version":"0.1.0","channel":"nightly","registry_url":null,'
        f'"description":"stub","cap_groups":[{{"name":"default","caps":['
        f'{IDENTITY_CAP_JSON},{cap_json}]}}]}}'
    )
    # `json.dumps` of the text, so the manifest becomes a Python string
    # literal with every quote and backslash already escaped.
    script = (
        "#!/usr/bin/env python3\n"
        "import sys\n"
        f"MANIFEST = {json.dumps(manifest)}\n"
        'if len(sys.argv) > 1 and sys.argv[1] == "manifest":\n'
        "    sys.stdout.write(MANIFEST)\n"
    )
    path = directory / entry_for(python, directory.name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)
    return path


# TEST7156: read_entry_manifest + stage_dev_cartridge + find_dev_cap_by_alias
# round-trip: a stub project installs under dev/v{N}/nightly/<name>/<ver>/,
# writes a cartridge.json, and its custom cap is resolvable by alias.
def test_7156_dev_install_and_find_by_alias(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    cap_urn = 'cap:greet;in="media:enc=utf8";out="media:enc=utf8;greeting"'
    _write_stub_entry(project, "greeter", "greet", cap_urn)

    user_dir = tmp_path / "cartridges"
    entry = project_entry(project)
    manifest = read_entry_manifest(entry, None)
    assert manifest.name == "greeter"
    assert manifest.registry_url is None

    version_dir = stage_dev_cartridge(project, manifest, user_dir, 1, 7)
    assert str(version_dir).endswith(os.path.join("dev", "v1", "nightly", "greeter", "0.1.0"))
    assert (version_dir / "cartridge.json").is_file()
    assert (version_dir / entry_for(language("python"), "proj")).is_file()

    found = find_dev_cap_by_alias(user_dir, 1, "greet")
    assert found is not None, "the dev cap must be resolvable by its alias"
    cap, resolved_dir = found
    assert resolved_dir == version_dir
    assert "greet" in cap.get_aliases()


# TEST12716: a manifest a cartridge entry prints is held to the definition
# rules when it is read. One that parses and declares a cap breaking a rule
# is refused as an invalid manifest, naming the entry, the cap and the
# rule — not reported as unparseable, and never staged.
def test_12716_an_entry_manifest_with_an_invalid_definition_is_refused(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    # `out=` states a greeting and the definition declares no output.
    bare = json.dumps({
        "urn": 'cap:greet;in="media:void";out="media:enc=utf8;greeting"',
        "title": "Greeter",
        "aliases": ["greet"],
    })
    _write_stub_entry_with(project, "greeter", bare)

    entry = project_entry(project)
    with pytest.raises(DevError) as exc_info:
        read_entry_manifest(entry, None)
    text = str(exc_info.value)
    for part in ["invalid cap definition", "RULE21", "greet", str(entry)]:
        assert part in text, f"the refusal must say {part!r}: {text}"
    assert "cannot parse" not in text, "an invalid definition is not an unparseable manifest"

    # And the other refusal stays what it is: output that is no manifest at
    # all is reported as unparseable, not as a definition breaking a rule.
    garbled = tmp_path / "garbled"
    garbled.mkdir()
    _write_stub_entry_with(garbled, "greeter", '{"urn":')
    with pytest.raises(DevError) as exc_info:
        read_entry_manifest(project_entry(garbled), None)
    text = str(exc_info.value)
    assert "cannot parse" in text
    assert "invalid cap definition" not in text


def _installed_record(version_dir: Path) -> dict:
    """The cartridge.json a dev install wrote into ``version_dir``."""
    return json.loads((version_dir / "cartridge.json").read_text(encoding="utf-8"))


# TEST7450: a project is found, and installs, by a path with no last part.
# `capdag dev new` tells you to run `capdag dev install` in the project's own
# folder, where the path is `.`. A compiled entry is named for the project and
# is run by its path: from `.` it was the bare name, which is looked up on PATH
# rather than run, so the built project could not be read.
@pytest.mark.skipif(os.name == "nt", reason="the stand-in compiled entry is a script with a shebang, which Windows does not start; the reference runs this on Unix alone")
def test_7450_a_project_is_found_by_a_path_with_no_last_part(tmp_path, monkeypatch):
    project = tmp_path / "greeter"
    project.mkdir()
    script = _write_stub_entry(project, "greeter", "greet", 'cap:greet;in="media:enc=utf8";out="media:enc=utf8;greeting"')
    golang = language("go")
    assert golang is not None, "the contract must cover go"
    compiled = project / entry_file(golang, "greeter")
    script.rename(compiled)

    monkeypatch.chdir(project)
    entry = project_entry(Path("."))
    assert entry.name == "greeter", entry
    manifest = read_entry_manifest(entry, None)
    version_dir = stage_dev_cartridge(Path("."), manifest, tmp_path / "cartridges", 1, 7)
    assert (version_dir / "greeter").is_file()


# TEST7451: `dev install` records the interpreter that has the cartridge's
# runtime: the project venv's, by the venv's own path (not the base interpreter
# it links to), else the one PATH holds. The venv is not copied into the
# install. A venv with no interpreter is refused, and a compiled entry records
# none.
@pytest.mark.skipif(os.name == "nt", reason="a venv is made here by linking its interpreter, which Windows grants only to an elevated process; the reference runs this on Unix alone")
def test_7451_dev_install_records_the_interpreter_that_has_the_runtime(tmp_path):
    user_dir = tmp_path / "cartridges"
    urn = lambda tag: f'cap:{tag};in="media:enc=utf8";out="media:enc=utf8;greeting"'
    on_path = launch.path_interpreter("cartridge.py")
    assert on_path is not None, "the test needs the interpreter PATH holds for a .py"

    plain = tmp_path / "plain"
    plain.mkdir()
    entry = _write_stub_entry(plain, "plain", "plain-greet", urn("plain-greet"))
    installed = stage_dev_cartridge(plain, read_entry_manifest(entry, None), user_dir, 1, 7)
    assert _installed_record(installed)["interpreter"] == str(on_path)

    with_venv = tmp_path / "venvd"
    bin_dir = with_venv / PROJECT_VENV / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "python").symlink_to(on_path)
    entry = _write_stub_entry(with_venv, "venvd", "venvd-greet", urn("venvd-greet"))
    interpreter = project_interpreter(with_venv, entry)
    assert interpreter == bin_dir / "python", "the venv's own path, not the base interpreter"
    installed = stage_dev_cartridge(with_venv, read_entry_manifest(entry, interpreter), user_dir, 1, 7)
    assert _installed_record(installed)["interpreter"] == str(bin_dir / "python")
    assert not (installed / PROJECT_VENV).exists(), "the venv is the project's, not the install's"

    broken = tmp_path / "broken"
    (broken / PROJECT_VENV).mkdir(parents=True)
    entry = _write_stub_entry(broken, "broken", "broken-greet", urn("broken-greet"))
    with pytest.raises(VenvWithoutInterpreterError, match="python3 -m venv .venv"):
        project_interpreter(broken, entry)

    assert project_interpreter(plain, Path("target") / "release" / "tagger") is None


# TEST7453: a script's manifest is read under the interpreter it is given, and
# not the one PATH holds: the given one is the one with the runtime. Here it is
# a stand-in that answers with a manifest of its own, which the entry itself
# would never print.
@pytest.mark.skipif(os.name == "nt", reason="the stand-in interpreter is a shell script, which Windows does not start; the reference runs this on Unix alone")
def test_7453_a_scripts_manifest_is_read_under_the_interpreter_it_is_given(tmp_path):
    urn = 'cap:tag;in="media:enc=utf8";out="media:enc=utf8;greeting"'
    project = tmp_path / "tagger"
    other = tmp_path / "other"
    project.mkdir()
    other.mkdir()
    entry = _write_stub_entry(project, "tagger", "tag", urn)
    answer = _write_stub_entry(other, "from-the-interpreter", "other-tag", urn)
    interpreter = tmp_path / "venv-python"
    interpreter.write_text(
        "#!/bin/sh\n# Run as `<interpreter> <entry> manifest`: answers for the other entry.\n"
        f'exec python3 {answer} "$2"\n',
        encoding="utf-8",
    )
    interpreter.chmod(0o755)

    assert read_entry_manifest(entry, None).name == "tagger"
    assert read_entry_manifest(entry, interpreter).name == "from-the-interpreter"


# TEST7157: `dev install` refuses a PUBLISHED manifest. `registry_url` non-null
# means the cartridge belongs to a registry, and staging it under the dev slug
# would put a published identity in a slot reserved for local work.
# The refusal names the registry and the command that refused, and says
# what to do instead.
def test_7157_dev_install_rejects_published_manifest(tmp_path):
    project = tmp_path / "proj"
    project.mkdir()
    registry = "https://cartridges.machinefabric.com/v1/manifest"
    manifest = CapManifest(
        name="greeter",
        version="0.1.0",
        channel="nightly",
        registry_url=registry,
        description="published",
        cap_groups=[],
    )
    with pytest.raises(NotDevError) as refused:
        stage_dev_cartridge(project, manifest, tmp_path / "cartridges", 1, 7)
    text = str(refused.value)
    assert registry in text
    assert "`capdag dev install`" in text
    assert "set registry_url to null" in text
    assert not (tmp_path / "cartridges").exists(), "nothing was staged"


# TEST7166: a project with no cartridge entry is refused. The error names
# the project, every entry that would have been taken — each language's,
# under the project's name — and the command that makes a project.
def test_7166_a_project_with_no_entry_is_refused_naming_each_entry_and_dev_new(tmp_path):
    project = tmp_path / "tagger"
    project.mkdir()
    with pytest.raises(NoEntryError) as refused:
        project_entry(project)
    assert refused.value.project == project
    text = str(refused.value)
    assert str(project) in text
    for lang in STUB_LANGUAGES:
        named = f"{entry_file(lang, 'tagger')} ({lang.display})"
        assert named in text, f"{named} is not named: {text}"
    assert "`capdag dev new`" in text


# TEST7456: the entries a refusal names are the files that are looked for. On
# Windows a compiled entry is `<name>.exe`: a project that is built is found
# there, and one that is not is refused naming that file. A script's entry is
# the same everywhere.
def test_7456_the_entries_named_on_windows_are_the_exe_files_looked_for(tmp_path, monkeypatch):
    monkeypatch.setattr("capdag.bifaci.launch.executable_suffix", lambda: ".exe")
    project = tmp_path / "tagger"
    project.mkdir()
    with pytest.raises(NoEntryError) as refused:
        project_entry(project)
    assert (
        "Looked for cartridge.py (Python), target/release/tagger.exe (Rust), tagger.exe (Go), "
        ".build/release/tagger.exe (Swift)." in str(refused.value)
    ), str(refused.value)
    built = project / "tagger.exe"
    built.write_bytes(b"")
    assert project_entry(project) == built


# TEST7159: a project with two languages' entries is REFUSED, not silently
# resolved. A project is one cartridge; installing whichever entry sorted first
# would be a coin flip the developer never sees.
def test_7159_two_entries_is_ambiguous_not_a_coin_flip(tmp_path):
    proj = tmp_path / "twoheaded"
    proj.mkdir()

    written = 0
    for lang in STUB_LANGUAGES:
        entry = proj / entry_file(lang, "twoheaded")
        entry.parent.mkdir(parents=True, exist_ok=True)
        entry.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
        entry.chmod(0o755)
        written += 1
        if written == 2:
            break
    assert written == 2, "the contract must cover at least two languages"

    with pytest.raises(AmbiguousEntryError):
        project_entry(proj)


# TEST7160: the vendored stub contract is IDENTICAL to the canonical source.
#
# This is the whole promise of `capdag dev new`: the same command from any capdag
# binary writes the same project. Every mirror's copy is generated from this
# one source, so a difference here means the reference itself was vendored from
# a different commit than the stub repo currently holds — which would ship
# capdags that disagree about what a cartridge looks like, silently.

VERSION = re.compile(r"\b\d+\.\d+\.\d+\b")

# A dependency line naming capdag, in any language's manifest syntax.
CAPDAG_DEPENDENCY = re.compile(
    r"capdag.*(path\s*[:=]|git\s*=|tag\s*=|url:|from:)|^\s*(require|replace)\s+\S*capdag"
)


def _logical_lines(text: str) -> list[str]:
    """Split on real newlines AND the escaped ones inside string literals.

    The generated module embeds each stub file — manifests included — as a
    single-line string literal whose newlines are the two characters `\n`. A
    rule applied only to real lines cannot see inside them, which is exactly
    where the versions and the dependency lines live."""
    return re.split(r"(\\n|\n)", text)


def _comparable(text: str) -> str:
    """The stub, with everything that moves on its own removed.

    Two things change without the stub changing, and neither says anything
    about whether the stub is the canonical one:

      * the capdag DEPENDENCY — a path while somebody works locally, a git tag
        or a registry version once published. The same stub, reached two ways,
        and the two forms are different LINES rather than one line differing
        in a version.
      * every stamped VERSION — capdag's, and the stub project's own. Both are
        written by the templates and move on every release.

    Both go, so the comparison is about the stub's CODE. Anything else that
    differs is a real edit, which is what this check exists to find."""
    out = []
    for piece in _logical_lines(text):
        if piece in ("\n", "\\n"):
            out.append(piece)
            continue
        if CAPDAG_DEPENDENCY.search(piece):
            continue
        out.append(VERSION.sub("<version>", piece))
    return "".join(out)


def _assert_stub_matches(language: str, dest: str, vendored: str, canonical: str) -> None:
    """The vendored stub IS the canonical one, once the things that move on
    their own are set aside."""
    if vendored == canonical:
        return
    assert _comparable(vendored) == _comparable(canonical), (
        f"{language}: vendored {dest} differs from the canonical stub in more than its "
        "versions and capdag dependency — re-vendor the stubs"
    )


def test_7160_vendored_stub_contract_matches_the_canonical_source():
    # Locate the canonical stubs relative to this mirror inside the workspace.
    # Absent (a standalone checkout of capdag-py), there is nothing to compare
    # against and the vendored copy IS the contract — that is not a skip to hide
    # behind, it is the only meaningful statement available.
    stub_root = Path(__file__).resolve().parents[2] / "capdag-stub-cartridges"
    canonical = stub_root / "stubs.json"
    if not canonical.is_file():
        pytest.skip(f"canonical stubs not present at {canonical} (standalone checkout)")

    contract = json.loads(canonical.read_text(encoding="utf-8"))
    assert contract["contract_version"] == STUB_CONTRACT_VERSION, (
        "vendored contract version differs from canonical — re-vendor the stubs"
    )
    assert contract["placeholder"] == STUB_PLACEHOLDER
    assert len(contract["languages"]) == len(STUB_LANGUAGES), (
        "vendored language count differs from canonical — re-vendor the stubs"
    )

    for vendored in STUB_LANGUAGES:
        spec = contract["languages"].get(vendored.id)
        assert spec is not None, f"vendored language {vendored.id} is not in the canonical contract"
        assert spec["entry"] == vendored.entry
        assert len(spec["files"]) == len(vendored.files)
        for declared, got in zip(spec["files"], vendored.files):
            want = (stub_root / declared["source"]).read_text(encoding="utf-8")
            assert got.dest == declared["dest"]
            assert got.executable == declared["executable"]
            _assert_stub_matches(vendored.id, got.dest, got.contents, want)


# TEST7158: the fabric-conflict guard — a dev cap whose alias the fabric maps to
# a DIFFERENT cap is rejected; a brand-new alias, and a dev cap that matches an
# existing fabric cap exactly, are both accepted.
def test_7158_fabric_conflict_guard():
    alpha_urn = 'cap:alpha;in="media:enc=utf8";out="media:enc=utf8;alpha"'
    alpha = Cap(CapUrn.from_string(alpha_urn), "Alpha", ["alpha"])

    # The fabric knows exactly one alias: `alpha`.
    def resolve(alias):
        return alpha_urn if alias == "alpha" else None

    # A dev cap claiming `alpha` but with a DIFFERENT URN => conflict.
    clashing = Cap(
        CapUrn.from_string('cap:beta;in="media:enc=utf8";out="media:enc=utf8;beta"'),
        "Clash",
        ["alpha"],
    )
    with pytest.raises(FabricConflictError) as excinfo:
        check_no_fabric_conflict(resolve, clashing)
    assert "alpha" in str(excinfo.value), "the error must name the conflicting alias"

    # A brand-new alias the fabric never heard of => fine.
    fresh = Cap(
        CapUrn.from_string('cap:gamma;in="media:enc=utf8";out="media:enc=utf8;gamma"'),
        "Fresh",
        ["gamma"],
    )
    check_no_fabric_conflict(resolve, fresh)

    # The very same fabric cap (same alias => same URN) => not a conflict.
    check_no_fabric_conflict(resolve, alpha)


# TEST7357: a dev cap names the fabric's types: one naming a media type the
# host's fabric publishes no definition of is refused, one line for each such
# shape naming the cap, the URN and the shape; one naming only published types
# passes.
def test_7357_a_dev_cap_naming_an_unpublished_type_is_refused():
    registry = FabricRegistry.new_for_test()
    for urn in ("media:enc=utf8;text=prose", "media:enc=utf8;label-set"):
        registry.add_spec(StoredMediaDef(urn=urn, media_type="text/plain", title=urn, version=1))

    def cap_of(urn):
        return Cap(CapUrn.from_string(urn), "Tag", ["tag"])

    check_media_published(
        registry, cap_of('cap:in="media:enc=utf8;text=prose";out="media:enc=utf8;label-set";tag')
    )

    nowhere = cap_of('cap:in="media:enc=utf8;nowhere-kind";out="media:enc=utf8;label-set";tag')
    with pytest.raises(UnpublishedMediaError) as excinfo:
        check_media_published(registry, nowhere)
    assert excinfo.value.lines == [
        f"cap '{nowhere.urn.to_string()}' references media URN 'media:enc=utf8;nowhere-kind', "
        f"whose shape 'media:enc=utf8;nowhere-kind' is not in manifest v{registry.manifest_version}"
    ]
