"""What a host makes of what is installed, with cartridges that are processes: a
folder, InstalledCartridges that keeps it decided, and a running host."""

import json
import shutil
import sys
import time

import pytest

from capdag.bifaci import launch
from capdag.bifaci.cartridge_address import CartridgeAddress
from capdag.bifaci.cartridge_discovery import DiscoveryPolicy, discover_cartridges
from capdag.bifaci.cartridge_greetings import GREETINGS_FILE, Greetings
from capdag.bifaci.cartridge_json import hash_cartridge_directory
from capdag.bifaci.cartridge_repo import CARTRIDGE_REGISTRY_VERSION, CartridgeChannel
from capdag.bifaci.frame import AttributionClass, FrameType
from capdag.bifaci.host_runtime import CartridgeHost
from capdag.bifaci.installed_cartridges import InstalledCartridges
from capdag.bifaci.relay_switch import CartridgeAttachmentError, CartridgeAttachmentErrorKind as Kind
from tests.test_cartridge_discovery import _nightly_dev_identity
from tests.test_host_start import CAP_IDENTITY, _NamedPolicy, _place, _place_version, _RelayedHost, _times_started

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="the stand-ins are shell scripts")


def _address_in(directory) -> CartridgeAddress:
    return CartridgeAddress(
        None, CartridgeChannel.NIGHTLY, directory.parent.name, directory.name, hash_cartridge_directory(directory)
    )


class _InstalledHost(_RelayedHost):
    """A running host of the cartridges installed in ``root``, which have ``limit``
    seconds to greet. It has not looked yet."""

    def __init__(self, root, policy, greetings, limit):
        super().__init__(host=CartridgeHost.awaiting_discovery())
        self.installed = InstalledCartridges(root, _nightly_dev_identity(), policy, greetings, self.handle, limit)
        self.tree = root / "dev" / f"v{CARTRIDGE_REGISTRY_VERSION}" / "nightly"

    def place(self, cartridge_id, version, before=""):
        """Install a version of a cartridge, which runs ``before`` and then
        serves."""
        directory = _place_version(self.tree, cartridge_id, version, cartridge_id, version)
        _place(directory, "serves", before)
        return directory

    def looks(self, look):
        """Have the host look, which waits for no cartridge."""
        began = time.monotonic()
        look()
        assert time.monotonic() - began < 1, "a look waits for no cartridge"

    def stands(self):
        """What the host announces of each cartridge: its version, and the kind of
        its error, or "attached"."""
        records = self.host.announcement()["installed_cartridges"]
        assert len({record["id"] for record in records}) == len(records), records
        return {
            record["id"]: f"{record['version']} {record.get('attachment_error', {}).get('kind', 'attached')}"
            for record in records
        }

    def comes_to(self, within, **want):
        until(lambda: self.stands() == want, within, self.stands)

    def answers(self, target):
        called = self.call_at(target)
        end = self.ends.get(timeout=15)
        assert end.id == called
        return end

    def serves(self, target):
        end = self.answers(target)
        assert end.frame_type == FrameType.END, end.error_message()


def until(holds, within, what=lambda: "it never came to hold"):
    deadline = time.monotonic() + within
    while not holds():
        assert time.monotonic() < deadline, what()
        time.sleep(0.002)


@pytest.fixture
def host_of_installed():
    hosts = []

    def start(root, policy=DiscoveryPolicy(), greetings=None, limit=20.0):
        hosts.append(_InstalledHost(root, policy, greetings or Greetings(), limit))
        return hosts[-1]

    yield start
    for host in hosts:
        host.installed.close()
        host.close()


