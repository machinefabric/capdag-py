"""The switch, the host and discovery, replayed against the proved model's scripts
of what a host announces, of one cartridge at its host, and of where an installed
cartridge stands (``formal/CapDAG/Bifaci/Announce.lean``, ``Hosted.lean``,
``Registry/Standing.lean``). See ``test_bifaci_conformance``."""

import json
import threading
import time
from pathlib import Path

from capdag import _formal as model
from capdag.bifaci.installed_cartridges import beside_former
from capdag.bifaci import cartridge_discovery as discovery
from capdag.bifaci.cartridge_address import CartridgeAddress, take_target_cartridge
from capdag.bifaci.cartridge_json import CartridgeJson
from capdag.bifaci.cartridge_repo import CartridgeChannel
from capdag.bifaci.cartridge_standing import twins_among
from capdag.bifaci.death import StreamEnd
from capdag.bifaci.frame import AttributionClass, CancelReason, Frame, FrameType, Limits
from capdag.bifaci.host_runtime import RETIRE_DRAIN_TIMEOUT_SECONDS, Roster
from capdag.bifaci.host_view import HostClock
from capdag.bifaci.io import identity_probe_frames
from capdag.bifaci.relay_switch import (
    CartridgeAttachmentError,
    CartridgeAttachmentErrorKind,
    _MasterConnection,
)
from tests.host_fixtures import (
    SentFrames,
    call_to,
    cap_groups_of,
    driven_host,
    end_call,
    given,
    refused_as,
    spec_of,
    start_ends,
)
from tests.test_bifaci_conformance import _conclude, _rows
from tests.test_relay_switch import _switch_with_a_host, _own_cap

Kind = CartridgeAttachmentErrorKind


class _WiredHost:
    """A host joined to a switch whose connection is a list: a test plays the
    host, frame by frame, and no clock runs."""

    def __init__(self, switch):
        self.switch = switch
        self.sent = SentFrames()
        with switch._lock:
            self.master = _MasterConnection(id="host", socket_writer=self.sent, detached=False)
            del switch._masters[1:]
            switch._masters.append(self.master)
            switch._rebuild_routing_locked()
        #: The last question put through each cartridge.
        self.questions = {}

    def newly_asked(self):
        """The cartridges asked since it was last called."""
        frames, self.sent.frames = self.sent.frames, []
        asked = []
        for frame in frames:
            if frame.frame_type == FrameType.REQ:
                target, named = take_target_cartridge(frame)
                assert named
                self.questions[target.id] = frame
                asked.append(target.id)
        return asked

    def hears(self, frame):
        with self.switch._lock:
            self.switch._take_host_frame_locked(1, frame)

    def announces(self, ids):
        """These cartridges are attached, beside one the host refuses."""
        rows = [{
            "registry_url": None, "id": "refused", "channel": "release", "version": "1.0.0", "sha256": "00",
            "attachment_error": {"kind": "disabled", "message": "the operator disabled it", "detected_at_unix_seconds": 0},
        }] + [{
            "registry_url": None, "id": each, "channel": "release", "version": "1.0.0", "sha256": "00",
            "cap_groups": cap_groups_of(_own_cap(each)), "runtime_stats": {"running": False, "pools": {}},
        } for each in ids]
        self.hears(self._notify({"discovered": True, "installed_cartridges": rows}))

    def garbles(self):
        self.hears(self._notify({"discovered": True}))

    @staticmethod
    def _notify(payload):
        limits = Limits.default()
        return Frame.relay_notify(
            json.dumps(payload).encode(), limits.max_frame, limits.max_chunk, limits.max_reorder_buffer, limits.initial_credit
        )

    def answers(self, cartridge, code=None):
        """Answer the last question put through a cartridge: with the echo, or
        with an ERR of ``code``."""
        question = self.questions.get(cartridge)
        if question is None:
            return
        if code is None:
            frames = [identity_probe_frames(question.id, question.routing_id)[2], Frame.end(question.id, None)]
        else:
            # A peer may send an ERR that names no code.
            frames = [Frame.err(question.id, "ANY", AttributionClass.ENVIRONMENT, "why")]
            frames[0].meta["code"] = code
        for frame in frames:
            frame.routing_id = question.routing_id
            self.hears(frame)

    def routes(self):
        return [entry.cartridge.id for entry in self.switch._cap_table if entry.master_idx == 1]

    def leaves(self):
        with self.switch._lock:
            self.switch._forget_host_locked(1)


