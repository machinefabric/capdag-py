"""A host a test drives step by step, its relay a list of what it sent."""

import threading

from capdag.bifaci.cartridge_address import CartridgeAddress
from capdag.bifaci.cartridge_repo import CartridgeChannel
from capdag.bifaci.frame import Frame, FrameType, MessageId
from capdag.bifaci.host_runtime import CartridgeHost, RefusedCartridge, RegisteredDirSpec, Roster
from capdag.bifaci.hosted import CartridgeProcess, StartOutcome
from capdag.bifaci.policy import HostPolicy, NetworkPolicy
from capdag.bifaci.relay_switch import (
    CartridgeAttachmentError,
    CartridgeAttachmentErrorKind,
    InstalledCartridgeRecord,
    _parse_relay_notify_payload,
)

ROSTERED_CAP = 'cap:in="media:void";out="media:void";rostered'


class SentFrames:
    """The relay of a host a test drives: what the host wrote to it."""

    def __init__(self):
        self.frames = []

    def write(self, frame):
        self.frames.append(frame)

    def take(self):
        """``(the last announcement, the ERRs)`` of what was sent since."""
        frames, self.frames = self.frames, []
        said = [f for f in frames if f.frame_type == FrameType.RELAY_NOTIFY]
        errs = [f for f in frames if f.frame_type == FrameType.ERR]
        return _parse_relay_notify_payload(said[-1].relay_notify_manifest()) if said else None, errs


def cap_groups_of(*urns):
    return [{
        "name": "default",
        "caps": [{"urn": urn, "title": "Test", "aliases": ["test"], "args": []} for urn in urns],
        "adapter_urns": [],
    }]


def spec_of(cartridge_id="rostered", version_dir="/cartridge", sha256="a" * 64, entry="/cartridge/bin", caps=(ROSTERED_CAP,)):
    return RegisteredDirSpec(
        entry_point=str(entry), interpreter=None, version_dir=str(version_dir), id=cartridge_id,
        channel=CartridgeChannel.RELEASE, registry_url=None, version="1.0.0", cap_groups=cap_groups_of(*caps),
        sha256=sha256,
    )


def refused_as(spec, kind: CartridgeAttachmentErrorKind):
    """``spec`` in a roster that refuses it as ``kind``."""
    return RefusedCartridge(version_dir=str(spec.version_dir), record=InstalledCartridgeRecord(
        registry_url=spec.registry_url, id=spec.id, channel=spec.channel.value, version=spec.version, sha256=spec.sha256,
        attachment_error=CartridgeAttachmentError(kind, f"refused as {kind.value}", 0),
    ))


def driven_host(*specs, never_starts=None):
    """A host holding ``specs``, whose starts are still under way until a test
    says what one came to (:func:`start_ends`), and its relay."""
    host, out = CartridgeHost(), SentFrames()
    under_way = never_starts or threading.Event()

    def start(spec, started):
        under_way.wait()
        return StartOutcome(started)

    host._start_cartridge = start
    host.set_policy(HostPolicy(NetworkPolicy.FULL))
    host._relay_writer = out
    host._sync_roster(Roster(attached=list(specs)))
    out.take()
    return host, out


def call_to(host, idx, out, target=None):
    """Make a call to the cartridge at ``idx``, as a switch does: its REQ,
    addressed, and the end of its body."""
    req = Frame.req(MessageId.new_uuid(), ROSTERED_CAP, b"", "text/plain")
    req.routing_id = MessageId(len(host.incoming_rxids) + 1)
    (target or CartridgeAddress.of(host._cartridges[idx].installed_identity)).stamp(req)
    host._handle_relay_frame(req, out)
    end = Frame.end(req.id, None)
    end.routing_id = req.routing_id
    host._handle_relay_frame(end, out)
    return req


def end_call(host, idx, req, out):
    """The cartridge at ``idx`` ends its answer to ``req``."""
    end = Frame.end(req.id, None)
    end.routing_id = req.routing_id
    host._handle_cartridge_frame(idx, end, out)


def start_ends(host, idx, refused=None):
    """The start of the cartridge at ``idx`` ended: with a process that runs,
    given back, or with why there is none."""
    cartridge = host._cartridges[idx]
    process = None
    if refused is None:
        process = CartridgeProcess(cartridge.path)
        process.cap_groups = cartridge.cap_groups
    with host._lock:
        host._start_ended_locked(idx, StartOutcome(cartridge.start, process, refused))
    return process


def runs(host, idx, out, cap_groups=None):
    """Have the cartridge at ``idx`` run, serving nothing."""
    host._start_cartridge = lambda spec, start: threading.Event().wait()
    cartridge = host._cartridges[idx]
    call = call_to(host, idx, out)
    if cap_groups is not None:
        cartridge.cap_groups = cap_groups
    process = start_ends(host, idx)
    end_call(host, idx, call, out)
    given(process)
    return process


def given(process):
    """The frames the cartridge was given since."""
    frames = []
    while not process.writer_queue.empty():
        frames.append(process.writer_queue.get_nowait())
    return frames


def fails_to_start(host, idx, out, kind: CartridgeAttachmentErrorKind, why: str):
    """Have the host find, as a call starts the cartridge at ``idx``, that it does
    not start, for this reason."""
    host._start_cartridge = lambda spec, start: threading.Event().wait()
    call_to(host, idx, out)
    start_ends(host, idx, CartridgeAttachmentError(kind, why, 1))