# TEST25901: a cartridge that never greets holds back itself alone. The sound ones
# are attached as soon as they have greeted, at the first look and at a later one; it
# is held back and then refused, and no later look starts it. A person's Refresh
# does, and it stays refused meanwhile; so does enabling it.
def test_25901_a_cartridge_that_never_greets_holds_back_itself_alone(tmp_path, host_of_installed):
    policy = _NamedPolicy()
    h = host_of_installed(tmp_path, policy, limit=3.0)
    assert h.host.announcement()["discovered"] is False
    silent = h.place("silent", "1.0.0", "exec sleep 30")
    h.place("sound", "1.0.0")
    h.looks(h.installed.look)
    h.comes_to(2.5, sound="1.0.0 attached", silent="1.0.0 awaits_greeting")

    h.place("later", "1.0.0")
    h.looks(h.installed.look)
    assert h.stands()["silent"] == "1.0.0 awaits_greeting"
    until(lambda: h.stands().get("later") == "1.0.0 attached", 3)
    assert _times_started(silent) == 1, "one under way is not started a second time"

    refused = {"sound": "1.0.0 attached", "silent": "1.0.0 handshake_failed", "later": "1.0.0 attached"}
    h.comes_to(6, **refused)
    h.looks(h.installed.look)
    h.comes_to(1, **refused)
    time.sleep(0.2)
    assert _times_started(silent) == 1, "no later look starts it"

    h.looks(h.installed.refresh)
    until(lambda: _times_started(silent) == 2, 5)
    assert h.stands() == refused, "it stays refused while it is tried again"

    h.place("silent", "1.0.0")  # other bytes
    h.looks(h.installed.look)
    h.comes_to(3, sound="1.0.0 attached", silent="1.0.0 attached", later="1.0.0 attached")

    broken = h.place("broken", "1.0.0", "exit 3")
    h.looks(h.installed.look)
    until(lambda: h.stands().get("broken") == "1.0.0 handshake_failed", 5)
    policy.is_disabled = "broken"
    h.looks(h.installed.policy_changed)
    until(lambda: h.stands()["broken"] == "1.0.0 disabled", 5)
    policy.is_disabled = ""
    h.looks(h.installed.policy_changed)
    until(lambda: _times_started(broken) == 2, 5, lambda: "one that is enabled is tried again")


# TEST25902: an update that is slow to greet, or never does, takes nothing away: the
# version before is called until the update is decided.
def test_25902_the_version_before_is_called_until_its_update_is_decided(tmp_path, host_of_installed):
    h = host_of_installed(tmp_path, limit=4.0)
    first = _address_in(h.place("cart", "1.0.0"))
    h.looks(h.installed.look)
    h.comes_to(3, cart="1.0.0 attached")

    second = _address_in(h.place("cart", "2.0.0", "sleep 2"))
    h.looks(h.installed.look)
    h.serves(first)  # started now, its files being there
    assert h.stands() == {"cart": "1.0.0 attached"}
    h.comes_to(6, cart="2.0.0 attached")
    h.serves(second)

    h.place("cart", "3.0.0", "exec sleep 30")
    h.looks(h.installed.look)
    h.serves(second)
    assert h.stands() == {"cart": "2.0.0 attached"}
    h.comes_to(8, cart="3.0.0 handshake_failed")


# TEST25903: an update whose former has no files left, its folder gone or holding
# other bytes. A process the former has serves on; once it has ended, a call is told
# that it is being replaced, and the new bytes are not started under its name. With
# no process to begin with, the update is held back at once.
@pytest.mark.parametrize("runs", [True, False])
@pytest.mark.parametrize("gone", [True, False])
def test_25903_nothing_is_started_from_a_folder_that_holds_other_files(tmp_path, host_of_installed, gone, runs):
    h = host_of_installed(tmp_path)
    directory = h.place("cart", "1.0.0")
    former = _address_in(directory)
    h.looks(h.installed.look)
    h.comes_to(3, cart="1.0.0 attached")
    if runs:
        h.serves(former)
    started = _times_started(directory)
    if gone:
        shutil.rmtree(directory)
    updated = h.place("cart", "2.0.0" if gone else "1.0.0", "exec sleep 30")
    h.looks(h.installed.look)
    if not runs:
        h.comes_to(1, cart=f"{updated.name} awaits_greeting")
        return
    h.serves(former)
    assert h.stands() == {"cart": "1.0.0 attached"}

    launch.end(h.host._cartridges[0].process.popen)
    until(lambda: not h.handle.runs(former), 8)
    told = h.answers(former)
    assert (told.error_code(), told.attribution_class()) == ("CARTRIDGE_UNAVAILABLE", AttributionClass.ENVIRONMENT)
    assert told.error_message() == "cart 1.0.0 is being replaced by an update. Try again in a moment."
    greeted = 0 if gone else 1
    assert _times_started(directory) == started + greeted, "nothing is started under the former's name"


