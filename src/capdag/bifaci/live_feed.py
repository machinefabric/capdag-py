"""Live-feed transport resolution (13.2 §Reference Media, live family).

A live feed is an input that arrives BY REFERENCE: the wire value is a
small selector record, and the runtime — never the op — resolves it by
opening the feed through a live family the cartridge registered
(``LiveFamilies`` below), delivering an UNBOUNDED SEQUENCE stream of items
labeled with the arg's stdin content URN. The op is transport-blind.

A DEVICE feed (the families in ``DEVICE_FAMILIES``) is never a cartridge's
to open: the host that runs the plan opens it and streams its items to the
cap that consumes them as that cap's ordinary input stream (13.2 §Live
feeds). A cartridge runtime given a device reference refuses it, naming
that rule.

Backpressure is end-to-end with a defined full-state behavior at every
stage (12.5 §Overrun): a lagging consumer fills the BOUNDED delivery
queue, which blocks the feeder, which fills the capture ring, which
applies the feed's declared overrun policy at the capture edge — the only
place loss can occur, always counted, with an in-band ``gap`` marker on
the next delivered item. The policy is for a reader that lags, not for one
that is still starting: until its reader takes an item, a feed keeps
everything it captures, up to ``KEPT_FOR_A_START`` bytes (12.5 §Before the
reader starts).

A live family that is not a device (a source a cartridge reaches or makes
itself) is the cartridge's own: it registers the family and its opener with
its runtime, and its feeds are bridged and stopped exactly as a host bridges
a device's. ``synthetic_open`` is the deterministic synthetic clock
(``media:live;synthetic``'s backend), an opener the shared test range
registers as a family of its own.

(matches Rust src/bifaci/live_feed.rs)
"""

import json
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Callable, Dict, Iterator, List, Optional, Tuple

from capdag.urn.media_urn import MediaUrn

# Reference-family pattern: any media URN carrying the `live` marker tag is
# a live-feed reference (the live analog of `media:file-path`).
MEDIA_LIVE_FEED = "media:live"

# The built-in deterministic test feed's reference URN.
MEDIA_LIVE_SYNTHETIC = "media:live;synthetic"

# Overrun policies (12.5 §Overrun).
OVERRUN_DROP_OLDEST = "drop-oldest"
OVERRUN_FAIL = "fail"

# Ring capacity when the selector's params don't override it (`ring`).
DEFAULT_RING_CAP = 64
# Bounded delivery-queue capacity — the op-side half of the backpressure
# chain. Small on purpose: the ring is the elastic stage.
DELIVERY_QUEUE_CAP = 8

#: How many bytes of items a feed keeps for a reader that has not started
#: (12.5 §Before the reader starts). Past it the feed goes on with its ring and
#: its overrun policy, behind what it kept.
#: (matches Rust live_feed::KEPT_FOR_A_START)
KEPT_FOR_A_START = 512 * 1024 * 1024


class LiveFeedError(Exception):
    """A live-feed resolution or capture failure — always hard, never a
    silent empty feed."""


@dataclass
class LiveFeedStop:
    """Stop conditions for a feed (absent = "until stopped")."""

    duration_ms: Optional[int] = None
    max_items: Optional[int] = None