# TEST25153: the switch asks a host, believes it, and routes to it as the model
# does, at every step of every script: announcements, one that cannot be read,
# answers of each kind, and time passing.
def test_25153_the_switch_follows_the_model_of_what_a_host_announces():
    switch = _switch_with_a_host(HostClock(ask_next=3600.0, silence=3600.0))
    rows = _rows("announce")
    assert any(row["kind"] == "script" for row in rows)
    wrong = []
    for n, row in enumerate(rows):
        host = _WiredHost(switch)
        if row["kind"] == "proves":
            host.announces(["a"])
            host.newly_asked()
            host.answers("a", row["code"])
            if host.master.ready() != row["proves"]:
                wrong.append(f"an ERR '{row['code']}' proves its host: {host.master.ready()}, and the model says {row['proves']}")
            host.leaves()
            continue
        for i, (op, step) in enumerate(zip(row["ops"], row["steps"], strict=True)):
            if op["op"] == "announce":
                host.announces(op["attached"])
            elif op["op"] == "malformed":
                host.garbles()
            elif op["op"] == "answer":
                # Both answers the model counts, and two it does not.
                codes = [None, "CARTRIDGE_UNAVAILABLE"] if op["answered"] else ["PROTOCOL_VIOLATION", "CARTRIDGE_RETIRED"]
                host.answers(op["cartridge"], codes[(n + i) % 2])
            else:
                assert op["op"] == "tick", op
                with switch._lock:
                    # Time passes for a host as long as its clock runs.
                    if host.master.host.tick is not None:
                        host.master.host.tick.cancel()
                        host.master.host.tick = None
                        switch._host_tick_locked(1)
            seen = {
                "ask": host.newly_asked(), "ready": host.master.ready(),
                "silent": model.host_silent(host.master.host.view), "routes": host.routes(),
                "timed": host.master.host.tick is not None,
            }
            expected = {**step, "ask": [] if step["ask"] is None else [step["ask"]]}
            if seen != expected:
                wrong.append(f"script {n}, step {i} ({op}): {seen}; the model: {expected}")
                break
            if (host.master.waiting_reason() is None) != step["ready"]:
                wrong.append(f"script {n}, step {i}: a host is either ready or says why not: {host.master.waiting_reason()}")
                break
        host.leaves()
        live = switch._requests.keys_where(lambda state: True)
        if live:
            wrong.append(f"script {n} leaves {len(live)} questions in the request table")
    _conclude("announcement", len(rows), wrong)


