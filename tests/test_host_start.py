"""A host starting, keeping the calls of, refusing and stopping its cartridges
(``hosted.py``), and discovery's policy. Where the start itself is what is tested
the cartridge is a process: a stand-in (``stand_in.py``)."""

import dataclasses
import os
import queue
import shutil
import socket
import sys
import threading
import time

import pytest

from capdag.bifaci import launch
from capdag.bifaci.cartridge_address import CartridgeAddress
from capdag.bifaci.cartridge_discovery import (
    DiscoveredCartridgeDirectory,
    DiscoveryPolicy,
    Greetings,
    Listed,
    NoAnswer,
    NotListed,
    discover_cartridges,
    probe_cartridge_cap_groups,
)
from capdag.bifaci.cartridge_json import hash_cartridge_directory
from capdag.bifaci.cartridge_repo import CARTRIDGE_REGISTRY_VERSION, CartridgeChannel
from capdag.bifaci.frame import AttributionClass, CancelReason, Frame, FrameType, MessageId
from capdag.bifaci.host_runtime import RETIRE_DRAIN_TIMEOUT_SECONDS, CartridgeHost, Roster
from capdag.bifaci.hosted import CartridgeStart, StartSpec, start_hosted
from capdag.bifaci.io import FrameReader, FrameWriter, identity_probe_frames
from capdag.bifaci.policy import HostPolicy, NetworkPolicy
from capdag.bifaci.relay_switch import CartridgeAttachmentErrorKind
from tests.charter_fixtures import CARTRIDGES_ANCHOR, CARTRIDGES_SLUG, cartridges_charter, store_test_charter
from tests import stand_in
from tests.stand_in import PACE, times_started
from tests.host_fixtures import call_to, driven_host, end_call, given, refused_as, runs, spec_of, start_ends

CAP_IDENTITY = "cap:effect=none"
Kind = CartridgeAttachmentErrorKind


def _stand_in(tmp_path, cartridge_id, how, before=""):
    directory = tmp_path / cartridge_id
    entry = stand_in.place(directory, how, before)
    return spec_of(cartridge_id, directory, hash_cartridge_directory(directory), entry, caps=(CAP_IDENTITY,))


class _RelayedHost:
    """A host that runs, with a test at the other end of its relay."""

    def __init__(self, *specs, host=None):
        self.host = host or CartridgeHost()
        if host is None:
            self.host.take_roster(Roster(attached=list(specs)))
        self.handle = self.host.process_handle()
        self._socks = socket.socketpair()
        ours, theirs = self._socks
        self.writer = FrameWriter(ours.makefile("wb"))
        self.ends = queue.Queue()
        self._runs = threading.Thread(target=self.host.run, args=(theirs.makefile("rb"), theirs.makefile("wb")), daemon=True)
        self._runs.start()
        threading.Thread(target=self._read, args=(FrameReader(ours.makefile("rb")),), daemon=True).start()
        self.writer.write(Frame.policy(HostPolicy(NetworkPolicy.FULL)))

    def _read(self, reader):
        try:
            while (frame := reader.read()) is not None:
                if frame.frame_type.is_terminal():
                    self.ends.put(frame)
        except Exception:
            pass

    def call(self, spec):
        return self.call_at(spec.address())

    def call_at(self, target):
        rid = MessageId.new_uuid()
        frames = identity_probe_frames(rid, MessageId(time.monotonic_ns()))
        target.stamp(frames[0])
        for frame in frames:
            self.writer.write(frame)
        return rid

    def close(self):
        self._socks[0].shutdown(socket.SHUT_RDWR)
        self._runs.join(timeout=5 * PACE)
        assert not self._runs.is_alive(), "a host ends when its relay closes"


@pytest.fixture
def relayed():
    hosts = []

    def start(*specs):
        hosts.append(_RelayedHost(*specs))
        return hosts[-1]

    yield start
    for host in hosts:
        host.close()


