"""One cartridge at its host (14.1 §The process).

Where a cartridge stands with its host, its process, and the calls it serves are
one state, and what each event does to it is the proved model's
(``formal/CapDAG/Bifaci/Hosted.lean``). This module holds what the model has no
use for: the process itself and its start. The calls kept while it starts, the
words of a refusal and the clock are
:class:`~capdag.bifaci.host_runtime.CartridgeHost`'s.

A start runs beside the host's loop, so no other cartridge waits for it. What it
came to returns to the loop as an event, and the model says what becomes of the
process and of the calls that waited: a cartridge refused or retired meanwhile is
stopped, and stays as it is."""

import logging
import os
import queue
import subprocess
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from capdag.bifaci import cartridge_log, launch
from capdag.bifaci.bundle_manifest import BundleError, verify_content
from capdag.bifaci.cartridge_start import CARTRIDGE_START_TIMEOUT
from capdag.bifaci.death import EXIT_WAIT_LIMIT, describe_exit
from capdag.bifaci.frame import Limits
from capdag.bifaci.io import FrameReader, FrameWriter, handshake, verify_identity
from capdag.bifaci.relay_switch import CartridgeAttachmentError, CartridgeAttachmentErrorKind

#: How long a stopped cartridge's stderr drain is given to read the last lines
#: it wrote, in seconds.
STDERR_DRAIN_GRACE = 0.5

#: How much of a cartridge's stderr a death report quotes: the end of it.
STDERR_TAIL_LIMIT = 2000


def attachment_error_now(kind: CartridgeAttachmentErrorKind, message: str) -> CartridgeAttachmentError:
    """An attachment error of now."""
    return CartridgeAttachmentError(kind=kind, message=message, detected_at_unix_seconds=int(time.time()))


class CartridgeProcess:
    """A cartridge that has greeted its host: its process, or the connection an
    attached one came on (``popen`` is ``None``)."""

    def __init__(
        self,
        path: str,
        popen: Optional[subprocess.Popen] = None,
        reader: Optional[FrameReader] = None,
        writer: Optional[FrameWriter] = None,
    ):
        self.path = path
        self.popen = popen
        self.reader = reader
        self.writer = writer
        # Ordered and without bound: what the switch sends is bounded by the
        # credit each stream was given. None ends the writer thread.
        self.writer_queue: "queue.Queue" = queue.Queue()
        # What it said in its greeting.
        self.manifest: bytes = b""
        self.limits: Limits = Limits.default()
        self.pool_states: Dict[str, Any] = {}
        self.cap_groups: List[Any] = []
        # The cartridge's stderr, drained CONTINUOUSLY by a thread for the
        # process's whole life (the reference host forwards it line by line). A
        # pipe nobody reads fills its 64 KiB buffer and then blocks the
        # cartridge's next write — inside whatever it was doing; DEVNULL hides
        # every complaint a living cartridge makes and every crash message a
        # dying one leaves. The bounded tail is what the death report quotes.
        self._stderr_lock = threading.Lock()
        self._stderr_tail = ""
        self._stderr_thread: Optional[threading.Thread] = None

    def drain_stderr(self, stream: Any) -> None:
        """Drain the process's stderr line by line for its whole life, ending at
        EOF (the process closed stderr, normally at death). A cartridge logs
        through LOG frames and writes nothing here itself, so what comes is a
        native library's print or a crash message: each line is logged at debug
        on :data:`cartridge_log.HOST_LOGGER`, and the end of it is kept for a
        death report. Mirrors the reference host's stderr drain."""
        name = os.path.basename(self.path)
        logger = logging.getLogger(cartridge_log.HOST_LOGGER)

        def run() -> None:
            with stream:
                for raw in iter(stream.readline, b""):
                    line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                    if not line:
                        continue
                    logger.debug("[cartridge stderr] %s: %s", name, line)
                    with self._stderr_lock:
                        self._stderr_tail = (self._stderr_tail + line + "\n")[-STDERR_TAIL_LIMIT:]

        self._stderr_thread = threading.Thread(target=run, name=f"cartridge-stderr[{name}]", daemon=True)
        self._stderr_thread.start()

    def last_stderr(self) -> str:
        """The end of what a process that has ended wrote on stderr: its end ends
        the stream, and the drain is given :data:`STDERR_DRAIN_GRACE` to read to
        its last line. A descendant still holding the pipe keeps it open; what
        was read by then is what is taken."""
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=STDERR_DRAIN_GRACE)
        with self._stderr_lock:
            return self._stderr_tail.rstrip()

    def discard(self) -> None:
        """Stop the process and collect it, without waiting for that. An attached
        connection has none: its writer ends."""
        self.writer_queue.put(None)
        popen = self.popen
        if popen is None:
            return
        launch.end(popen)
        threading.Thread(target=popen.wait, name="cartridge-collect", daemon=True).start()