class _HostedScript:
    """Plays a cartridge at a real host: its calls and what comes of them by the
    host's own frames, its standing by rosters."""

    def __init__(self, over):
        self.spec = spec_of()
        self.host, self.out = driven_host(self.spec, never_starts=over)
        self.starts = []
        # The calls the cartridge was given and has not ended, and those that
        # wait for its start.
        self.serving, self.kept = [], []

    def _told_why(self, calls):
        _, errs = self.out.take()
        return sorted(str(e.id) for e in errs) == sorted(str(c.id) for c in calls)

    def does(self, op, at_once=False):
        """Do one operation, and say what the host was seen to do."""
        host, out, [cartridge] = self.host, self.out, self.host._cartridges
        before = cartridge.process

        def stopped():
            if before is not None and cartridge.process is None:
                calls, self.serving = self.serving, []
                return "stop" if self._told_why(calls) else "stop without telling its calls"
            if before is not None and cartridge.draining_since is not None and op in ("refuse", "retire"):
                return "drain"
            return "nothing"

        if op == "call":
            call = call_to(host, 0, out)
            if cartridge.start is not None and cartridge.start not in self.starts:
                self.starts.append(cartridge.start)
                self.kept.append(call)
                return "start"
            if cartridge.starting and not out.frames:
                self.kept.append(call)
                return "keep"
            if cartridge.process is not None and [f.id for f in given(cartridge.process) if f.frame_type == FrameType.REQ] == [call.id]:
                self.serving.append(call)
                return "deliver"
            return "refuse_call" if self._told_why([call]) else "none of a call's"
        if op == "ended":
            end_call(host, 0, self.serving.pop(0), out)
            return stopped()
        if op == "kept_cancelled":
            call = self.kept.pop(0)
            cancel = Frame.cancel(call.id, CancelReason.unattributed())
            cancel.routing_id = call.routing_id
            host._handle_relay_frame(cancel, out)
            return "end_kept" if self._told_why([call]) else "not tell the call"
        if op == "started":
            process = start_ends(host, 0)
            kept, self.kept = self.kept, []
            if cartridge.process is process:
                self.serving = kept
                delivered = [f.id for f in given(process) if f.frame_type == FrameType.REQ]
                return "deliver_kept" if delivered == [c.id for c in kept] else "deliver the kept calls out of order"
            return "stop_and_refuse_kept" if self._told_why(kept) else "not tell the kept calls"
        if op == "start_failed":
            start_ends(host, 0, CartridgeAttachmentError(Kind.HANDSHAKE_FAILED, "no greeting", 0))
            kept, self.kept = self.kept, []
            return "refuse_kept" if self._told_why(kept) else "not tell the kept calls"
        if op == "died":
            host._handle_cartridge_death(0, cartridge.generation, StreamEnd.closed(), out)
            calls, self.serving = self.serving, []
            return "nothing" if cartridge.process is None and self._told_why(calls) else "not tell its calls"
        if op == "attach":
            host._sync_roster(Roster(attached=[self.spec]))
        elif op == "refuse":
            host._sync_roster(Roster(refused=[refused_as(self.spec, Kind.DISABLED if at_once else Kind.NOT_LISTED)]))
        elif op == "retire":
            host._sync_roster(Roster())
        elif op == "again":
            host._try_again(None)
            if cartridge.start is not None and cartridge.start not in self.starts:
                self.starts.append(cartridge.start)
                return "start"
        else:
            assert op == "expired", op
            with host._lock:
                # A second past it: to the second, a sum and a difference of
                # clock readings may round to just before it.
                host._expire_drains_locked(time.monotonic() + RETIRE_DRAIN_TIMEOUT_SECONDS + 1)
        return stopped()


# TEST25154: the host starts a cartridge, keeps and delivers its calls, lets it
# finish and stops it as the model does, at every step of every script.
def test_25154_the_host_follows_the_model_of_a_cartridge():
    rows = _rows("hosted")
    over = threading.Event()
    wrong = []
    for n, row in enumerate(rows):
        if n % 500 == 499:
            # The starts of the scripts before have nobody left to hear them.
            over.set()
            over = threading.Event()
        script = _HostedScript(over)
        if not row["attached"]:
            script.host._sync_roster(Roster(refused=[refused_as(script.spec, Kind.NOT_LISTED)]))
        script.out.take()
        for i, (op, step) in enumerate(zip(row["ops"], row["steps"], strict=True)):
            act = script.does(op["op"], op.get("at_once", False))
            [cartridge] = script.host._cartridges
            seen = {
                "act": act,
                "place": "attached" if cartridge.attached else "retired" if cartridge.retired else "refused",
                "in_use": any("attachment_error" not in each for each in script.host.announcement()["installed_cartridges"]),
                "process": "running" if cartridge.running else "starting" if cartridge.starting else "stopped",
                "serving": cartridge.hosted.serving,
                "kept": sum(1 for frame in cartridge.kept if frame.frame_type == FrameType.REQ),
            }
            if seen != step or len(script.serving) != step["serving"] or (cartridge.process is not None) != cartridge.running:
                wrong.append(f"script {n} {row['ops']}, step {i}: {seen}; the model: {step}")
                break
            script.out.take()
        script.host._ended.set()
    over.set()
    _conclude("cartridge", len(rows), wrong)


class _StatedPolicy(discovery.DiscoveryPolicy):
    """Says of every cartridge what a row of the model's table says."""

    def __init__(self, row):
        self.row = row

    def copy_of_own(self, cartridge):
        return "a copy" if self.row["copy"] else None

    def quarantined(self, cartridge, entry_point):
        return "quarantined" if self.row["quarantined"] else None

    def disabled(self, cartridge):
        return "disabled" if self.row["disabled"] else None

    def listing(self, cartridge):
        return {
            "nobody": discovery.Listed(), "listed": discovery.Listed(),
            "not_listed": discovery.NotListed("not listed"), "unanswered": discovery.NoAnswer("not asked yet"),
        }[self.row["voucher"]]