# TEST25156: a start that takes long holds up no other cartridge of its host:
# another one answers while it goes on, and the call that waited is answered once
# it has started.
def test_25156_another_cartridge_answers_while_one_starts_for_long(tmp_path, relayed):
    gate = tmp_path / "gate"
    slow = _stand_in(tmp_path, "slow", "serves", f"await {gate}")
    quick = _stand_in(tmp_path, "quick", "serves")
    relay = relayed(slow, quick)
    waited = relay.call(slow)
    answered = relay.call(quick)
    assert relay.ends.get(timeout=15 * PACE).id == answered, "the other cartridge is answered while the first still starts"
    assert relay.ends.empty()
    gate.touch()
    second = relay.ends.get(timeout=15 * PACE)
    assert (second.id, second.frame_type) == (waited, FrameType.END), second.error_message()


# TEST25157: a cartridge that greets its host and then does not pass the identity
# check is refused at its start, with what was wrong, and the call that started it
# is told.
def test_25157_a_cartridge_with_a_wrong_echo_is_refused_at_its_start(tmp_path, relayed):
    spec = _stand_in(tmp_path, "garbled", "garbles")
    relay = relayed(spec)
    called = relay.call(spec)
    told = relay.ends.get(timeout=15 * PACE)
    assert (told.id, told.error_code()) == (called, "CARTRIDGE_REFUSED")
    assert "identity verification failed" in told.error_message()
    [said] = relay.host.announcement()["installed_cartridges"]
    assert said["attachment_error"]["kind"] == Kind.IDENTITY_REJECTED.value
    assert said["attachment_error"]["message"] == told.error_message()
    assert said["declared_caps"] == [CAP_IDENTITY]

    # Within one picture it is not started again.
    relay.call(spec)
    assert relay.ends.get(timeout=5 * PACE).error_code() == "CARTRIDGE_REFUSED"
    assert times_started(tmp_path / "garbled") == 1


# TEST25158: a cartridge disabled while it starts is stopped when the start ends,
# and stays disabled; the calls that waited are told why.
def test_25158_a_cartridge_disabled_while_it_starts_stays_disabled(tmp_path, relayed):
    gate = tmp_path / "gate"
    spec = _stand_in(tmp_path, "slow", "serves", f"await {gate}")
    relay = relayed(spec)
    called = relay.call(spec)
    relay.handle.sync_roster(Roster(refused=[refused_as(spec, Kind.DISABLED)]))
    deadline = time.monotonic() + 5
    while "attachment_error" not in relay.host.announcement()["installed_cartridges"][0]:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    gate.touch()

    told = relay.ends.get(timeout=15 * PACE)
    assert (told.id, told.error_code(), told.error_message()) == (called, "CARTRIDGE_REFUSED", "refused as disabled")
    [said] = relay.host.announcement()["installed_cartridges"]
    assert said["attachment_error"]["kind"] == Kind.DISABLED.value
    assert not said["runtime_stats"]["running"]


# TEST25159: a cartridge that could not be started stays refused, with why, when its
# host looks again, and is not started; one refused for another reason is used again
# as soon as a look finds that it may be. Told to try it again the host starts that one,
# unless its folder holds an update's files by now.
def test_25159_a_look_lifts_a_refusal_and_never_a_failed_start(tmp_path, relayed):
    mended = tmp_path / "is-mended"
    spec = _stand_in(tmp_path, "mended", "serves", f"need {mended}")
    relay = relayed(spec)
    relay.call(spec)
    told = relay.ends.get(timeout=15 * PACE)
    assert told.error_code() == "CARTRIDGE_UNAVAILABLE"
    assert "ended while starting (exit code 3)" in told.error_message()

    mended.touch()
    other = _stand_in(tmp_path, "other", "serves")
    relay.handle.sync_roster(Roster(attached=[spec], refused=[refused_as(other, Kind.NOT_LISTED)]))
    relay.call(other)
    assert relay.ends.get(timeout=5 * PACE).error_message() == "refused as not_listed"
    relay.handle.sync_roster(Roster(attached=[spec, other]))
    relay.call(spec)
    again = relay.ends.get(timeout=15 * PACE)
    assert (again.error_code(), again.error_message()) == ("CARTRIDGE_UNAVAILABLE", told.error_message()), "it is told the same"
    assert times_started(tmp_path / "mended") == 1, "no look has it started"
    relay.call(other)
    ended = relay.ends.get(timeout=15 * PACE)
    assert ended.frame_type == FrameType.END, ended.error_message()

    relay.handle.sync_roster(Roster(attached=[dataclasses.replace(spec, files_gone=True), other]))
    relay.handle.try_again(spec.address())
    relay.handle.sync_roster(Roster(attached=[spec, other]))
    relay.handle.try_again(other.address())
    relay.call(spec)
    assert relay.ends.get(timeout=15 * PACE).error_message() == told.error_message(), "neither of these starts it"
    relay.handle.try_again(spec.address())
    relay.call(spec)
    ended = relay.ends.get(timeout=15 * PACE)
    assert ended.frame_type == FrameType.END, ended.error_message()
    assert times_started(tmp_path / "mended") == 2