class CartridgeStart:
    """A start under way. A host that ends abandons it: the process is stopped
    whenever it comes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._popen: Optional[subprocess.Popen] = None
        self._abandoned = False

    def begun(self, popen: subprocess.Popen) -> None:
        with self._lock:
            self._popen = popen
            if self._abandoned:
                launch.end(popen)

    def abandon(self) -> None:
        with self._lock:
            self._abandoned = True
            if self._popen is not None:
                launch.end(self._popen)


@dataclass(frozen=True)
class StartSpec:
    """What a start needs to know of its cartridge."""

    path: str
    interpreter: Optional[str] = None
    #: A bundled cartridge's directory, ``dir``, is held to ``sha256``, the hash
    #: its build recorded of it.
    bundled: bool = False
    dir: str = ""
    id: str = ""
    version: str = ""
    sha256: str = ""


@dataclass
class StartOutcome:
    """What a start came to: the process, or why there is none."""

    start: CartridgeStart
    process: Optional[CartridgeProcess] = None
    refused: Optional[CartridgeAttachmentError] = None


@dataclass
class _Greeting:
    #: It has said its HELLO.
    said: bool = False
    refused: Optional[CartridgeAttachmentError] = None
    ended: threading.Event = field(default_factory=threading.Event)


def start_hosted(
    spec: StartSpec,
    start: CartridgeStart,
    parse_cap_groups: Callable[[bytes], List[Any]],
    limit: float = CARTRIDGE_START_TIMEOUT,
) -> StartOutcome:
    """Start a cartridge: its process, its greeting, and the identity check that
    proves the whole path to it. All of it has ``limit`` seconds, from the
    spawn. Called without the host's lock: it may take as long."""
    Kind = CartridgeAttachmentErrorKind

    def failed(kind: CartridgeAttachmentErrorKind, message: str) -> StartOutcome:
        return StartOutcome(start, refused=attachment_error_now(kind, message))

    if not spec.path:
        return failed(
            Kind.ENTRY_POINT_MISSING,
            "the cartridge came on a connection that has ended, and there is no program to start it from",
        )

    # A bundled cartridge is held to the hash its build recorded each time it is
    # started: discovery took its caps from the signed manifest and read none of
    # its bytes, so this is where a changed bundle is caught, just before the
    # bytes run.
    if spec.bundled:
        try:
            verify_content(spec.id, spec.version, spec.dir, spec.sha256)
        except BundleError as refusal:
            return failed(Kind.MISPLACED, str(refusal))

    try:
        # Through the launcher: a dev cartridge's entry may be a script, and a
        # published one is a binary. The level this host listens at is the level
        # the cartridge sends its log at, as LOG frames (cartridge_log). In a
        # process group of its own, and ended with this process however it ends
        # (`launch.spawn`).
        popen = launch.spawn(
            launch.command(spec.path, spec.interpreter),
            env=cartridge_log.child_env(),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except Exception as e:
        return failed(Kind.ENTRY_POINT_MISSING, f"failed to start cartridge: {e}")
    start.begun(popen)
    process = CartridgeProcess(spec.path, popen, FrameReader(popen.stdout), FrameWriter(popen.stdin))
    process.drain_stderr(popen.stderr)

    # A process that ends before it greets ends its output, which ends the wait
    # at once.
    greeting = _Greeting()

    def greet() -> None:
        kind, what = Kind.HANDSHAKE_FAILED, "HELLO failed"
        try:
            said = handshake(process.reader, process.writer)
            greeting.said = True
            process.manifest, process.limits, process.pool_states = said.manifest, said.limits, said.pool_states
            kind, what = Kind.MANIFEST_INVALID, "greeted with a manifest that cannot be taken"
            process.cap_groups = parse_cap_groups(said.manifest)
            kind, what = Kind.IDENTITY_REJECTED, "identity verification failed"
            verify_identity(process.reader, process.writer)
        except Exception as e:  # the start's failure, said below
            greeting.refused = attachment_error_now(getattr(e, "attachment_kind", kind), f"{what}: {e}")
        greeting.ended.set()

    threading.Thread(target=greet, name="cartridge-greeting", daemon=True).start()
    in_time = greeting.ended.wait(timeout=limit)
    if in_time and greeting.refused is None:
        return StartOutcome(start, process=process)

    if not in_time:
        # Its output may stay open, held by a process it left: what was said by
        # now is all.
        launch.end(popen)
        refused = attachment_error_now(
            *(
                (
                    Kind.IDENTITY_REJECTED,
                    f"Cartridge '{spec.path}' greeted its host but did not answer the identity check "
                    f"within {limit:g} s of starting, so it was stopped",
                )
                if greeting.said
                else (
                    Kind.HANDSHAKE_FAILED,
                    f"Cartridge '{spec.path}' was started but did not greet its host within {limit:g} s, so it was stopped",
                )
            )
        )
    else:
        refused = greeting.refused
        how = ""
        if refused.kind is Kind.HANDSHAKE_FAILED:
            # It said nothing that is a greeting: how it ended says more.
            try:
                how = f"ended while starting ({describe_exit(launch.collect(popen, EXIT_WAIT_LIMIT))}): "
            except subprocess.TimeoutExpired:
                how = "did not start: "
        refused.message = f"Cartridge '{spec.path}' {how}{refused.message}"
    launch.end(popen)
    popen.wait()
    try:
        popen.stdin.close()
    except BrokenPipeError:
        pass  # What a cartridge that has ended was still to be told.
    tail = process.last_stderr()
    if tail:
        refused.message += f". stderr:\n{tail}"
    return StartOutcome(start, refused=refused)