@dataclass
class LiveFeedSelector:
    """The selector record carried as a live-feed reference arg's value
    (JSON). An empty value is the all-defaults selector."""

    device: Optional[str] = None
    params: Dict = field(default_factory=dict)
    stop: LiveFeedStop = field(default_factory=LiveFeedStop)
    on_overrun: str = OVERRUN_DROP_OLDEST

    @classmethod
    def parse(cls, raw: bytes) -> "LiveFeedSelector":
        """Parse a selector from the reference value bytes. Empty bytes are
        the all-defaults selector; anything else must be a valid selector
        record — an unparseable selector is a hard error, never a silent
        default."""
        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            return cls()
        try:
            obj = json.loads(text)
        except json.JSONDecodeError as e:
            raise LiveFeedError(
                f"live-feed selector is not a valid selector record: {e} (value: {text})"
            )
        if not isinstance(obj, dict):
            raise LiveFeedError(
                f"live-feed selector must be a record, got: {type(obj).__name__}"
            )
        known = {"device", "params", "stop", "on_overrun"}
        unknown = set(obj.keys()) - known
        if unknown:
            raise LiveFeedError(
                f"live-feed selector has unknown field(s) {sorted(unknown)} — "
                f"known fields: {sorted(known)}"
            )
        stop_raw = obj.get("stop") or {}
        if not isinstance(stop_raw, dict):
            raise LiveFeedError("live-feed selector 'stop' must be a record")
        # Unknown stop fields are rejected like the selector's own — a
        # misspelled stop condition silently ignored would run an unbounded
        # feed the caller meant to bound.
        stop_known = {"duration_ms", "max_items"}
        stop_unknown = set(stop_raw.keys()) - stop_known
        if stop_unknown:
            raise LiveFeedError(
                f"live-feed selector has unknown stop field(s) "
                f"{sorted(stop_unknown)} — known fields: {sorted(stop_known)}"
            )

        def _stop_count(key: str):
            value = stop_raw.get(key)
            if value is None:
                return None
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise LiveFeedError(
                    f"live-feed selector stop.{key} must be a non-negative "
                    f"integer, got: {value!r}"
                )
            return value

        device = obj.get("device")
        if device is not None and not isinstance(device, str):
            raise LiveFeedError(
                f"live-feed selector 'device' must be a string, got: {device!r}"
            )
        params = obj.get("params") or {}
        if not isinstance(params, dict):
            raise LiveFeedError("live-feed selector 'params' must be a record")
        on_overrun = obj.get("on_overrun", OVERRUN_DROP_OLDEST)
        if on_overrun not in (OVERRUN_DROP_OLDEST, OVERRUN_FAIL):
            raise LiveFeedError(
                f"live-feed selector on_overrun must be '{OVERRUN_DROP_OLDEST}' "
                f"or '{OVERRUN_FAIL}', got: {on_overrun!r}"
            )
        return cls(
            device=device,
            params=params,
            stop=LiveFeedStop(
                duration_ms=_stop_count("duration_ms"),
                max_items=_stop_count("max_items"),
            ),
            on_overrun=on_overrun,
        )


@dataclass
class LiveFeedItem:
    """One captured item as a provider hands it to the sink. ``seq`` and gap
    accounting are assigned by the sink/feeder."""

    payload: bytes
    pts_us: int
    capture_ts_us: int


@dataclass
class _RingItem:
    """A captured item annotated by the sink at push time."""

    item: LiveFeedItem
    #: Capture-order index, monotonic from 0, counting dropped items too.
    seq: int
    #: Items dropped between the item before this one and this one.
    dropped_before: int = 0


class _FeedShared:
    def __init__(self, ring_cap: int, policy: str, runtime_overruns: "_Counter", delivery: queue.Queue):
        self.lock = threading.Lock()
        self.cond = threading.Condition(self.lock)
        self.ring: deque = deque()  # of _RingItem
        self.ring_cap = ring_cap
        # The payload bytes the ring holds.
        self.ring_bytes = 0
        # How many items at the front of the ring were captured before the
        # reader started. The overrun policy never drops one.
        self.kept = 0
        # How many items the ring holds beyond its capacity, until the reader
        # has caught up with what was kept for it. Zero once it has.
        self.catching_up = 0
        # Set by a stop that came before the reader had caught up: the feeder
        # delivers what the ring holds, then ends the stream.
        self.drains = False
        self.delivery = delivery
        # The op took an item from the delivery queue.
        self.read = False
        self.policy = policy
        self.closed = False
        self.producer_done = False
        self.failed: Optional[str] = None
        self.captured = 0
        self.overruns = 0
        self.runtime_overruns = runtime_overruns
        # Items the feeder handed to the consumer, and their payload bytes.
        self.delivered_items = 0
        self.delivered_bytes = 0

    def stop(self) -> None:
        """End the capture (``LiveFeedHandle.close``). Called with the lock
        held."""
        if not self.closed:
            self.closed = True
            self.drains = self.catching_up > 0
        self.cond.notify_all()

    def discard(self) -> None:
        """End the feed and deliver nothing more of it: its run failed or was
        aborted. Called with the lock held."""
        self.closed = True
        self.drains = False
        self.cond.notify_all()

    def reader_started(self) -> bool:
        """Whether the op took an item from the delivery queue. An item handed
        over is counted once it is in the queue, so this never counts one as
        taken that was not. While one is being handed over it can miss one that
        was: what it saw once stands. Called with the lock held."""
        self.read = self.read or self.delivered_items > self.delivery.qsize()
        return self.read

    def drop_oldest(self, following: _RingItem) -> None:
        """Drop the oldest item that was not kept, counting it, and say so on
        the item after it (on ``following``, when there is none). Called with
        the lock held."""
        dropped = self.ring[self.kept]
        del self.ring[self.kept]
        self.ring_bytes -= len(dropped.item.payload)
        self.overruns += 1
        self.runtime_overruns.add(1)
        after = self.ring[self.kept] if len(self.ring) > self.kept else following
        after.dropped_before += dropped.dropped_before + 1

    def take(self) -> Optional[_RingItem]:
        """The next item to deliver. Called with the lock held."""
        if not self.ring:
            return None
        entry = self.ring.popleft()
        self.ring_bytes -= len(entry.item.payload)
        self.kept = max(self.kept - 1, 0)
        if self.kept == 0 and len(self.ring) <= self.ring_cap:
            self.catching_up = 0
        return entry