# TEST25160: the same version installed again with other bytes is another
# cartridge: it is addressed by its own identity, and the old one finishes the
# call it serves.
def test_25160_the_same_version_with_other_bytes_is_another_cartridge():
    host, out = driven_host(spec_of())
    runs(host, 0, out)
    busy = call_to(host, 0, out)
    out.take()
    again = spec_of(sha256="b" * 64)
    host._sync_roster(Roster(attached=[again]))

    said, errs = out.take()
    assert errs == []
    [record] = said.installed_cartridges
    assert record.sha256 == again.sha256
    assert not record.runtime_stats.running, "the new one has its own process"
    old, new = host._cartridges
    assert old.running, "the old one finishes"
    call_to(host, 1, out)
    assert new.starting, "a call of the new one starts the new one"
    end_call(host, 0, busy, out)
    assert not old.running


# TEST25161: the rest of the frames of a call the host refused are stragglers of a
# call that has ended, never counted as lost. One the host refused without ever
# taking it up tells why as well.
def test_25161_the_frames_of_a_refused_call_are_not_counted_as_lost():
    host, out = driven_host(spec_of())
    never = spec_of("never", "/never")
    host._sync_roster(Roster(refused=[refused_as(spec_of(), Kind.NOT_LISTED), refused_as(never, Kind.MANIFEST_INVALID)]))
    out.take()
    nobody = CartridgeAddress(None, CartridgeChannel.RELEASE, "nobody", "1.0.0", "aa")
    for target in (spec_of().address(), never.address(), nobody):
        frames = identity_probe_frames(MessageId.new_uuid(), MessageId(9))
        target.stamp(frames[0])
        for frame in frames:
            host._handle_relay_frame(frame, out)
    _, errs = out.take()
    assert [err.error_code() for err in errs] == ["CARTRIDGE_REFUSED", "CARTRIDGE_UNAVAILABLE", "CARTRIDGE_NOT_FOUND"]
    assert [err.error_message() for err in errs[:2]] == ["refused as not_listed", "refused as manifest_invalid"]
    stats = host.announcement()["host_protocol_stats"]
    assert stats["drops"]["total"] == 0
    assert stats["stragglers"]["total"] == 12, "four frames of each"