# TEST25904: what a cartridge said is kept over a restart of its host: it is attached
# without being started, and one that is disabled is named for what it can do. One
# that did not greet is tried again. The file is the one every language writes; one
# that cannot be read is begun anew.
def test_25904_a_known_cartridge_is_attached_after_a_restart_without_a_process(tmp_path, host_of_installed):
    root, data = tmp_path / "root", tmp_path / "data"

    def starts(policy, **want):
        h = host_of_installed(root, policy, Greetings(data))
        if not h.tree.exists():
            h.place("sound", "1.0.0")
            h.place("disabled", "1.0.0")
            h.place("broken", "1.0.0", "exit 3")
        h.looks(h.installed.look)
        h.comes_to(6, **want)
        h.installed.close()
        return h

    every = {"sound": "1.0.0 attached", "disabled": "1.0.0 attached", "broken": "1.0.0 handshake_failed"}
    tree = starts(DiscoveryPolicy(), **every).tree
    sound, disabled, broken = (tree / each / "1.0.0" for each in ("sound", "disabled", "broken"))
    policy = _NamedPolicy(is_disabled="disabled")
    h = starts(policy, **{**every, "disabled": "1.0.0 disabled"})
    [named] = [each for each in h.host.announcement()["installed_cartridges"] if each["id"] == "disabled"]
    assert named["declared_caps"] == [CAP_IDENTITY]
    assert [_times_started(each) for each in (sound, disabled, broken)] == [1, 1, 2]

    # Written by a host of another language.
    groups = [{"name": "default", "caps": [
        {"urn": CAP_IDENTITY, "title": "Identity", "aliases": ["identity"], "args": []}], "adapter_urns": []}]
    unheard = {"message": "it said nothing", "at_unix_seconds": 7}
    (data / GREETINGS_FILE).write_text(json.dumps({"format": 1, "greetings": [
        {"sha256": hash_cartridge_directory(sound), "entry": "cart", "interpreter": None, "greeted": {"cap_groups": groups}},
        {"sha256": hash_cartridge_directory(broken), "entry": "cart", "interpreter": None, "failed": unheard},
        {"sha256": "gone", "entry": "cart", "interpreter": "/usr/bin/python3", "failed": unheard},
    ]}))
    found = discover_cartridges(root, _nightly_dev_identity(), policy, Greetings(data), 10.0)
    assert [each.id for each in found] == ["broken", "disabled", "sound"]
    assert found[0].error == CartridgeAttachmentError(Kind.HANDSHAKE_FAILED, "it said nothing", 7), "a command keeps why"
    assert (_times_started(sound), _times_started(broken)) == (1, 2)
    assert len(Greetings(data)._kept) == 2, "what is not installed any more is dropped"

    for unreadable in (
        "{", '{"format": 2, "greetings": []}', '{"format": 1, "greetings": [{"sha256": "a", "entry": "b", "interpreter": null}]}'
    ):
        (data / GREETINGS_FILE).write_text(unreadable)
        assert Greetings(data)._kept == {}, unreadable
    starts(DiscoveryPolicy(), **every)
    assert _times_started(sound) == 2
    assert len(Greetings(data)._kept) == 3, "and is whole again"