# TEST25155: discovery decides where an installed cartridge stands as the model
# does, for everything a host can know of it; what a registry's answer says of a
# version, and which artifacts are twins, are the model's too.
def test_25155_discovery_follows_the_model_of_where_a_cartridge_stands(tmp_path):
    decisions = {
        Kind.DUPLICATE: "copy", Kind.MANIFEST_INVALID: "faulty", Kind.QUARANTINED: "quarantined",
        Kind.DISABLED: "disabled", Kind.NOT_LISTED: "not_listed", Kind.REGISTRY_UNVERIFIED: "awaits_registry", Kind.AWAITS_GREETING: "awaits_greeting",
        Kind.HANDSHAKE_FAILED: "no_greeting",
    }
    standings = {
        "attached": model.StandingAttached(), "awaits_registry": model.StandingHeldBack(model.HeldForRegistry()),
        "awaits_greeting": model.StandingHeldBack(model.HeldForGreeting()),
        "copy": model.StandingRefused(model.RefusedForCopy()), "faulty": model.StandingRefused(model.RefusedForFaulty()),
        "quarantined": model.StandingRefused(model.RefusedForQuarantined()),
        "disabled": model.StandingRefused(model.RefusedForDisabled()),
        "not_listed": model.StandingRefused(model.RefusedForNotListed()),
        "no_greeting": model.StandingRefused(model.RefusedForNoGreeting()),
    }
    listings = {None: None, "listed": model.RegistryListingListed(), "not_listed": model.RegistryListingNotListed()}
    cartridge = CartridgeJson(
        name="c", version="1.0.0", channel="release", registry_url=None, entry="no-program",
        installed_at="2026-01-01T00:00:00Z", fabric_manifest_version=1,
    )
    # Its program is there, and cannot be started.
    for file in ("cartridge.json", "no-program"):
        (tmp_path / file).write_text("{}")
    rows = _rows("standing")
    wrong = []
    for n, row in enumerate(rows):
        if row["kind"] == "decide":
            scanned = discovery._Scanned(
                discovery.FoundCartridge(tmp_path, "c", CartridgeChannel.RELEASE, None, "1.0.0", discovery._hash_of(tmp_path)),
                cartridge=cartridge, installation=discovery.Installation.of(tmp_path, tmp_path / "no-program"),
            )
            if row["faulty"]:
                scanned.fault = CartridgeAttachmentError(Kind.MANIFEST_INVALID, "unreadable", 0)
            greetings = discovery.Greetings()
            if row["greeting"] == "greeted":
                greetings.keep(scanned.greets_as(), discovery.KeptGreeting(cap_groups=cap_groups_of("cap:echo")))
            elif row["greeting"] == "failed":
                # Its program cannot be started, so it does not greet.
                discovery._greet(scanned, greetings, 1.0)
            stands = discovery._decide(scanned, None, _StatedPolicy(row), greetings)
            attached = isinstance(stands, discovery.DiscoveredCartridgeDirectory)
            standing = "attached" if attached else decisions[stands.error.kind]
            if standing != row["standing"]:
                wrong.append(f"row {n} {row}: {standing}")
        elif row["kind"] == "stays":
            def stood(standing, version, sha256):
                found = discovery.FoundCartridge(tmp_path, "c", CartridgeChannel.RELEASE, None, version, sha256)
                return discovery._incompatible(found, [], None, standings[standing])

            now = stood(row["now"], "2", "bb")
            former = row["former"] and stood(row["former"], *(("2", "bb") if row["same"] else ("1", "aa")))
            [picture] = beside_former([former] if former else [], [now], lambda _: row["callable"])
            if (picture is former) != row["stays"]:
                wrong.append(f"row {n} {row}: {picture is former}")
        elif row["kind"] == "answer":
            then = model.verdict_after(listings[row["held"]], model.listing_of(row["lists"], row["since"]))
            if then != listings[row["then"]]:
                wrong.append(f"row {n} {row}: {then} is held then")
        else:
            assert row["kind"] == "twins", row
            addresses = [CartridgeAddress(None, CartridgeChannel.RELEASE, each, "1.0.0", "aa") for each in row["identities"]]
            at = [twin for twin, _ in twins_among(addresses, lambda place: f"place {place}")]
            if at != row["twins"]:
                wrong.append(f"row {n}: of {row['identities']} the twins are {at}, and {row['twins']} in the model")
    _conclude("standing", len(rows), wrong)