# TEST25162: a call kept for its cartridge's start is cancelled: it ends with the
# cancel's terminal and is never delivered, and the start goes on for the others,
# which are delivered in order. A cancel and the closing of a live input reach a
# running cartridge, and what the request had asked of others is cancelled too.
# Calls that end with their cartridge end in their flow's order.
def test_25162_a_kept_call_that_is_cancelled_is_never_delivered():
    host, out = driven_host(spec_of())

    def says(frame, call):
        frame.routing_id = call.routing_id
        host._handle_relay_frame(frame, out)

    first, cancelled, last = (call_to(host, 0, out) for _ in range(3))
    out.take()
    says(Frame.cancel(cancelled.id, CancelReason.unattributed()), cancelled)
    _, [err] = out.take()
    assert (err.id, err.error_code()) == (cancelled.id, "CANCELLED")
    assert host._cartridges[0].starting, "the start goes on"

    process = start_ends(host, 0)
    peer = Frame.req(MessageId.new_uuid(), "cap:peer", b"", "text/plain")
    peer.meta = {"parent_rid": last.id.as_bytes()}
    peer.seq = 5
    host._handle_cartridge_frame(0, peer, out)
    out.take()
    says(Frame.close_stream(first.id), first)
    says(Frame.cancel(last.id, CancelReason.unattributed()), last)
    assert [f.id for f in out.frames if f.frame_type == FrameType.CANCEL] == [peer.id]
    names = {first.id: "first", cancelled.id: "cancelled", last.id: "last"}
    assert [(f.frame_type, names.get(f.id)) for f in given(process)] == [
        (FrameType.POLICY, None),
        (FrameType.REQ, "first"), (FrameType.END, "first"), (FrameType.REQ, "last"), (FrameType.END, "last"),
        (FrameType.CLOSE_STREAM, "first"), (FrameType.CANCEL, "last"),
    ]

    out.take()
    says(Frame.cancel(first.id, CancelReason.unattributed(force_kill=True)), first)
    assert not host._cartridges[0].running, "a cancel that says so kills the process"
    _, errs = out.take()
    assert {err.id: err.seq for err in errs} == {first.id: 0, last.id: 0, peer.id: 6}, (
        "and every call it served or had made ends, after what was sent of it"
    )


# TEST25163: a host that joins before its first look at what is installed has
# ended says so, and says that it has looked with its first roster, an empty one
# too.
def test_25163_a_host_says_whether_it_has_looked():
    host = CartridgeHost.awaiting_discovery()
    assert host.announcement()["discovered"] is False
    host.take_roster(Roster())
    assert host.announcement()["discovered"] is True
    assert CartridgeHost().announcement()["discovered"] is True, "one given its cartridges by its builder waits for no look"


@dataclasses.dataclass
class _NamedPolicy(DiscoveryPolicy):
    """Refuses the cartridges it names."""

    is_quarantined: str = ""
    is_disabled: str = ""
    is_held: str = ""
    is_unlisted: str = ""

    def quarantined(self, cartridge, entry_point):
        return "it brought its host down" if cartridge.id == self.is_quarantined else None

    def disabled(self, cartridge):
        return "disabled" if cartridge.id == self.is_disabled else None

    def listing(self, cartridge):
        if cartridge.id == self.is_held:
            return NoAnswer("its registry has not been asked yet")
        return NotListed("its registry does not list it") if cartridge.id == self.is_unlisted else Listed()


# TEST25164: discovery starts only what nothing refuses or holds back, and never
# one that has greeted with these bytes; a copy of an installed cartridge under a
# folder of another name is refused, and the one it is a copy of runs.
def test_25164_discovery_starts_only_what_may_be_used_and_has_not_greeted(tmp_path):
    from tests.test_cartridge_discovery import _dev_cartridge_json, _nightly_dev_identity

    tree = tmp_path / "dev" / f"v{CARTRIDGE_REGISTRY_VERSION}" / "nightly"

    def place(cartridge_id, note):
        directory = tree / cartridge_id / "1.0.0"
        stand_in.place(directory, "serves", f"# {note}")
        declared = _dev_cartridge_json("nightly", 1).replace('"entry":"cart"', f'"entry":"{stand_in.ENTRY}"')
        (directory / "cartridge.json").write_text(declared.replace('"name":"cart"', f'"name":"{cartridge_id}"'))
        assert cartridge_id in (directory / "cartridge.json").read_text()
        return directory

    for each in ("runs", "quarantined", "disabled", "held", "unlisted"):
        place(each, each)
    runs_dir, copied = tree / "runs" / "1.0.0", tree / "copy-of-runs" / "1.0.0"
    shutil.copytree(runs_dir, copied)
    greetings = Greetings()

    def look(policy):
        found = discover_cartridges(tmp_path, _nightly_dev_identity(), policy, greetings, 20.0)
        return {each.version_dir.parent.name: each for each in found}

    policy = _NamedPolicy("quarantined", "disabled", "held", "unlisted")
    found = look(policy)
    assert isinstance(found["runs"], DiscoveredCartridgeDirectory), found["runs"]
    assert found["runs"].sha256 == hash_cartridge_directory(runs_dir)
    for folder, kind in {
        "quarantined": Kind.QUARANTINED, "disabled": Kind.DISABLED, "held": Kind.REGISTRY_UNVERIFIED,
        "unlisted": Kind.NOT_LISTED, "copy-of-runs": Kind.DUPLICATE,
    }.items():
        assert found[folder].error.kind == kind, found[folder]
        assert times_started(tree / folder / "1.0.0") == 0, f"{folder} is never started"
    assert str(runs_dir) in found["copy-of-runs"].error.message
    assert str(copied) in found["copy-of-runs"].error.message
    assert times_started(runs_dir) == 1

    # Looked at again: the one that has greeted is not started, and is known by
    # what it said also when it may no longer be used.
    assert isinstance(look(policy)["runs"], DiscoveredCartridgeDirectory)
    found = look(dataclasses.replace(policy, is_disabled="runs"))
    assert found["runs"].declared_caps == [CAP_IDENTITY]
    assert isinstance(found["disabled"], DiscoveredCartridgeDirectory), "and one enabled again is greeted"
    assert times_started(runs_dir) == 1

    # Other bytes are another cartridge, which has not greeted.
    shutil.rmtree(copied.parent)
    stand_in.place(runs_dir, "serves", "# changed")
    assert isinstance(look(policy)["runs"], DiscoveredCartridgeDirectory)
    assert times_started(runs_dir) == 2


