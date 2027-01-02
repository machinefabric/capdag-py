"""What a host makes of what is installed, with cartridges that are processes: a
folder, InstalledCartridges that keeps it decided, and a running host."""

import errno
import json
import os
import shutil
import time

import pytest

from capdag.bifaci import installed_cartridges, launch
from capdag.bifaci.cartridge_address import CartridgeAddress
from capdag.bifaci.cartridge_discovery import _TOGETHER, DiscoveryPolicy, discover_cartridges, look
from capdag.bifaci.cartridge_greetings import GREETINGS_FILE, GreetingKey, Greetings, KeptGreeting
from capdag.bifaci.cartridge_json import hash_cartridge_directory
from capdag.bifaci.cartridge_repo import CARTRIDGE_REGISTRY_VERSION, CartridgeChannel
from capdag.bifaci.frame import AttributionClass, FrameType, MessageId
from capdag.bifaci.host_runtime import CartridgeHost
from capdag.bifaci.installed_cartridges import InstalledCartridges
from capdag.bifaci.io import identity_probe_frames
from capdag.bifaci.relay_switch import CartridgeAttachmentError, CartridgeAttachmentErrorKind as Kind
from tests.host_fixtures import cap_groups_of
from tests.test_cartridge_discovery import _nightly_dev_identity
from tests.stand_in import ENTRY, PACE, place, times_started
from tests.test_host_start import CAP_IDENTITY, _NamedPolicy, _place_version, _RelayedHost


def _address_in(directory) -> CartridgeAddress:
    return CartridgeAddress(
        None, CartridgeChannel.NIGHTLY, directory.parent.name, directory.name, hash_cartridge_directory(directory)
    )


class _InstalledHost(_RelayedHost):
    """A running host of the cartridges installed in ``root``, which have ``limit``
    seconds to greet. It has not looked yet."""

    def __init__(self, root, policy, greetings, limit):
        super().__init__(host=CartridgeHost.awaiting_discovery())
        self.installed = InstalledCartridges(root, _nightly_dev_identity(), policy, greetings, self.handle, limit * PACE)
        self.tree = root / "dev" / f"v{CARTRIDGE_REGISTRY_VERSION}" / "nightly"

    def place(self, cartridge_id, version, steps=""):
        """Install a version of a cartridge, which takes ``steps`` and then
        serves."""
        directory = _place_version(self.tree, cartridge_id, version, cartridge_id, version)
        place(directory, "serves", steps)
        return directory

    def looks(self, look):
        """Have the host look, which waits for no cartridge."""
        began = time.monotonic()
        look()
        assert time.monotonic() - began < 2 * PACE, "a look waits for no cartridge"

    def stands(self):
        """What the host announces of each cartridge: its version, and the kind of
        its error, or "attached"."""
        records = self.host.announcement()["installed_cartridges"]
        assert len({record["id"] for record in records}) == len(records), records
        return {
            record["id"]: f"{record['version']} {record.get('attachment_error', {}).get('kind', 'attached')}"
            for record in records
        }

    def address_of(self, cartridge_id):
        """The address of a cartridge as the host announces it."""
        for record in self.host.announcement()["installed_cartridges"]:
            if record["id"] == cartridge_id:
                return CartridgeAddress(
                    record["registry_url"], CartridgeChannel(record["channel"]), record["id"], record["version"], record["sha256"]
                )
        return None

    def comes_to(self, within, **want):
        until(lambda: self.stands() == want, within, self.stands)

    def answers(self, target):
        called = self.call_at(target)
        end = self.ends.get(timeout=15 * PACE)
        assert end.id == called
        return end

    def serves(self, target):
        end = self.answers(target)
        assert end.frame_type == FrameType.END, end.error_message()


    def end_process(self, of):
        """End the process of a cartridge, and wait until its host knows."""
        for cartridge in self.host._cartridges:
            if cartridge.running and of.names(cartridge.installed_identity):
                launch.end(cartridge.process.popen)
        until(lambda: not self.handle.runs(of), 8)


