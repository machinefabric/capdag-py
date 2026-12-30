"""Installed cartridges greeted beside their host (capdag.bifaci.installed_cartridges),
mirroring the reference's ``installed_cartridges`` tests."""

import json
import shutil
import sys
import textwrap
import time

import pytest

from capdag.bifaci.cartridge_discovery import (
    GREETED_TOGETHER,
    DiscoveredCartridgeDirectory,
    DiscoveredCartridgeIncompatible,
)
from capdag.bifaci.cartridge_repo import CARTRIDGE_REGISTRY_VERSION
from capdag.bifaci.installed_cartridges import (
    GREETING_PATIENCE,
    GreetingCartridge,
    InstalledCartridges,
)
from capdag.bifaci.relay_switch import CartridgeAttachmentErrorKind
from capdag.standard.caps import identity_cap
from tests.test_cartridge_discovery import _dev_cartridge_json, _install_fixture, _nightly_dev_identity

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the stand-ins are shell scripts")

SILENT = "exec sleep 300"


class Installed:
    """An install directory of shell scripts, and beside it what they run and how
    often each was started."""

    def __init__(self, tmp_path):
        self.root = tmp_path / "installed"
        self.kept = tmp_path / "kept"
        self.root.mkdir()
        self.kept.mkdir()

    def place(self, name, version, does):
        """Install ``version`` of ``name``, a script that ``does`` this once it
        wrote down that it was started."""
        written = json.loads(_dev_cartridge_json("nightly", 1))
        written.update(name=name, version=version)
        _install_fixture(self.root, "dev", "nightly", name, version, json.dumps(written), "cart")
        version_dir = self.root / "dev" / f"v{CARTRIDGE_REGISTRY_VERSION}" / "nightly" / name / version
        entry = version_dir / "cart"
        entry.write_text(f"#!/bin/sh\necho {version} >> '{self.kept / name}.starts'\n{does}\n")
        entry.chmod(0o755)
        return version_dir

    def starts(self, name):
        starts = self.kept / f"{name}.starts"
        return len(starts.read_text().splitlines()) if starts.exists() else 0

    def greets(self):
        """What a script does that greets its host: runs a cartridge."""
        manifest = {
            "name": "cart", "version": "1.0.0", "channel": "nightly", "registry_url": None,
            "description": "Greets", "cap_groups": [{"name": "default", "caps": [identity_cap().to_dict()]}],
        }
        program = self.kept / "greets.py"
        program.write_text(textwrap.dedent(f"""
            import sys
            sys.path[:0] = {sys.path!r}
            from capdag.bifaci.cartridge_runtime import CartridgeRuntime
            CartridgeRuntime({json.dumps(manifest).encode()!r}).run()
        """))
        return f"exec '{sys.executable}' '{program}'"


@pytest.fixture
def on_disk(tmp_path):
    return Installed(tmp_path)


@pytest.fixture
def looking(on_disk):
    """How an :class:`InstalledCartridges` is asked, which ends with the test."""
    made = []

    def make(**giving):
        installed = InstalledCartridges(**giving)
        made.append(installed)
        return installed, lambda: installed.look(on_disk.root, _nightly_dev_identity())

    yield make
    for installed in made:
        installed.close()


def _runs(looked, name):
    """The version ``name`` runs as now, if it runs."""
    for found in looked:
        if isinstance(found.known, DiscoveredCartridgeDirectory) and found.known.id == name:
            return found.known.version
    return None


def _until_runs(installed, look, name, version, within):
    """Look, and again at each news, until ``name`` runs as ``version``."""
    ends = time.monotonic() + within
    while True:
        seen = installed.news
        looked = look()
        if _runs(looked, name) == version:
            return
        failed = [found for found in looked if not isinstance(found, GreetingCartridge) and found.known.id == name]
        assert not failed, f"{name} {version} failed: {failed}"
        assert installed.wait_for_news(seen, max(0.0, ends - time.monotonic())), f"{name} {version} does not run"


# TEST25076: More silent installed cartridges than are greeted together hold no
# other back: one that greets is found by the news within a few seconds of the
# first look, which itself takes no longer than its patience, and each was
# started once.
# Placed at once, it takes the place of the first that is silent; a little later
# others have taken every place again.
@pytest.mark.parametrize("placed_after", [0.0, 0.3])
def test_25076_however_many_are_silent_the_next_is_greeted(on_disk, looking, placed_after):
    silent = [f"a-silent-{n}" for n in range(GREETED_TOGETHER * 2)]
    for name in silent:
        on_disk.place(name, "1.0.0", SILENT)
    installed, look = looking()
    began = time.monotonic()
    first = look()
    assert time.monotonic() - began < GREETING_PATIENCE * 2
    assert len(first) == len(silent)
    assert all(isinstance(found, GreetingCartridge) and found.known is None for found in first)

    time.sleep(placed_after)
    on_disk.place("good", "1.0.0", on_disk.greets())
    _until_runs(installed, look, "good", "1.0.0", GREETING_PATIENCE * 8)
    # Those already waited for cost a later look nothing.
    began = time.monotonic()
    look()
    assert time.monotonic() - began < GREETING_PATIENCE / 2
    # The disk's order says who comes first, so silent ones may be started after it.
    ends = time.monotonic() + GREETING_PATIENCE * 5
    while any(on_disk.starts(name) == 0 for name in silent) and time.monotonic() < ends:
        time.sleep(0.05)
    assert {name: on_disk.starts(name) for name in [*silent, "good"]} == {name: 1 for name in [*silent, "good"]}


# TEST25077: An update that has not greeted yet leaves the installed version
# serving, and replaces it once it has; a version that is removed is gone at once.
def test_25077_an_update_being_greeted_leaves_the_earlier_version_serving(on_disk, looking):
    on_disk.place("cart", "1.0.0", on_disk.greets())
    installed, look = looking()
    _until_runs(installed, look, "cart", "1.0.0", 15)

    update = on_disk.place("cart", "2.0.0", f"sleep 3\n{on_disk.greets()}")
    looked = look()
    assert [type(found) for found in looked] == [GreetingCartridge] and looked[0].version == "2.0.0"
    assert _runs(looked, "cart") == "1.0.0"
    _until_runs(installed, look, "cart", "2.0.0", 15)

    shutil.rmtree(update.parent)
    assert look() == []


# TEST25078: A cartridge that failed to greet is not started again by a look, and
# is by one made anew or once its files change; what it said before stands
# meanwhile.
def test_25078_a_failed_cartridge_is_tried_again_only_for_a_reason(on_disk, looking):
    def failed(looked):
        assert isinstance(looked[0].known, DiscoveredCartridgeIncompatible), looked
        assert looked[0].known.error.kind == CartridgeAttachmentErrorKind.HANDSHAKE_FAILED
        return looked[0].known.error.message

    on_disk.place("cart", "1.0.0", "exit 3")
    installed, look = looking(limit=4.0)
    for _ in range(3):
        failed(look())
    assert on_disk.starts("cart") == 1
    installed.look_anew(on_disk.root, _nightly_dev_identity())
    assert on_disk.starts("cart") == 2

    # Another way to fail: silent, until the time it is given runs out.
    seen = installed.news
    on_disk.place("cart", "1.0.0", SILENT)
    looked = look()
    assert isinstance(looked[0], GreetingCartridge)
    assert "did not greet" not in failed(looked), "what it said before stands"
    assert installed.wait_for_news(seen, 10), "that it failed is news"
    assert "did not greet its host within 4 s" in failed(look())
    assert on_disk.starts("cart") == 3