def _place_version(tree, folder, version_folder, cartridge_id, version, registry=None):
    """A cartridge that answers, in a folder, its cartridge.json saying
    ``cartridge_id`` and ``version`` whatever the folder is called."""
    from tests.test_cartridge_discovery import _dev_cartridge_json, _registry_cartridge_json

    directory = tree / folder / version_folder
    stand_in.place(directory, "serves", f"# {cartridge_id}{version}")
    declared = _registry_cartridge_json(registry, "nightly", 1).replace('"entry":"cart"', f'"entry":"{stand_in.ENTRY}"') if registry else _dev_cartridge_json("nightly", 1).replace('"entry":"cart"', f'"entry":"{stand_in.ENTRY}"')
    said = '"name":"cart","version":"1.0.0"'
    assert said in declared
    (directory / "cartridge.json").write_text(
        declared.replace(said, f'"name":"{cartridge_id}","version":"{version}"')
    )
    return directory


# TEST25138: a folder whose name or version is not what its cartridge.json says is
# misplaced and its cartridge never started; the case of the name does not count,
# and where it is a copy of an installed one, that is what is said.
def test_25138_a_folder_that_is_not_what_its_record_says_is_misplaced(tmp_path):
    from tests.test_cartridge_discovery import _nightly_dev_identity

    tree = tmp_path / "dev" / f"v{CARTRIDGE_REGISTRY_VERSION}" / "nightly"
    _place_version(tree, "Cased", "1.0.0", "cased", "1.0.0")
    sound, copied = _place_version(tree, "sound", "1.0.0", "sound", "1.0.0"), tree / "copy" / "1.0.0"
    shutil.copytree(sound, copied)
    refused = {
        "renamed": (_place_version(tree, "renamed", "1.0.0", "other", "1.0.0"), Kind.MISPLACED),
        "moved": (_place_version(tree, "moved", "2.0.0", "moved", "1.0.0"), Kind.MISPLACED),
        "copy": (copied, Kind.DUPLICATE),
    }
    found = discover_cartridges(tmp_path, _nightly_dev_identity(), DiscoveryPolicy(), Greetings(), 20.0)
    by = {each.version_dir.parent.name: each for each in found}
    assert len(by) == 5
    for folder in ("Cased", "sound"):
        assert isinstance(by[folder], DiscoveredCartridgeDirectory), by[folder]
    for folder, (directory, kind) in refused.items():
        assert not isinstance(by[folder], DiscoveredCartridgeDirectory), folder
        assert by[folder].error.kind == kind, by[folder]
        assert str(directory) in by[folder].error.message
        assert times_started(directory) == 0, f"{folder} is never started"