def until(holds, within, what=lambda: "it never came to hold"):
    deadline = time.monotonic() + within * PACE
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


# TEST25256: a cartridge that never greets holds back itself alone. The sound ones
# are attached as soon as they have greeted, at the first look and at a later one; it
# is held back and then refused, and no later look starts it. A person's Refresh
# does, and it stays refused meanwhile; so does enabling it.
def test_25256_a_cartridge_that_never_greets_holds_back_itself_alone(tmp_path, host_of_installed):
    policy = _NamedPolicy()
    h = host_of_installed(tmp_path, policy, limit=3.0)
    assert h.host.announcement()["discovered"] is False
    silent = h.place("silent", "1.0.0", "hang")
    h.place("sound", "1.0.0")
    h.looks(h.installed.look)
    h.comes_to(2.5, sound="1.0.0 attached", silent="1.0.0 awaits_greeting")

    told = h.answers(_address_in(silent))
    assert (told.error_code(), told.error_message()) == (
        "CARTRIDGE_UNAVAILABLE", "It is being started for the first time, to see what it can do."
    )

    h.place("later", "1.0.0")
    h.looks(h.installed.look)
    assert h.stands()["silent"] == "1.0.0 awaits_greeting"
    until(lambda: h.stands().get("later") == "1.0.0 attached", 3)
    assert times_started(silent) == 1, "one under way is not started a second time"

    refused = {"sound": "1.0.0 attached", "silent": "1.0.0 handshake_failed", "later": "1.0.0 attached"}
    h.comes_to(6, **refused)
    h.looks(h.installed.look)
    h.comes_to(1, **refused)
    time.sleep(0.2)
    assert times_started(silent) == 1, "no later look starts it"

    h.looks(h.installed.refresh)
    until(lambda: times_started(silent) == 2, 5)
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
    until(lambda: times_started(broken) == 2, 5, lambda: "one that is enabled is tried again")