class _Counter:
    """Runtime-wide overrun counter (rides heartbeat meta)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._value = 0

    def add(self, n: int) -> None:
        with self._lock:
            self._value += n

    def get(self) -> int:
        with self._lock:
            return self._value


class LiveFeedSink:
    """The provider's write side of a feed. ``push`` applies the overrun
    policy at the capture edge; returning ``False`` means the feed is
    closed — stop capturing and release the device."""

    def __init__(self, shared: _FeedShared, max_items: Optional[int]):
        self._shared = shared
        self._max_items = max_items

    def push(self, item: LiveFeedItem) -> bool:
        s = self._shared
        with s.cond:
            if s.closed:
                return False
            seq = s.captured
            s.captured += 1
            entry = _RingItem(item, seq)
            size = len(item.payload)
            # An item captured before the reader started is kept (12.5
            # §Before the reader starts); after that a full ring applies the
            # overrun policy (12.5 §Overrun).
            keeps = not s.reader_started() and s.ring_bytes + size <= KEPT_FOR_A_START
            if not keeps and len(s.ring) >= s.ring_cap + s.catching_up:
                if s.policy == OVERRUN_DROP_OLDEST:
                    if s.kept == 0:
                        # The reader took all that was kept for it and still
                        # lags: it is slower than the source, and has the ring
                        # alone from here.
                        s.catching_up = 0
                    while len(s.ring) >= s.ring_cap + s.catching_up:
                        s.drop_oldest(entry)
                else:  # fail
                    # The item the full ring refuses is lost to the overrun
                    # that ends the feed: it is counted like any other.
                    s.overruns += 1
                    s.runtime_overruns.add(1)
                    s.failed = (
                        f"FEED_OVERRUN: capture ring full at item seq={seq} — the "
                        f"consumer's window lagged reality and the feed declared "
                        f"on_overrun=fail"
                    )
                    s.discard()
                    return False
            s.ring_bytes += size
            s.ring.append(entry)
            if keeps:
                s.kept = s.catching_up = len(s.ring)
            s.cond.notify_all()
            # max_items counts CAPTURED items; reaching it finishes the
            # producer side (the ring still drains).
            if self._max_items is not None and seq + 1 >= self._max_items:
                s.producer_done = True
                return False
            return not s.closed

    def finish(self) -> None:
        """The producer finished on its own (stop condition, device
        closed). The feeder drains the remaining ring, then the stream
        ends."""
        with self._shared.cond:
            self._shared.producer_done = True
            self._shared.cond.notify_all()

    def is_closed(self) -> bool:
        with self._shared.lock:
            return self._shared.closed


class LiveFeedHandle:
    """A handle to one open feed, held per request so a stop (a CloseStream
    frame to the feed-bearing request) can close the tap (15.2 §Runs Stop)."""

    def __init__(self, shared: _FeedShared):
        self._shared = shared
        # The reference the feed was opened for, and the device its stream
        # meta names, once the runtime has bound them: what the tally reports.
        self._source: Optional[Tuple[str, Optional[str]]] = None

    def close(self) -> None:
        """Close the tap, as a stop does: nothing more is captured. A feed
        whose reader has caught up ends at once: the feeder takes no item
        more, and what the ring still holds is not delivered. One whose reader
        is starting, or has yet to catch up with what was kept for it,
        delivers what it holds first: who stops the input wants what was
        captured until then. An overrun failure recorded before the close
        still ends the stream as its error."""
        with self._shared.cond:
            self._shared.stop()

    def discard(self) -> None:
        """Close the tap and deliver nothing the feed still holds: its request
        ended or was cancelled."""
        with self._shared.cond:
            self._shared.discard()

    def overruns(self) -> int:
        with self._shared.lock:
            return self._shared.overruns

    def bind_source(self, reference_urn: str, stream_meta: Optional[dict]) -> None:
        """Bind the handle to the reference it was opened for and the device
        its stream meta names (``device``, when the family gives one)."""
        device = (stream_meta or {}).get("device")
        self._source = (reference_urn, device if isinstance(device, str) else None)

    def tally(self) -> Optional["LiveFeedTally"]:
        """What the feed has delivered so far, once bound to its source;
        ``None`` for a handle never bound."""
        if self._source is None:
            return None
        reference_urn, device = self._source
        with self._shared.lock:
            return LiveFeedTally(
                reference_urn=reference_urn,
                device=device,
                items=self._shared.delivered_items,
                bytes=self._shared.delivered_bytes,
                overruns=self._shared.overruns,
            )


@dataclass(frozen=True)
class LiveFeedTally:
    """What a live feed delivered: the run's record of the source it was
    (13.2 §Reference Media). The runtime that opened the feed reports it to
    the host before the request's terminal, as an ``info`` LOG whose meta
    carries it under ``META_KEY``; the host records it on the run's source.
    (matches Rust live_feed::LiveFeedTally)"""

    reference_urn: str
    device: Optional[str]
    items: int
    bytes: int
    overruns: int

    #: The LOG meta key the tally rides under.
    META_KEY = "live_feed"

    def meta_value(self) -> dict:
        """The tally as the value of ``META_KEY``."""
        value = {
            "reference": self.reference_urn,
            "items": self.items,
            "bytes": self.bytes,
            "overruns": self.overruns,
        }
        if self.device is not None:
            value["device"] = self.device
        return value

    @classmethod
    def from_meta(cls, meta: dict) -> Optional["LiveFeedTally"]:
        """The tally a LOG's meta carries, ``None`` when it carries none. A
        ``live_feed`` entry that is not a whole tally is an error naming
        what is wrong with it."""
        if cls.META_KEY not in meta:
            return None
        value = meta[cls.META_KEY]
        if not isinstance(value, dict):
            raise LiveFeedError(f"LOG meta `{cls.META_KEY}` is not a map: {value!r}")

        def count(name: str) -> int:
            n = value.get(name)
            if isinstance(n, bool) or not isinstance(n, int) or n < 0:
                raise LiveFeedError(f"LOG meta `{cls.META_KEY}.{name}` is not a count: {n!r}")
            return n

        reference = value.get("reference")
        if not isinstance(reference, str):
            raise LiveFeedError(f"LOG meta `{cls.META_KEY}.reference` is not text: {reference!r}")
        device = value.get("device")
        if device is not None and not isinstance(device, str):
            raise LiveFeedError(f"LOG meta `{cls.META_KEY}.device` is not text: {device!r}")
        return cls(
            reference_urn=reference,
            device=device,
            items=count("items"),
            bytes=count("bytes"),
            overruns=count("overruns"),
        )

    def message(self) -> str:
        """What the report's LOG says, for a person to read."""
        source = f" from '{self.device}'" if self.device is not None else ""
        return (
            f"live feed {self.reference_urn} ended{source}: {self.items} item(s), "
            f"{self.bytes} byte(s), {self.overruns} lost to overrun"
        )