# TEST25139: a version folder with no cartridge.json is no installed version: the
# one beside it goes on running while an installer writes the new one, in a
# registry's folder as in dev's, and the new one is taken once its record is there.
# Where there is no other, the cartridge is refused, its record missing.
@pytest.mark.parametrize("slug", ["dev", CARTRIDGES_SLUG])
def test_25139_a_version_being_written_does_not_cost_the_one_that_works(tmp_path, slug):
    from tests.test_cartridge_discovery import _nightly_dev_identity

    registry = None if slug == "dev" else CARTRIDGES_ANCHOR
    if registry:
        store_test_charter(tmp_path, slug, cartridges_charter(CARTRIDGES_ANCHOR, slug))
    tree = tmp_path / slug / f"v{CARTRIDGE_REGISTRY_VERSION}" / "nightly"
    greetings = Greetings()

    def look():
        (found,) = discover_cartridges(tmp_path, _nightly_dev_identity(), DiscoveryPolicy(), greetings, 20.0)
        return found

    writing = tree / "cart" / "2.0.0"
    stand_in.place(writing, "serves", "# being written")
    alone = look()
    assert alone.error.kind == Kind.MANIFEST_INVALID
    assert "is missing" in alone.error.message and str(writing) in alone.error.message

    _place_version(tree, "cart", "1.0.0", "cart", "1.0.0", registry)
    works = look()
    assert isinstance(works, DiscoveredCartridgeDirectory), works
    assert works.version == "1.0.0"
    assert times_started(writing) == 0

    _place_version(tree, "cart", "2.0.0", "cart", "2.0.0", registry)
    written = look()
    assert isinstance(written, DiscoveredCartridgeDirectory), written
    assert written.version == "2.0.0"


# TEST25168: a script cartridge greets and runs under the interpreter its install
# recorded, and not the one its extension names. Installed again with the same
# bytes and another interpreter, it greets again, a process it has goes on, and its
# next start is under the new one.
@pytest.mark.skipif(sys.platform == "win32", reason="the interpreters are shell scripts")
def test_25168_a_cartridge_runs_under_the_interpreter_its_install_recorded(tmp_path, relayed):
    from tests.test_cartridge_discovery import _dev_cartridge_json, _nightly_dev_identity

    directory = tmp_path / "dev" / f"v{CARTRIDGE_REGISTRY_VERSION}" / "nightly" / "cart" / "1.0.0"
    # A shell script under a Python name: python3 cannot run it.
    stand_in.place(directory, "serves").rename(directory / "cart.py")

    def interpreter(name):
        path = tmp_path / name
        path.write_text(f"#!/bin/sh\necho started >> '{path}.starts'\nexec /bin/sh \"$@\"\n")
        path.chmod(0o755)
        return path

    first, second = interpreter("first"), interpreter("second")
    greetings = Greetings()

    def install(recorded):
        declared = _dev_cartridge_json("nightly", 1).replace('"entry":"cart"', f'"entry":"{stand_in.ENTRY}"')
        said = '"entry":"cart"'
        assert said in declared
        (directory / "cartridge.json").write_text(
            declared.replace(said, f'"entry":"cart.py","interpreter":"{recorded}"')
        )
        roster = Roster.of(discover_cartridges(tmp_path, _nightly_dev_identity(), DiscoveryPolicy(), greetings, 20.0))
        assert len(roster.attached) == 1, roster.refused
        return roster

    def started():
        return times_started(first), times_started(second)

    roster = install(first)
    (spec,) = roster.attached
    assert started() == (1, 0), "it greets"
    install(first)
    assert started() == (1, 0), "and its greeting is remembered"

    relay = relayed(spec)

    def answers():
        relay.call(spec)
        end = relay.ends.get(timeout=15 * PACE)
        assert end.frame_type == FrameType.END, end.error_message()

    answers()
    assert started() == (2, 0), "its host starts it"

    again = install(second)
    assert again.attached[0].sha256 == spec.sha256, "the same bytes"
    assert started() == (2, 1), "it greets under the new one"
    relay.handle.sync_roster(again)
    answers()
    assert started() == (2, 1), "the process it has goes on"

    for roster in (Roster(refused=[refused_as(spec, Kind.DISABLED)]), again):
        relay.handle.sync_roster(roster)
        deadline = time.monotonic() + 5
        while ("attachment_error" in relay.host.announcement()["installed_cartridges"][0]) != bool(roster.refused):
            assert time.monotonic() < deadline, "the host takes the roster"
            time.sleep(0.001)
    answers()
    assert started() == (2, 2), "and it is started under the new one"