# TEST25334: a cartridge that greeted once and could not be started for a call stays
# refused, with why, whatever its host looks at: a later look, another cartridge's
# greeting, another refusal and its end. Only a person's word tries it again, and that
# starts it at once, with no call: Refresh every such cartridge, enabling one that one.
# One that is refused for another reason at that moment is not started. Until that
# start has ended it stays refused and its calls are kept; then it is used, or refused
# anew.
def test_25334_a_failed_start_is_said_until_a_person_has_it_tried_again(tmp_path, host_of_installed):
    policy = _NamedPolicy()
    h = host_of_installed(tmp_path / "root", policy, limit=10.0)
    works, goes = tmp_path / "works", tmp_path / "goes"
    works.touch()
    goes.touch()
    steps = f"need {works}\nawait {goes}"
    cart, other = h.place("cart", "1.0.0", steps), h.place("other", "1.0.0", steps)
    h.looks(h.installed.look)
    h.comes_to(8, cart="1.0.0 attached", other="1.0.0 attached")

    def why(cartridge_id):
        for record in h.host.announcement()["installed_cartridges"]:
            if record["id"] == cartridge_id:
                return record.get("attachment_error", {}).get("message")

    works.unlink()
    for directory in (cart, other):
        told = h.answers(_address_in(directory))
        assert told.error_code() == "CARTRIDGE_UNAVAILABLE"
        assert "ended while starting (exit code 3)" in told.error_message()
    said = why("cart")
    assert "ended while starting (exit code 3)" in said

    def started():
        return times_started(cart), times_started(other)

    def stays_refused(when):
        assert (h.stands()["cart"], why("cart")) == ("1.0.0 handshake_failed", said), when
        told = h.answers(_address_in(cart))
        assert (told.error_code(), told.error_message()) == ("CARTRIDGE_UNAVAILABLE", said), when
        assert started() == (2, 2), when

    works.touch()  # it would start now
    h.looks(h.installed.look)
    stays_refused("a later look")
    h.place("beside", "1.0.0")
    h.looks(h.installed.look)
    until(lambda: h.stands().get("beside") == "1.0.0 attached", 8)
    stays_refused("the end of another's greeting")
    policy.is_unlisted = "cart"
    h.looks(h.installed.policy_changed)
    until(lambda: h.stands()["cart"] == "1.0.0 not_listed", 5)
    policy.is_unlisted = ""
    h.looks(h.installed.policy_changed)
    until(lambda: h.stands()["cart"] != "1.0.0 not_listed", 5)
    stays_refused("the end of another refusal")

    works.unlink()
    policy.is_disabled = "other"
    h.looks(h.installed.policy_changed)
    until(lambda: h.stands()["other"] == "1.0.0 disabled", 5)
    h.looks(h.installed.refresh)
    until(lambda: times_started(cart) == 3, 5, lambda: "Refresh starts the one, with no call")
    assert h.answers(_address_in(cart)).error_message() == said, "it is refused anew"
    assert h.stands()["other"] == "1.0.0 disabled"
    assert started() == (3, 2), "one that is refused for another reason is not started"
    policy.is_disabled = ""
    h.looks(h.installed.policy_changed)
    until(lambda: times_started(other) == 3, 5, lambda: "one that is enabled is started, with no call")
    told = h.answers(_address_in(other))
    assert "ended while starting (exit code 3)" in told.error_message(), "it is refused anew"
    assert h.stands()["other"] == "1.0.0 handshake_failed"
    assert started() == (3, 3), "enabling one tries that one alone"

    works.touch()
    goes.unlink()
    h.looks(h.installed.refresh)
    until(lambda: started() == (4, 4), 5, lambda: "Refresh starts both, with no call")
    refused = ("1.0.0 handshake_failed", said)
    assert (h.stands()["cart"], why("cart")) == refused, "it stays refused until that start has ended"
    kept = h.call_at(_address_in(cart))
    h.looks(h.installed.look)
    time.sleep(0.2)
    assert (h.stands()["cart"], why("cart")) == refused
    goes.touch()
    end = h.ends.get(timeout=15 * PACE)
    assert end.id == kept
    assert end.frame_type == FrameType.END, f"a call that came meanwhile was kept: {end.error_message()}"
    h.comes_to(8, cart="1.0.0 attached", other="1.0.0 attached", beside="1.0.0 attached")
    assert started() == (4, 4), "one start each"


# TEST25257: an update that is slow to greet, or never does, takes nothing away: the
# version before is called until the update is decided.
def test_25257_the_version_before_is_called_until_its_update_is_decided(tmp_path, host_of_installed):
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

    h.place("cart", "3.0.0", "hang")
    h.looks(h.installed.look)
    h.serves(second)
    assert h.stands() == {"cart": "2.0.0 attached"}
    h.comes_to(8, cart="3.0.0 handshake_failed")


# TEST25258: an update whose former has no files left, its folder gone or holding
# other bytes. A process the former has serves on; once it has ended, a call is told
# that it is being replaced, and the new bytes are not started under its name. With
# no process to begin with, the update is held back at once.
@pytest.mark.parametrize("runs", [True, False])
@pytest.mark.parametrize("gone", [True, False])
def test_25258_nothing_is_started_from_a_folder_that_holds_other_files(tmp_path, host_of_installed, gone, runs):
    h = host_of_installed(tmp_path)
    directory = h.place("cart", "1.0.0")
    former = _address_in(directory)
    h.looks(h.installed.look)
    h.comes_to(3, cart="1.0.0 attached")
    if runs:
        h.serves(former)
    started = times_started(directory)
    if gone:
        shutil.rmtree(directory)
    updated = h.place("cart", "2.0.0" if gone else "1.0.0", "hang")
    h.looks(h.installed.look)
    if not runs:
        h.comes_to(1, cart=f"{updated.name} awaits_greeting")
        return
    h.serves(former)
    assert h.stands() == {"cart": "1.0.0 attached"}
    until(lambda: times_started(updated) == (1 if gone else started + 1), 5, lambda: "the update is being greeted")

    h.end_process(former)
    told = h.answers(former)
    assert (told.error_code(), told.attribution_class()) == ("CARTRIDGE_UNAVAILABLE", AttributionClass.ENVIRONMENT)
    assert told.error_message() == "cart 1.0.0 is being replaced by an update. Try again in a moment."
    greeted = 0 if gone else 1
    assert times_started(directory) == started + greeted, "nothing is started under the former's name"