#: The content urn the synthetic feed delivers: opaque test frames.
MEDIA_FEED_FRAMES = "media:feed-frames"


#: Known device families and their content pairings — CLOSED, compile-time
#: knowledge, the device analog of "how a file path is read". A host opens
#: them; a cartridge runtime knows them only to refuse them.
MICROPHONE_REFERENCE = "media:audio;live;microphone"
MICROPHONE_CONTENT = "media:audio;audio-frames;pcm"
WEBCAM_REFERENCE = "media:image;live;webcam"
WEBCAM_CONTENT = "media:image;video-frame"

#: The reference of every device family: the families a cartridge's own
#: live family may not cover. (matches Rust capture::DEVICE_FAMILIES)
DEVICE_FAMILIES = (MEDIA_LIVE_SYNTHETIC, MICROPHONE_REFERENCE, WEBCAM_REFERENCE)

def content_urn_for(reference: MediaUrn) -> Optional[str]:
    """The CONTENT urn a reference's resolved feed delivers, when the
    reference belongs to a known device family. Used by main-input
    resolution: the content urn must conform to the consuming arg's
    declared urn."""
    if MediaUrn.from_string(MEDIA_LIVE_SYNTHETIC).accepts(reference):
        return MEDIA_FEED_FRAMES
    if MediaUrn.from_string(MICROPHONE_REFERENCE).accepts(reference):
        return MICROPHONE_CONTENT
    if MediaUrn.from_string(WEBCAM_REFERENCE).accepts(reference):
        return WEBCAM_CONTENT
    return None


