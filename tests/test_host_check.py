"""The check a relay switch makes of a cartridge host (``host_check``)."""

import json
import os

import pytest

from capdag import _formal
from capdag.bifaci.cartridge_address import CartridgeAddress
from capdag.bifaci.frame import AttributionClass, Frame, MessageId
from capdag.bifaci.host_check import (
    HOST_PATIENCE,
    CheckCartridges,
    HostCheck,
    HostReady,
    HostUnanswered,
    WaitUntil,
)
from capdag.bifaci.cartridge_start import IDENTITY_PROBE_TIMEOUT
from capdag.bifaci.relay_switch import (
    CartridgeAttachmentError,
    CartridgeAttachmentErrorKind,
    InstalledCartridgeRecord,
)


class Clock:
    """A clock the test moves."""

    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def record(cartridge_id, refused=False):
    return InstalledCartridgeRecord(
        registry_url=None, id=cartridge_id, channel="release", version="1.0.0", sha256="a" * 64, cap_groups=[],
        attachment_error=CartridgeAttachmentError(
            kind=CartridgeAttachmentErrorKind.DUPLICATE, message=f"{cartridge_id} is refused",
            detected_at_unix_seconds=0,
        ) if refused else None,
    )


def ask(check, host):
    """Ask every cartridge the check says to, and answer their ids."""
    step = check.next(host)
    assert isinstance(step, CheckCartridges), step
    for target in step.targets:
        check.asked(target, (MessageId(1), MessageId.new_uuid()))
    return [target.id for target in step.targets]


# TEST7424: whether a host is ready, and which of its cartridges are checked
# next. The first attached one is, in attach order, past those the host refused;
# one that fails leaves the next to be checked. A host with none left to check
# is ready; one that answered no check is not.
def test_7424_a_host_is_checked_by_its_attached_cartridges_in_turn():
    clock = Clock()
    host = [record("twin", refused=True), record("first"), record("second")]
    assert HostCheck(clock).next(host[:1]) == HostReady(), "nothing attached is not checked"
    check = HostCheck(clock)
    assert ask(check, host) == ["first"]
    assert isinstance(check.next(host), WaitUntil), "one at a time"
    [(_, (_, rid))] = check.unanswered()
    [failure] = check.answered(Frame.err(rid, "BROKEN", AttributionClass.ENVIRONMENT, "it is broken"))
    assert failure.cartridge.id == "first" and "it is broken" in failure.why
    assert ask(check, host) == ["second"]

    # Nothing answers the second: the host answered one check, so it is ready
    # with nothing attached.
    clock.now += HOST_PATIENCE
    assert check.overdue() == [], "its patience ends before the check does"
    clock.now = check.next(host).until
    assert [failure.cartridge.id for failure in check.overdue()] == ["second"]
    assert check.next(host) == HostReady()

    # A host that answers none is not ready, also when it stops listing the one
    # that was asked.
    check = HostCheck(clock)
    assert ask(check, host[1:2]) == ["first"]
    clock.now += IDENTITY_PROBE_TIMEOUT
    check.overdue()
    for held in (host[1:2], host[:1]):
        step = check.next(held)
        assert isinstance(step, HostUnanswered) and "timed out" in step.why


# TEST25068: past a host's patience every cartridge not yet asked is asked at
# once, so what silent ones cost does not grow with their number.
def test_25068_past_its_patience_a_host_is_asked_every_cartridge_at_once():
    clock = Clock()
    host = [record(f"c{n}") for n in range(20)]
    check = HostCheck(clock)
    assert ask(check, host) == ["c0"]
    assert check.next(host) == WaitUntil(clock.now + HOST_PATIENCE)
    clock.now += HOST_PATIENCE
    assert len(ask(check, host)) == 19, "all the others, at once"
    assert isinstance(check.next(host), WaitUntil)


# TEST25069: the check keeps the model's rule: for every host of up to three
# cartridges, within its patience and past it, it does next what the model's
# table says.
def test_25069_a_host_check_does_what_the_model_says():
    path = os.path.join(os.path.dirname(__file__), "..", "..", "formal", "conformance-bifaci.json")
    if not os.path.exists(path):
        pytest.fail(f"the model's table is not at {path}")
    with open(path, encoding="utf-8") as table:
        rows = json.load(table)["ready"]
    assert len(rows) == 518
    standings = {
        "asked": _formal.StandingAsked, "passed": _formal.StandingPassed,
        "failed": _formal.StandingFailed, "silent": _formal.StandingSilent,
    }
    for row in rows:
        clock = Clock()
        host = [record(f"c{n}", refused=standing == "refused") for n, standing in enumerate(row["host"])]
        check = HostCheck(clock)
        for cartridge, standing in zip(host, row["host"]):
            if standing in standings:
                check.asked(CartridgeAddress.of(cartridge), (MessageId(1), MessageId.new_uuid()))
                check._checks[-1].standing = standings[standing]()
        if row["spent"]:
            # A host's patience runs from its first check: one not asked yet has
            # all of it.
            if not check._checks:
                continue
            clock.now += HOST_PATIENCE
        step = check.next(host)
        if isinstance(step, CheckCartridges):
            ids = [cartridge.id for cartridge in host]
            said = {"check": [ids.index(target.id) for target in step.targets]}
        else:
            said = {HostReady: "ready", HostUnanswered: "unanswered", WaitUntil: "wait"}[type(step)]
        assert said == row["next"], row