# TEST25259: what a cartridge said is kept over a restart of its host: it is attached
# without being started, and one that is disabled is named for what it can do. One
# that did not greet is tried again.
def test_25259_a_known_cartridge_is_attached_after_a_restart_without_a_process(tmp_path, host_of_installed):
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
    assert [times_started(each) for each in (sound, disabled, broken)] == [1, 1, 2]


# TEST25254: greetings are kept for the next process, in the form every language
# reads and writes. Two that keep theirs in one file lose none of the other's; why one
# did not greet is kept until it is to be tried again; and what is not installed any
# more is dropped.
def test_25254_greetings_are_kept_for_the_next_process(tmp_path):
    data = tmp_path / "data"
    groups = cap_groups_of(CAP_IDENTITY)
    known, script = GreetingKey("aa", "cart", None), GreetingKey("aa", "cart.py", "/usr/bin/python3")
    silent = GreetingKey("bb", "cart", None)
    one, other = Greetings(data), Greetings(data)
    one.keep(known, KeptGreeting(cap_groups=groups))
    other.keep(script, KeptGreeting(cap_groups=groups))
    one.keep(silent, KeptGreeting(failed=CartridgeAttachmentError(Kind.HANDSHAKE_FAILED, "it said nothing", 7)))
    following = Greetings(data)
    assert following._kept == one._kept
    assert len(following._kept) == 3
    assert following.declared("aa") == [CAP_IDENTITY]
    assert following.declared("bb") == []

    assert json.loads((data / GREETINGS_FILE).read_text()) == {"format": 1, "greetings": [
        {"sha256": "aa", "entry": "cart", "interpreter": None, "greeted": {"cap_groups": groups}},
        {"sha256": "aa", "entry": "cart.py", "interpreter": "/usr/bin/python3", "greeted": {"cap_groups": groups}},
        {"sha256": "bb", "entry": "cart", "interpreter": None, "failed": {"message": "it said nothing", "at_unix_seconds": 7}},
    ]}
    assert len(list(data.iterdir())) == 1, "nothing is left beside it"

    following.forget_failures()
    assert Greetings(data).of(silent) is None
    following.retain({"bb"})
    assert Greetings(data)._kept == {}


# TEST25255: a file of greetings that cannot be read is begun anew.
@pytest.mark.parametrize("unreadable", [
    "", "{", '{"format": 2, "greetings": []}', '{"format": 1, "greetings": [{"sha256": "a", "entry": "b", "interpreter": null}]}',
])
def test_25255_a_file_of_greetings_that_cannot_be_read_is_begun_anew(tmp_path, unreadable):
    (tmp_path / GREETINGS_FILE).write_text(unreadable)
    greetings = Greetings(tmp_path)
    assert greetings._kept == {}
    greetings.keep(GreetingKey("aa", "cart", None), KeptGreeting(cap_groups=cap_groups_of(CAP_IDENTITY)))
    assert len(Greetings(tmp_path)._kept) == 1