# TEST25169: the calls a running cartridge serves, and those it had made, end
# CARTRIDGE_RETIRED when its host stops it because it may no longer be used: one
# disabled at once, one refused otherwise or gone when its time to finish is over.
@pytest.mark.parametrize("kind, why", [
    (Kind.DISABLED, "refused as disabled"),
    (Kind.NOT_LISTED, "refused as not_listed"),
    (None, "no longer in the host's desired roster"),
])
def test_25169_the_calls_of_a_cartridge_its_host_stops_end_as_retired(kind, why):
    host, out = driven_host(spec_of())
    runs(host, 0, out)
    served = call_to(host, 0, out)
    made = Frame.req(MessageId.new_uuid(), "cap:peer", b"", "text/plain")
    host._handle_cartridge_frame(0, made, out)
    out.take()

    host._sync_roster(Roster(refused=[refused_as(spec_of(), kind)] if kind else []))
    _, errs = out.take()
    if kind is not Kind.DISABLED:
        assert errs == [], "it is given time to finish"
        with host._lock:
            host._expire_drains_locked(time.monotonic() + RETIRE_DRAIN_TIMEOUT_SECONDS)
        _, errs = out.take()
    assert not host._cartridges[0].running
    assert {err.id: err.error_code() for err in errs} == {served.id: "CARTRIDGE_RETIRED", made.id: "CARTRIDGE_RETIRED"}
    for err in errs:
        assert err.attribution_class() == AttributionClass.ENVIRONMENT
        assert why in err.error_message() and spec_of().entry_point in err.error_message()


# TEST25130: discovery gives the cartridges in the order of their folders, whatever
# order they were installed in and whichever greets first: a host attaches them in
# this order, and is asked through the first.
def test_25130_discovery_gives_the_cartridges_in_the_order_of_their_folders(tmp_path):
    from tests.test_cartridge_discovery import _nightly_dev_identity

    tree = tmp_path / "dev" / f"v{CARTRIDGE_REGISTRY_VERSION}" / "nightly"
    for cartridge_id in ("delta", "bravo", "echo", "alpha", "charlie"):
        directory = _place_version(tree, cartridge_id, "1.0.0", cartridge_id, "1.0.0")
        if cartridge_id == "alpha":
            stand_in.place(directory, "serves", "sleep 0.5")
        if cartridge_id == "bravo":
            (directory / "cartridge.json").write_text("{")
    found = discover_cartridges(tmp_path, _nightly_dev_identity(), DiscoveryPolicy(), Greetings(), 20.0)
    assert [each.id for each in found] == ["alpha", "bravo", "charlie", "delta", "echo"]
    assert [spec.id for spec in Roster.of(found).attached] == ["alpha", "charlie", "delta", "echo"]