@dataclass
class OpenedFeed:
    """Everything ``bridge_feed`` returns: the stream-level meta and the
    handle for stop. The items go to the delivery queue it was given."""

    stream_meta: Optional[dict]
    handle: LiveFeedHandle


def device_feed_refused(reference_urn: str) -> str:
    """Why a cartridge refuses a device reference: the rule that only the
    host that runs the plan opens a device feed (13.2 §Live feeds).
    (matches Rust live_feed::device_feed_refused)"""
    return (
        f"a device feed ('{reference_urn}') is opened by the host that runs the plan, "
        f"never by a cartridge (13.2 §Live feeds)"
    )


def bridge_feed(
    selector: LiveFeedSelector,
    delivery: queue.Queue,
    overruns_counter: "_Counter",
    open_device: Callable[[LiveFeedSelector, LiveFeedSink], Optional[dict]],
) -> OpenedFeed:
    """Bridge one opened feed into bounded delivery: build the ring + sink,
    hand the sink to ``open_device`` (a device backend or a cartridge's live
    family opener), and start the feeder thread enforcing the backpressure
    chain and the ``duration_ms`` stop condition. (matches Rust
    live_feed::bridge_feed)"""
    ring_cap = selector.params.get("ring", DEFAULT_RING_CAP)
    if not isinstance(ring_cap, int) or ring_cap < 1:
        raise LiveFeedError(f"live-feed 'ring' param must be a positive integer, got {ring_cap!r}")

    shared = _FeedShared(ring_cap, selector.on_overrun, overruns_counter, delivery)
    sink = LiveFeedSink(shared, selector.stop.max_items)
    stream_meta = open_device(selector, sink)

    deadline = (
        time.monotonic() + selector.stop.duration_ms / 1000.0
        if selector.stop.duration_ms is not None
        else None
    )

    def _feeder() -> None:
        last_delivered_pts: Optional[int] = None
        while True:
            entry: Optional[_RingItem] = None
            failed: Optional[str] = None
            with shared.cond:
                while True:
                    if deadline is not None and time.monotonic() >= deadline:
                        shared.stop()
                    # An overrun failure preempts remaining ring items: the
                    # feed declared on_overrun=fail, so the loss IS the
                    # outcome.
                    if shared.failed is not None:
                        failed = shared.failed
                        shared.failed = None
                        break
                    # Closed: no item more is taken, and the stream ends,
                    # unless its reader had not caught up: what the ring holds
                    # is delivered first.
                    if shared.closed and not shared.drains:
                        break
                    entry = shared.take()
                    if entry is not None or shared.closed or shared.producer_done:
                        break
                    shared.cond.wait(timeout=0.05)
            if failed is not None:
                delivery.put(LiveFeedError(failed))
            if entry is None:
                delivery.put(None)  # the stream ends
                return
            item, seq, dropped = entry.item, entry.seq, entry.dropped_before

            meta: dict = {
                "seq": seq,
                "pts_us": item.pts_us,
                "capture_ts_us": item.capture_ts_us,
            }
            if dropped > 0:
                duration_us = (
                    item.pts_us - last_delivered_pts
                    if last_delivered_pts is not None and item.pts_us >= last_delivered_pts
                    else 0
                )
                meta["gap"] = {"dropped": dropped, "duration_us": duration_us}
            last_delivered_pts = item.pts_us
            # Bounded delivery: this put blocks when the op lags — the
            # feeder stalls, the ring fills, the capture edge applies the
            # overrun policy. Exactly the chain, in order.
            delivery.put((item.payload, meta))
            with shared.lock:
                shared.delivered_items += 1
                shared.delivered_bytes += len(item.payload)

    threading.Thread(target=_feeder, daemon=True, name="live-feed-feeder").start()
    return OpenedFeed(stream_meta=stream_meta, handle=LiveFeedHandle(shared))