# TEST25265: a cartridge that writes in its own folder as it is started, a cache or a
# log, is known by the bytes the folder has after its greeting, whether it greeted or
# not: no look starts it again. Where an update lands in the folder during the
# greeting, what was said is not taken for the update's: the host looks again by
# itself.
def test_25265_a_cartridge_that_writes_in_its_folder_greets_once(tmp_path, host_of_installed):
    h = host_of_installed(tmp_path)

    def writes(cartridge_id, then=""):
        log = h.tree / cartridge_id / "1.0.0" / "log"
        return h.place(cartridge_id, "1.0.0", f"log {log}\n{then}")

    sound, broken = writes("sound"), writes("broken", "exit 3")
    h.looks(h.installed.look)
    want = {"sound": "1.0.0 attached", "broken": "1.0.0 handshake_failed"}
    h.comes_to(6, **want)
    for _ in range(2):
        h.looks(h.installed.look)
        h.comes_to(1, **want)
    h.serves(_address_in(sound))  # by the bytes it has now
    time.sleep(0.2)
    assert (times_started(sound), times_started(broken)) == (2, 1), "greeted once; and one call"
    discover_cartridges(tmp_path, _nightly_dev_identity(), DiscoveryPolicy(), h.installed._greetings)
    assert times_started(broken) == 1, "nor does a command"

    updated = h.place("updated", "1.0.0", "sleep 2")
    h.looks(h.installed.look)
    until(lambda: times_started(updated) == 1, 5)
    before = hash_cartridge_directory(updated)
    h.place("updated", "1.0.0")  # nobody tells the host
    h.comes_to(8, **want, updated="1.0.0 attached")
    h.serves(_address_in(updated))
    assert h.installed._greetings.of(GreetingKey(before, ENTRY, None)) is None
    assert times_started(updated) == 3, "two greetings and a call"


# TEST25310: a cartridge that writes a new file in its folder as it starts, and takes
# longer to greet than several looks, and writes again, is started once: it is the installation that is
# under way, whatever bytes a look finds there meanwhile. A sound one installed
# meanwhile is used at once. So it is with one that never greets.
@pytest.mark.parametrize("then, comes_to", [("sleep 4\nlog {late}", "1.0.0 attached"), ("hang", "1.0.0 handshake_failed")])
def test_25310_a_cartridge_that_writes_as_it_greets_is_started_once(
    tmp_path, host_of_installed, monkeypatch, then, comes_to
):
    h = host_of_installed(tmp_path, limit=7.0)
    directory = h.place("writes", "1.0.0")
    h.place("writes", "1.0.0", f"log {directory / 'new'}\n" + then.format(late=directory / "late"))
    before = hash_cartridge_directory(directory)
    h.looks(h.installed.look)
    until(lambda: hash_cartridge_directory(directory) != before, 5)
    h.place("sound", "1.0.0")
    for _ in range(4):
        h.looks(h.installed.look)
        h.comes_to(3, writes="1.0.0 awaits_greeting", sound="1.0.0 attached")
        assert len(h.installed._greeter._under_way) == 1, "one place"
    assert times_started(directory) == 1

    # One more look reads the folder now, and has done so only when the greeting has
    # ended.
    def read_early(*where):
        found = look(*where)
        until(lambda: not h.installed._greeter._under_way, 15)
        return found

    monkeypatch.setattr(installed_cartridges, "look", read_early)
    h.installed.look()
    monkeypatch.undo()
    h.comes_to(10, writes=comes_to, sound="1.0.0 attached")
    h.looks(h.installed.look)
    h.comes_to(1, writes=comes_to, sound="1.0.0 attached")
    assert times_started(directory) == 1, "one process"
    assert h.installed._greeter._under_way == []


# TEST25311: an installation that lands in the folder while the one before it is being
# greeted is another: it is started at once and used, and the end of the other decides
# nothing of it and keeps nothing.
def test_25311_an_installation_that_lands_while_another_greets_waits_for_nothing(tmp_path, host_of_installed):
    h = host_of_installed(tmp_path, limit=5.0)
    hangs = tmp_path / "hangs"
    directory = h.place("cart", "1.0.0", f"log {hangs}\nhang")
    h.looks(h.installed.look)
    until(hangs.exists, 5)
    before = hash_cartridge_directory(directory)
    h.place("cart", "1.0.0")
    h.looks(h.installed.look)
    h.comes_to(3, cart="1.0.0 attached")
    assert len(h.installed._greeter._under_way) == 1, "the one before it is still being greeted"

    until(lambda: not h.installed._greeter._under_way, 10)
    time.sleep(0.3)
    assert h.stands() == {"cart": "1.0.0 attached"}
    assert h.installed._greetings.of(GreetingKey(before, ENTRY, None)) is None
    assert times_started(directory) == 2