# TEST25132: no greeting and no start waits longer than its time for a cartridge,
# whatever it does: one that heeds no request to end, and one that left a process
# running that holds its output, its error output or both, whether it hangs, fails or
# greets. What it wrote by then is quoted, and what it left in its process group ends
# with it.
@pytest.mark.parametrize("holds, does, comes_to", [
    ("none", "stubborn", "hangs"),
    ("both", "hang", "hangs"),
    ("err", "hang", "hangs"),
    ("out", "hang", "hangs"),
    ("err", "exit 3", "fails"),
    ("err", "", "greets"),
])
def test_25132_what_a_cartridge_leaves_running_holds_nothing_up(tmp_path, holds, does, comes_to):
    in_group, away = tmp_path / "in group", tmp_path / "away"
    steps = [f"leave group {'both' if comes_to == 'hangs' else 'none'} {in_group}", f"leave away {holds} {away}", does]
    if comes_to != "greets":
        steps.insert(0, "say it is broken")
    entry = _stand_in(tmp_path, "leaving", "serves", "\n".join(steps)).entry_point

    limit = (10.0 if comes_to == "greets" else 1.5) * PACE
    began = time.monotonic()
    if comes_to == "greets":
        assert probe_cartridge_cap_groups(entry, None, limit)
        assert time.monotonic() - began < limit
        stand_in.ended(in_group)
        return
    with pytest.raises(RuntimeError, match="it is broken") as failed:
        probe_cartridge_cap_groups(entry, None, limit)
    assert time.monotonic() - began < 5 * PACE, "a greeting"
    assert str(tmp_path / "leaving") not in str(failed.value), "the same bytes in another folder share the words"
    assert (f"did not greet its host within {limit:g} s, so it was stopped" in str(failed.value)) == (comes_to == "hangs")
    stand_in.ended(in_group)
    if comes_to == "fails":
        return

    began = time.monotonic()
    outcome = start_hosted(StartSpec(entry), CartridgeStart(), lambda manifest: [], limit=limit)
    assert time.monotonic() - began < 15 * PACE, "a start"
    assert outcome.refused.kind == Kind.HANDSHAKE_FAILED
    assert "it is broken" in outcome.refused.message
    stand_in.ended(in_group)


# TEST25266: what a cartridge starts as its first act ends with it too, however long
# its host takes to keep hold of it: on Windows a cartridge begins only once it is in
# its job objects.
def test_25266_what_a_cartridge_starts_first_ends_with_it(tmp_path, monkeypatch):
    if sys.platform == "win32":
        assign = launch._assign_to_jobs

        def slowly(proc):
            time.sleep(3)
            assign(proc)

        monkeypatch.setattr(launch, "_assign_to_jobs", slowly)
    left = tmp_path / "left"
    entry = _stand_in(tmp_path, "first", "serves", f"leave group none {left}").entry_point
    assert probe_cartridge_cap_groups(entry, None, 10.0 * PACE)
    stand_in.ended(left)

    left.unlink()
    outcome = start_hosted(StartSpec(entry), CartridgeStart(), lambda manifest: [], limit=10.0 * PACE)
    assert outcome.refused is None, outcome.refused
    outcome.process.discard()
    stand_in.ended(left)


# TEST25326: what a cartridge leaves in its process group is ended before the cartridge
# itself is collected, and never after, when the id of both may be another's: where it
# fails to start, where it is probed, where its host lets it go, and where it ends by
# itself.
@pytest.mark.skipif(sys.platform == "win32", reason="it is ended by its job object there, which has no id")
def test_25326_a_process_group_is_ended_before_its_leader_is_collected(tmp_path, monkeypatch):
    killed, kill = queue.SimpleQueue(), os.killpg

    def killpg(leader, number):
        try:
            os.kill(leader, 0)  # One that is not collected has its id still, ended or not.
            killed.put("in time")
        except ProcessLookupError:
            killed.put("it was collected")
        kill(leader, number)

    monkeypatch.setattr(os, "killpg", killpg)
    left = tmp_path / "left"

    def entry(then=""):
        left.unlink(missing_ok=True)
        shutil.rmtree(tmp_path / "cart", ignore_errors=True)
        return _stand_in(tmp_path, "cart", "serves", f"leave group none {left}{then}").entry_point

    def start(then=""):
        return start_hosted(StartSpec(entry(then)), CartridgeStart(), lambda manifest: [], limit=10.0 * PACE)

    def ends(what):
        stand_in.ended(left)
        assert killed.get(timeout=1) == "in time", what
        assert killed.empty(), f"{what}: once"

    assert start("\nexit 3").refused is not None
    ends("it fails to start")
    assert probe_cartridge_cap_groups(entry(), None, 10.0 * PACE)
    ends("it is probed")
    start().process.discard()
    ends("its host lets it go")
    popen = start().process.popen
    popen.terminate()
    assert launch.collect(popen, 10.0 * PACE) != 0
    ends("it ends by itself")
    launch.end(popen)
    assert killed.empty(), "never after"