#: What opens one live family's feeds: handed the selector and the feed's
#: sink, it starts producing items into the sink (on a thread of its own) and
#: returns the stream-level meta for STREAM_START — the shape of a device
#: backend, so a cartridge's family is bridged exactly as a device is.
LiveFeedOpener = Callable[[LiveFeedSelector, LiveFeedSink], Optional[dict]]


#: What a live output a cartridge opens does with what a run gives it (13.2
#: §Live outputs): handed the selector record naming the feed to open and the
#: items, each the item's bytes, in order, as the run gives them, it writes
#: them out and returns when the items end; an exception fails the run, naming
#: the output.
LiveOutputOpener = Callable[[LiveFeedSelector, Iterator[bytes]], None]


@dataclass
class _LiveFamily:
    pattern: MediaUrn
    content_urn: str
    opener: LiveFeedOpener


@dataclass
class _LiveOutputFamily:
    pattern: MediaUrn
    content_urn: str
    opener: LiveOutputOpener


class LiveFamilies:
    """The live families a cartridge's runtime resolves (13.2 §Reference
    Media): the families the cartridge registered, and the live outputs it
    opens (13.2 §Live outputs). A device reference is the host's to open,
    never a cartridge's, and is refused naming that rule; any other reference
    no family covers is a hard, named error.
    (matches Rust live_feed::LiveFamilies)"""

    def __init__(self) -> None:
        self._families: List[_LiveFamily] = []
        self._outputs: List[_LiveOutputFamily] = []

    def register(self, pattern: str, content_urn: str, opener: LiveFeedOpener) -> None:
        """Register a family. ``pattern`` must be a live reference (it
        carries the ``live`` marker) and ``content_urn`` a media URN that is
        not one. A family that covers a reference a built-in device family,
        an already registered family or a registered live output also covers
        is refused, naming both: one reference has one opener."""
        parsed = self._checked_family(pattern, content_urn, "delivers")
        self._families.append(_LiveFamily(parsed, content_urn, opener))

    def register_output(self, pattern: str, content_urn: str, opener: LiveOutputOpener) -> None:
        """Register a live output: every reference ``pattern`` accepts is a
        feed that takes ``content_urn``, written by ``opener``. Refused for
        every reason a source family is (``register``), and when a source
        family or another output covers a reference it covers."""
        parsed = self._checked_family(pattern, content_urn, "takes")
        self._outputs.append(_LiveOutputFamily(parsed, content_urn, opener))

    def _checked_family(self, pattern: str, content_urn: str, carries: str) -> MediaUrn:
        """``pattern`` parsed, when it may be registered as a family that
        ``carries`` (delivers or takes) ``content_urn``; else why not."""
        try:
            parsed = MediaUrn.from_string(pattern)
        except Exception as e:
            raise LiveFeedError(f"live family '{pattern}' is not a valid media URN: {e}")
        if not parsed.is_live_feed():
            raise LiveFeedError(
                f"live family '{pattern}' does not carry the `live` marker: only a live "
                f"reference names a family"
            )
        try:
            content = MediaUrn.from_string(content_urn)
        except Exception as e:
            raise LiveFeedError(
                f"live family '{pattern}' {carries} '{content_urn}', which is not a valid "
                f"media URN: {e}"
            )
        if content.is_live_feed():
            raise LiveFeedError(
                f"live family '{pattern}' {carries} '{content_urn}', which is itself a live "
                f"reference: a feed carries content"
            )

        def overlaps(a: MediaUrn, b: MediaUrn) -> bool:
            return a.accepts(b) or b.accepts(a)

        for device in DEVICE_FAMILIES:
            if overlaps(MediaUrn.from_string(device), parsed):
                raise LiveFeedError(
                    f"live family '{pattern}' covers references the built-in device family "
                    f"'{device}' covers, which capdag opens itself"
                )
        registered = [f.pattern for f in self._families] + [o.pattern for o in self._outputs]
        for existing in registered:
            if overlaps(existing, parsed):
                raise LiveFeedError(
                    f"live family '{pattern}' covers references '{existing}', "
                    f"registered already, covers too: one reference has one opener"
                )
        return parsed

    def _find_output(self, reference: MediaUrn) -> Optional[_LiveOutputFamily]:
        return next((o for o in self._outputs if o.pattern.accepts(reference)), None)

    def is_output(self, reference: MediaUrn) -> bool:
        """Whether ``reference`` is a live output this runtime registered: a
        run writes to it, so it is never opened as a source."""
        return self._find_output(reference) is not None

    def output_for(self, reference: MediaUrn) -> Optional[Tuple[LiveOutputOpener, str]]:
        """The opener of the live output ``reference`` names, and the content
        it takes; None when no registered output covers it."""
        output = self._find_output(reference)
        if output is None:
            return None
        return output.opener, output.content_urn

    def _find(self, reference: MediaUrn) -> Optional[_LiveFamily]:
        return next((f for f in self._families if f.pattern.accepts(reference)), None)

    def content_urn_for(self, reference: MediaUrn) -> Optional[str]:
        """The content a reference's feed delivers: the registered family's
        that covers it. None when no registered family covers the reference —
        a device reference among them, which only the host opens."""
        family = self._find(reference)
        if family is not None:
            return family.content_urn
        return None

    def open(
        self,
        reference_urn: str,
        selector: LiveFeedSelector,
        delivery: queue.Queue,
        overruns_counter: "_Counter",
    ) -> OpenedFeed:
        """Open the feed a reference names, through the registered family
        that covers it. A device reference is refused (``device_feed_refused``):
        the host that runs the plan opens it. A live output is never opened as
        a source, and a reference no family covers is refused, naming it."""
        try:
            reference = MediaUrn.from_string(reference_urn)
        except Exception as e:
            raise LiveFeedError(
                f"live-feed reference URN '{reference_urn}' is not a valid media URN: {e}"
            )
        if content_urn_for(reference) is not None:
            raise LiveFeedError(device_feed_refused(reference_urn))
        if self.is_output(reference):
            raise LiveFeedError(
                f"live reference '{reference_urn}' is a live output: a run writes to it, and "
                f"it is never opened as a source"
            )
        family = self._find(reference)
        if family is None:
            raise LiveFeedError(
                f"live reference '{reference_urn}' is in no live family this cartridge registered"
            )
        return bridge_feed(selector, delivery, overruns_counter, family.opener)