# TEST25316: a cartridge that writes a new file beside itself as it is called is the one
# it was: several looks find it at the same address, with its one process, and greet
# nothing. After its process has ended a call starts it again, also while an update is
# being greeted. A new host on the same data attaches it without a start. Another
# program put in place under the same record is another cartridge. One that did not
# greet is not carried over: with other bytes it is tried again.
def test_25316_a_cartridge_that_writes_beside_itself_later_is_the_one_it_was(tmp_path, host_of_installed):
    root, data = tmp_path / "root", tmp_path / "data"
    h = host_of_installed(root, greetings=Greetings(data))
    directory = h.tree / "cart" / "1.0.0"
    h.place("cart", "1.0.0", f"calls {directory / 'calls'}")
    broken = h.place("broken", "1.0.0", "exit 3")
    h.looks(h.installed.look)
    stands = {"cart": "1.0.0 attached", "broken": "1.0.0 handshake_failed"}
    h.comes_to(6, **stands)
    address = _address_in(directory)

    def same():
        for _ in range(3):
            h.serves(address)
            assert hash_cartridge_directory(directory) != address.sha256, "it has written"
            h.looks(h.installed.look)
            h.comes_to(2, **stands)
            assert h.address_of("cart") == address, "at the same address"

    same()
    assert times_started(directory) == 2, "one greeting, one process"
    h.end_process(address)
    same()
    assert times_started(directory) == 3, "a call starts it again"

    assert times_started(broken) == 1
    (broken / "late").write_text("late")
    h.looks(h.installed.look)
    until(lambda: times_started(broken) == 2, 5, lambda: "one that did not greet is tried again")

    update = h.place("cart", "2.0.0", "hang")
    h.looks(h.installed.look)
    until(lambda: times_started(update) == 1, 5)
    h.serves(address)
    h.end_process(address)
    h.serves(address)
    assert times_started(directory) == 4, "its folder holds it, beside an update"
    shutil.rmtree(update)
    h.looks(h.installed.look)
    h.comes_to(2, **stands)
    h.serves(address)
    assert times_started(directory) == 4, "and after the update is gone"
    h.looks(h.installed.look)
    h.installed.close()

    h = host_of_installed(root, greetings=Greetings(data))
    h.looks(h.installed.look)
    h.comes_to(6, **stands)
    assert times_started(directory) == 4, "known, and not started"
    address = _address_in(directory)
    h.serves(address)

    with open(directory / ENTRY, "a") as launcher:
        launcher.write("\n")
    h.looks(h.installed.look)
    until(lambda: times_started(directory) == 6, 5, lambda: "another program is greeted")
    until(lambda: h.address_of("cart") not in (None, address), 6, lambda: "and is another")


# TEST25317: what is kept while the file of greetings cannot be written is held, each
# beside the others, and what is dropped is gone; once the file can be written it is all
# in it.
def test_25317_greetings_are_held_while_their_file_cannot_be_written(tmp_path, monkeypatch):
    said = KeptGreeting(cap_groups=cap_groups_of(CAP_IDENTITY))
    keys = {each: GreetingKey(each, "cart", None) for each in "abcde"}
    greetings = Greetings(tmp_path)
    greetings.keep(keys["a"], said)
    before = (tmp_path / GREETINGS_FILE).read_text()

    def full(*_):
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    monkeypatch.setattr(os, "replace", full)
    for each in "bcd":
        greetings.keep(keys[each], said)
    greetings.forget(keys["b"])
    assert (tmp_path / GREETINGS_FILE).read_text() == before
    assert set(greetings._kept) == {keys["a"], keys["c"], keys["d"]}

    monkeypatch.undo()
    greetings.keep(keys["e"], said)
    assert set(Greetings(tmp_path)._kept) == set(greetings._kept) == {keys[each] for each in "acde"}