def synthetic_open(selector: LiveFeedSelector, sink: LiveFeedSink) -> Optional[dict]:
    """The built-in deterministic feed (``media:live;synthetic``): a
    logical clock emitting ``items`` payloads of ``item_bytes`` bytes every
    ``interval_ms`` (params; defaults 10 × 32B × 10ms). ``pts_us`` is the
    LOGICAL clock (i × interval) so tests are deterministic;
    ``capture_ts_us`` is wall clock. ``interval_ms = 0`` floods — with a
    small ``ring`` and a slow consumer this exercises real overruns
    without hardware."""
    items = int(selector.params.get("items", 10))
    interval_ms = int(selector.params.get("interval_ms", 10))
    item_bytes = max(1, int(selector.params.get("item_bytes", 32)))

    def _capture() -> None:
        start = int(time.time() * 1_000_000)
        for i in range(items):
            if sink.is_closed():
                break
            pushed = sink.push(
                LiveFeedItem(
                    payload=bytes([i % 256]) * item_bytes,
                    pts_us=i * interval_ms * 1000,
                    capture_ts_us=start + i * interval_ms * 1000,
                )
            )
            if not pushed:
                break
            if interval_ms > 0:
                time.sleep(interval_ms / 1000.0)
        sink.finish()

    threading.Thread(target=_capture, daemon=True, name="synthetic-feed").start()
    return {"feed": "synthetic", "interval_ms": interval_ms}