# TEST25318: a cartridge that is disabled, or gone, while it waits for its turn to be
# greeted is not started when its turn comes, and those that wait with it are. It is
# greeted once it is enabled again. A host that has closed starts none that waits.
def test_25318_a_cartridge_that_waits_no_more_for_its_greeting_is_not_started(tmp_path, host_of_installed):
    policy = _NamedPolicy()
    h = host_of_installed(tmp_path, policy, limit=4.0)
    stands = {}

    def fills(name):
        """Have every place taken by a cartridge that says nothing."""
        ids = [f"{name}{at}" for at in range(_TOGETHER)]
        silent = [h.place(each, "1.0.0", "hang") for each in ids]
        stands.update({each: "1.0.0 handshake_failed" for each in ids})
        h.looks(h.installed.look)
        until(lambda: all(times_started(each) == 1 for each in silent), 3)

    def under_way():
        return len(h.installed._greeter._under_way)

    fills("silent")
    disabled, former = h.place("disabled", "1.0.0"), h.place("updated", "1.0.0")
    h.place("waits", "1.0.0")
    h.looks(h.installed.look)
    policy.is_disabled = "disabled"
    h.looks(h.installed.policy_changed)
    h.place("updated", "2.0.0")
    h.looks(h.installed.look)
    assert under_way() == _TOGETHER + 4, "the places are taken still"
    stands.update(disabled="1.0.0 disabled", updated="2.0.0 attached", waits="1.0.0 attached")
    h.comes_to(10, **stands)
    until(lambda: under_way() == 0, 5)
    assert times_started(disabled) == 0, "disabled"
    assert times_started(former) == 0, "another version is taken"

    policy.is_disabled = ""
    h.looks(h.installed.policy_changed)
    stands["disabled"] = "1.0.0 attached"
    h.comes_to(5, **stands)

    fills("more")
    closed = h.place("closed", "1.0.0")
    h.looks(h.installed.look)
    h.installed.close()
    until(lambda: under_way() == 0, 10)
    assert times_started(closed) == 0, "its host has closed"


# TEST25324: a copy of a cartridge in a folder of another name has its address, and
# takes nothing of it: a cartridge that is disabled while it serves a call is stopped at
# once and says that it is disabled, its copy says that it is one, and both are
# announced, whichever folder comes first.
@pytest.mark.parametrize("copied", ["a-copy", "z-copy"])
def test_25324_a_cartridge_and_its_copy_are_each_refused_for_their_own_reason(tmp_path, host_of_installed, copied):
    policy = _NamedPolicy()
    h = host_of_installed(tmp_path, policy)
    directory = h.place("cart", "1.0.0")
    shutil.copytree(directory, h.tree / copied / "1.0.0")

    def said():
        records = h.host.announcement()["installed_cartridges"]
        return sorted(f"{each['id']} {each.get('attachment_error', {}).get('kind', 'attached')}" for each in records)

    h.looks(h.installed.look)
    until(lambda: said() == ["cart attached", "cart duplicate"], 5, said)
    address = _address_in(directory)
    h.serves(address)

    begun = identity_probe_frames(MessageId.new_uuid(), MessageId(7))[0]
    address.stamp(begun)
    h.writer.write(begun)
    until(lambda: len(h.host.incoming_rxids) == 1, 5, lambda: "it serves a call")
    policy.is_disabled = "cart"
    h.looks(h.installed.policy_changed)
    assert h.ends.get(timeout=5 * PACE).id == begun.id, "stopped at once"
    assert not h.handle.runs(address)
    assert said() == ["cart disabled", "cart duplicate"]
