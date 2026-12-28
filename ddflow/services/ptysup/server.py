"""The supervisor loop: one pty, one child, many clients, never blocked (RS-pty-supervisor).

A single-threaded selector loop owns the pty master. Output is read ALWAYS (a pty nobody drains
blocks the child): each chunk goes to the replay ring, through the lane's io log, and to every
attached client's bounded queue; a client that does not read is disconnected when its queue passes
``client_buffer_bytes``, the lane is never slowed down for it. Input comes from the single WRITER
lease (the first ``rw`` attach); everyone else is read-only. Ownership is fenced at the supervisor
(Kleppmann's token at the resource): a hello carrying a lower epoch than the supervisor has seen is
refused, a higher one raises the floor and evicts the clients of the old epoch.

When the child exits the supervisor drains what is left, writes the exit frame and the state file,
tells the clients, lingers so an attached client can read the tail, and ends. It never outlives
its lane, and it ends the lane when its socket is deleted (`_look_at_door`).
"""

from __future__ import annotations

import codecs
import signal
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...adapters.clock import DEFAULT as CLOCK
from ...adapters.clock import Clock
from ...adapters.duplex import Listener, Stream, StreamError
from ...adapters.poller import READ, WRITE, Poller
from ...adapters.pty import PtySession
from ...config import Config
from . import spec as SP
from . import wire as W

#: Signals a client may send to the lane's process group, by name.
SIGNALS = {
    "TERM": signal.SIGTERM,
    "INT": signal.SIGINT,
    "HUP": signal.SIGHUP,
    "KILL": signal.SIGKILL,
    "WINCH": signal.SIGWINCH,
    "QUIT": signal.SIGQUIT,
}
_READS = 16  #: reads of the pty master per readiness event: the loop stays fair to the sockets
_CHUNK = 65_536  #: bytes of one pty read
_DRAIN_READS = 64  #: reads after the child exited to collect what is left in the pty buffer
_TICK_S = 0.2  #: longest the loop sleeps without an event: timers (hello, flush, grace) are checked this often
_NAME_MAX = 64  #: a client's self-chosen name is cut here in every status and log line


@dataclass
class Client:
    sock: Stream
    cid: int
    dec: W.Decoder
    since: float
    deadline: float
    mode: str = ""  #: "" until hello, then ro | rw | ctl
    name: str = ""
    owner: str = ""
    epoch: int = 0
    out: deque = field(default_factory=deque)
    out_bytes: int = 0
    bytes_in: int = 0
    bye: bool = False  #: close once the queue is written

    @property
    def attached(self) -> bool:
        return bool(self.mode)


class Supervisor:
    """One lane's supervisor. ``io`` is an `IoLog` (or None: output is drained and not kept)."""

    def __init__(
        self,
        *,
        spec: SP.Spec,
        cfg: Config,
        work_dir: Path,
        session: PtySession,
        listener: Listener,
        poller: Poller,
        clock: Clock = CLOCK,
        io: Any = None,
        on_state: Any = None,
    ) -> None:
        self.spec, self.work_dir = spec, work_dir
        self.cfg = cfg.pty_sup
        self.session, self.listener, self.io = session, listener, io
        self.poller, self.clock = poller, clock
        self.owner, self.epoch = spec.owner, spec.epoch
        self.clients: dict[int, Client] = {}
        self.writer: int = 0
        self._next = 0
        self.ring = bytearray()
        self.pending_in = bytearray()
        self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.in_decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        self.out_bytes = self.in_bytes = 0
        self.rows, self.cols = int(self.cfg.rows), int(self.cfg.cols)
        self.started = self.clock.wall()
        self.ended = 0.0
        self.ended_mono = 0.0
        self.exit_code: int | None = None
        self.exit_signal = 0
        self.stop_deadline = 0.0
        self.stop_reason = ""
        self.stopping = False
        self.pending_stop = (
            ""  #: set by a signal handler (flag only); the loop acts on it in `_tick`
        )
        self.last_output = self.clock.monotonic()
        #: `_look_at_door`: when to look next, and since when no one can come in (None: they can).
        self._next_look = self.last_output
        self._shut_since: float | None = None
        self._closed = self._lost = False
        self.on_state = on_state or (lambda _s: None)
        self.seen_at_exit: set[int] = set()
        self.poller.register(session, READ, "pty")
        self.poller.register(listener, READ, "listen")

    # -- the loop ---------------------------------------------------------------------------

    def run(self) -> int:
        """Serve until the child has ended and the linger is over; the child's exit code (or 128+signal)."""
        self._log(
            "meta",
            "start",
            f"pid {self.session.process_id()}; supervisor owner {self.owner or '-'} epoch {self.epoch}; {self.rows}x{self.cols}",
        )
        while not self.step(_TICK_S):
            pass
        self._close()
        return self.exit_code if self.exit_code is not None else 128 + self.exit_signal

    def step(self, timeout: float) -> bool:
        """One pass of the loop: wait up to ``timeout`` for readiness, serve what is ready, run the
        timers. True when the lane has ended and the linger is over (nothing more to serve). A test
        drives a supervisor wired to fakes one `step` at a time."""
        for tag, mask in self.poller.wait(timeout):
            self._dispatch(tag, mask)
        self._tick()
        return self._finished()

    def note_stop(self, why: str) -> None:
        """For a signal handler: record that a stop was asked and do nothing else. A handler runs
        between two bytecodes of the loop, possibly inside a log write; the loop does the stop."""
        self.pending_stop = self.pending_stop or why

    def request_stop(self, why: str) -> None:
        """Ask the lane to end (SIGTERM to its group, SIGKILL after the grace); idempotent."""
        if self.ended or self.stopping:
            return
        self.stopping, self.stop_reason = True, why
        self._log("meta", "marker", f"stop requested: {why}")
        self._signal(signal.SIGTERM)
        self.stop_deadline = self.clock.monotonic() + float(self.cfg.stop_grace_s)

    def _dispatch(self, tag: Any, mask: int) -> None:
        if tag == "pty":
            if mask & READ:
                self._read_pty()
            if mask & WRITE:
                self._write_pty()
        elif tag == "listen":
            self._accept()
        elif isinstance(tag, Client) and tag.cid in self.clients:
            if mask & READ:
                self._read_client(tag)
            if mask & WRITE and tag.cid in self.clients:
                self._write_client(tag)

    def _tick(self) -> None:
        now = self.clock.monotonic()
        if self.pending_stop:
            why, self.pending_stop = self.pending_stop, ""
            self.request_stop(why)
        if not self.ended and self.session.poll() is not None:
            self._on_exit()
        if now >= self._next_look and not self.ended:
            self._look_at_door(now)
        if self.stopping and not self.ended and self.stop_deadline and now >= self.stop_deadline:
            self._log(
                "meta", "marker", f"no exit {self.cfg.stop_grace_s:g}s after SIGTERM: SIGKILL"
            )
            self._signal(signal.SIGKILL)
            self.stop_deadline = 0.0
        if self.io is not None and now - self.last_output >= float(self.cfg.idle_flush_s):
            self.io.flush()
            self.last_output = now
        for c in list(self.clients.values()):
            if not c.attached and now >= c.deadline:
                self._drop(c, "no hello in time")

    def lost(self) -> bool:
        """Whether its socket was deleted or replaced: the folder is not this supervisor's any more.
        Looked at each time; what cannot be told is as it was, and so is a closed listener."""
        here = None if self._closed else self.listener.reachable()
        if here is not None:
            self._lost = not here
        return self._lost

    def _look_at_door(self, now: float) -> None:
        """Stop the lane once its socket has been gone for the stop grace with nobody attached: its
        folder was deleted, and no one can attach or stop it any more, also not when the folder, or a
        new supervisor's socket, is there again. The death of its owner is no reason: to outlive
        that is what it is for."""
        grace = float(self.cfg.stop_grace_s)
        self._next_look = now + grace / 10
        if not self.lost() or any(c.attached for c in self.clients.values()):
            self._shut_since = None
            return
        if self._shut_since is None:
            self._shut_since = now
        elif now - self._shut_since >= grace:
            self.request_stop(f"its socket {SP.socket_path(self.work_dir)} is gone")

    def _finished(self) -> bool:
        if not self.ended:
            return False
        waited = (
            self.clock.monotonic() - self.ended_mono
        )  # a monotonic clock: a stepped wall clock must not hold the supervisor up
        if waited >= float(self.cfg.exit_linger_s):
            return True
        return bool(self.seen_at_exit) and not (self.seen_at_exit & set(self.clients))

    # -- the pty ----------------------------------------------------------------------------

    def _read_pty(self) -> None:
        for _ in range(_READS):
            data = self.session.read(_CHUNK)
            if data is None:
                return
            if not data:  # the slave side is closed: the child (and its group) is gone
                self._eof()
                return
            self._output(data)

    def _eof(self) -> None:
        """The pty reports no more output: stop watching it (the child's exit is seen by the tick)."""
        try:
            self.poller.unregister(self.session)
        except KeyError:
            pass

    def _output(self, data: bytes) -> None:
        self.out_bytes += len(data)
        self.last_output = self.clock.monotonic()
        cap = int(self.cfg.ring_bytes)
        if cap:
            self.ring += data
            if len(self.ring) > cap:
                del self.ring[: len(self.ring) - cap]
        if self.io is not None:
            self.io.feed("out", "pty", self.decoder.decode(data))
        packet = W.pack(W.OUTPUT, data)
        for c in list(self.clients.values()):
            if c.attached:
                self._queue(c, packet)

    def _write_pty(self) -> None:
        if self.pending_in:
            n = self.session.write(bytes(self.pending_in[:_CHUNK]))
            del self.pending_in[:n]
        if not self.pending_in:
            self._interest_pty()

    def _interest_pty(self) -> None:
        try:
            mask = READ | (WRITE if self.pending_in else 0)
            self.poller.modify(self.session, mask, "pty")
        except KeyError:
            pass

    def _signal(self, sig: int) -> None:
        """Signal the lane's process group (the child leads one)."""
        if not self.ended:
            self.session.signal_group(sig)

    # -- the end ----------------------------------------------------------------------------

    def _on_exit(self) -> None:
        for _ in range(_DRAIN_READS):  # what the child wrote last is still in the pty buffer
            data = self.session.read(_CHUNK)
            if not data:
                break
            self._output(data)
        rc = int(self.session.poll() or 0)
        self.exit_code, self.exit_signal = (rc, 0) if rc >= 0 else (None, -rc)
        self.ended = self.clock.wall()  # recorded; the linger is timed on `ended_mono`
        self.ended_mono = self.clock.monotonic()
        how = f"exit {rc}" if rc >= 0 else f"signal {-rc}"
        stopped = f"; {self.stop_reason}" if self.stop_reason else ""
        if self.io is not None:
            self.io.finish(f"{how} (pty child pid {self.session.process_id()}){stopped}")
        if self.writer:
            self.writer = 0
        self.seen_at_exit = {c.cid for c in self.clients.values() if c.attached}
        packet = W.pack_json(W.EXIT, self._exit_info())
        for c in list(self.clients.values()):
            if c.attached:
                self._queue(c, packet)
        self.on_state(self)

    def _exit_info(self) -> dict[str, Any]:
        return {"code": self.exit_code, "signal": self.exit_signal, "ended": self.ended}

    def _close(self) -> None:
        for c in list(self.clients.values()):
            self._drop(c, "supervisor ended", quiet=True)
        try:
            self.poller.unregister(self.listener)
        except KeyError:
            pass
        self.on_state(self)  # the last one, while the socket still keeps a replacement out
        self._closed = True
        self.listener.close()
        self.poller.close()

    # -- clients ----------------------------------------------------------------------------

    def _accept(self) -> None:
        for _ in range(_READS):
            try:
                sock = self.listener.accept()
            except StreamError:
                return
            if sock is None:
                return
            if not sock.peer_is_me() or len(self.clients) >= int(self.cfg.max_clients) * 2:
                sock.close()  # another user, or a flood of unspoken connections: no slot, no reply
                continue
            self._next += 1
            c = Client(
                sock,
                self._next,
                W.Decoder(int(self.cfg.max_packet_bytes)),
                self.clock.wall(),
                self.clock.monotonic() + float(self.cfg.hello_timeout_s),
            )
            self.clients[c.cid] = c
            self.poller.register(sock, READ, c)

    def _read_client(self, c: Client) -> None:
        try:
            data = c.sock.recv(_CHUNK)
        except StreamError:
            self._drop(c, "connection error")
            return
        if data is None:
            return
        if not data:
            self._drop(c, "detached")
            return
        try:
            packets = c.dec.feed(data)
        except W.WireError as exc:
            self._drop(c, f"protocol error: {exc}")
            return
        for kind, payload in packets:
            if c.cid not in self.clients:
                return
            self._packet(c, kind, payload)

    def _packet(self, c: Client, kind: bytes, payload: bytes) -> None:
        if kind == W.STATUS:
            self._queue(c, W.pack_json(W.REPLY, self.status()))
        elif kind == W.HELLO:
            if c.attached:
                self._refuse(c, "already said hello")
            else:
                self._hello(c, W.unjson(payload))
        elif not c.attached:
            self._drop(c, "packet before hello", refuse=True)
        elif kind == W.DETACH:
            c.bye = True
            self._queue(c, W.pack(W.BYE))
        elif kind == W.INPUT:
            self._input(c, payload)
        elif kind == W.RESIZE:
            self._resize(c, W.unjson(payload))
        elif kind == W.REDRAW:
            self._need(c, ("rw", "ctl"), "redraw") and self._winch()
        elif kind == W.SIGNAL:
            self._send_signal(c, W.unjson(payload))
        else:
            self._refuse(c, "not a client packet")

    def _need(self, c: Client, modes: tuple[str, ...], what: str) -> bool:
        if c.mode in modes:
            return True
        self._refuse(c, f"{what} needs a {' or '.join(modes)} attach; this one is {c.mode}")
        return False

    def _hello(self, c: Client, h: dict[str, Any]) -> None:
        """Admit a client or refuse it with a reason; the order is: protocol, mode, fence, client cap, writer
        lease (each judged as if the old owner's clients of an adoption were gone); an admitted adopter
        then raises the floor and evicts them."""
        mode, owner, epoch = (
            str(h.get("mode") or "ro"),
            str(h.get("owner") or "")[:128],
            _int(h.get("epoch")),
        )
        if why := self._hello_refusal(h, mode, owner, epoch):
            return self._drop(c, why, refuse=True)
        if (
            epoch > self.epoch
        ):  # an adopter, admitted: the old owner's clients, its writer lease with them, go
            self._raise_floor(owner, epoch)
        c.mode, c.owner, c.epoch = mode, owner, epoch
        c.name = str(h.get("client") or f"client-{c.cid}")[:_NAME_MAX]
        if mode == "rw":
            self.writer = c.cid
        replay = self._replay(h) if mode != "ctl" else b""
        self._queue(c, W.pack_json(W.ACCEPT, {**self.status(), "replay": len(replay)}))
        if replay:
            self._queue(c, W.pack(W.OUTPUT, replay))
        if mode == "rw":
            self._fit(c, h)
        if self.ended:
            self._queue(c, W.pack_json(W.EXIT, self._exit_info()))
            self.seen_at_exit.add(c.cid)
        self._log(
            "meta", "marker", f"attach {c.mode} {c.name} (owner {c.owner or '-'} epoch {c.epoch})"
        )
        self.on_state(self)

    def _hello_refusal(self, h: dict[str, Any], mode: str, owner: str, epoch: int) -> str:
        """Why this hello is refused ('' to admit). Nothing is changed here: an adopter (a higher
        epoch) is judged as if the clients of older epochs were already gone, and the floor is raised
        by `_hello` only once it is admitted, so a refused adoption fences nobody."""
        if h.get("v") != W.PROTOCOL:
            return f"protocol {h.get('v')!r}: this supervisor speaks {W.PROTOCOL}"
        if mode not in ("ro", "rw", "ctl"):
            return f"mode {mode[:20]!r} is not ro, rw or ctl"
        if why := self._fence(owner, epoch):
            return why
        gone = self._fenced_by(epoch)
        if sum(1 for x in self.clients.values() if x.attached and x.cid not in gone) >= int(
            self.cfg.max_clients
        ):
            return f"{self.cfg.max_clients} clients are attached (the cap)"
        if mode != "rw":
            return ""
        if self.ended:
            return "the lane has ended: attach read-only"
        held = self.clients.get(self.writer)
        if held is not None and held.cid not in gone:
            return f"the writer lease is held by {held.name or 'client ' + str(held.cid)} since {int(held.since)}; attach read-only (mode ro) or wait for it to detach"
        return ""

    def _fenced_by(self, epoch: int) -> set[int]:
        """The attached clients a hello of ``epoch`` would evict: those of an older, known epoch."""
        if epoch <= self.epoch:
            return set()
        return {x.cid for x in self.clients.values() if x.attached and 0 < x.epoch < epoch}

    def _fence(self, owner: str, epoch: int) -> str:
        if epoch <= 0:
            return (
                ""  # no owner known (a person at a shell, or [lane_owner] fence = off): not judged
            )
        if epoch < self.epoch:
            return f"stale epoch: this lane is at epoch {self.epoch} (owner {self.owner or '?'}); you hold epoch {epoch}. The lane was adopted: stop writing as its owner"
        if epoch == self.epoch and self.owner and owner and owner != self.owner:
            return f"owner {owner} is not the owner at epoch {self.epoch} ({self.owner})"
        return ""

    def _raise_floor(self, owner: str, epoch: int) -> None:
        old = (self.owner, self.epoch)
        self.owner, self.epoch = owner, epoch
        self._log(
            "meta",
            "marker",
            f"owner floor raised from epoch {old[1]} ({old[0] or '-'}) to epoch {epoch} ({owner or '-'}): clients of older epochs are disconnected",
        )
        for x in list(self.clients.values()):
            if x.attached and 0 < x.epoch < epoch:
                self._drop(x, f"fenced: the lane was adopted at epoch {epoch}", refuse=True)

    def _replay(self, h: dict[str, Any]) -> bytes:
        """The newest output a hello may have: what it asked for, at most ``replay_bytes``."""
        want = h.get("replay")
        n = (
            int(self.cfg.replay_bytes)
            if want is None
            else min(max(0, _int(want)), int(self.cfg.replay_bytes))
        )
        n = min(n, len(self.ring))
        return bytes(self.ring[-n:]) if n else b""

    def _fit(self, c: Client, h: dict[str, Any]) -> None:
        """The writer's terminal size becomes the pty's, and the lane is asked to repaint."""
        if not self.cfg.redraw_on_attach:
            return
        self._resize(c, h)
        self._winch()

    def _resize(self, c: Client, h: dict[str, Any]) -> None:
        if not self._need(c, ("rw",), "resize"):
            return
        rows, cols = _int(h.get("rows")), _int(h.get("cols"))
        if rows > 0 and cols > 0 and not self.ended:
            try:
                self.session.resize(min(rows, 9999), min(cols, 9999))
                self.rows, self.cols = rows, cols
            except OSError:
                pass

    def _winch(self) -> None:
        self._signal(signal.SIGWINCH)

    def _input(self, c: Client, data: bytes) -> None:
        if c.cid != self.writer:
            return self._refuse(
                c, "input needs the writer lease (attach rw); this client is read-only"
            )
        if self.ended:
            return self._refuse(c, "the lane has ended")
        if len(self.pending_in) + len(data) > int(self.cfg.input_buffer_bytes):
            return self._refuse(
                c,
                f"input refused: {len(self.pending_in)} bytes are still waiting for the lane to read them (cap {self.cfg.input_buffer_bytes})",
            )
        self.pending_in += data
        c.bytes_in += len(data)
        self.in_bytes += len(data)
        if self.cfg.log_input and self.io is not None:
            self.io.feed("in", "pty", self.in_decoder.decode(data))
        self._interest_pty()

    def _send_signal(self, c: Client, h: dict[str, Any]) -> None:
        if not self._need(c, ("rw", "ctl"), "signal"):
            return
        name = str(h.get("sig") or "").upper()
        if name == "STOP":
            self.request_stop(f"asked by {c.name}")
        elif name in SIGNALS:
            self._log("meta", "marker", f"signal {name} from {c.name}")
            self._signal(SIGNALS[name])
        else:
            self._refuse(c, f"signal {name[:12]!r} is not one of STOP, {', '.join(SIGNALS)}")

    # -- sending ----------------------------------------------------------------------------

    def _queue(self, c: Client, packet: bytes) -> None:
        if c.cid not in self.clients:
            return
        if c.out_bytes + len(packet) > int(self.cfg.client_buffer_bytes):
            return self._drop(
                c,
                f"not reading: {c.out_bytes} bytes queued (cap {self.cfg.client_buffer_bytes}); reattach to replay",
            )
        c.out.append(packet)
        c.out_bytes += len(packet)
        self._interest(c)

    def _refuse(self, c: Client, why: str) -> None:
        self._queue(c, W.pack_json(W.REFUSE, {"reason": why}))

    def _interest(self, c: Client) -> None:
        mask = READ | (WRITE if c.out else 0)
        try:
            self.poller.modify(c.sock, mask, c)
        except KeyError:
            pass

    def _write_client(self, c: Client) -> None:
        while c.out:
            head = c.out[0]
            try:
                n = c.sock.send(head)  # the bytes taken now: 0 means the client's buffer is full
            except StreamError:
                return self._drop(c, "connection error", quiet=True)
            c.out_bytes -= n
            if n < len(head):
                c.out[0] = head[n:]
                return
            c.out.popleft()
        if c.bye:
            return self._drop(c, "detached")
        self._interest(c)

    def _drop(self, c: Client, why: str, *, refuse: bool = False, quiet: bool = False) -> None:
        if c.cid not in self.clients:
            return
        if (
            refuse and not c.out
        ):  # one best-effort attempt (a client with a backlog gets none: a partial packet helps nobody)
            try:
                c.sock.send(W.pack_json(W.REFUSE, {"reason": why}))
            except StreamError:
                pass
        del self.clients[c.cid]
        try:
            self.poller.unregister(c.sock)
        except KeyError:
            pass
        c.sock.close()
        if self.writer == c.cid:
            self.writer = 0
        if c.attached and not quiet:
            self._log(
                "meta", "marker", f"{c.mode} client {c.name} gone ({why}); {c.bytes_in} input bytes"
            )
            self.on_state(self)

    # -- facts ------------------------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        head = self.io.head() if self.io is not None else (0, "")
        wr = self.clients.get(self.writer)
        return {
            "v": W.PROTOCOL,
            "lane": self.spec.lane,
            "state": "exited" if self.ended else "running",
            "child_pid": self.session.process_id(),
            "exit_code": self.exit_code,
            "signal": self.exit_signal,
            "started": self.started,
            "ended": self.ended,
            "owner": self.owner,
            "epoch": self.epoch,
            "rows": self.rows,
            "cols": self.cols,
            "out_bytes": self.out_bytes,
            "in_bytes": self.in_bytes,
            "writer": wr.name if wr else "",
            "clients": [
                {"id": x.cid, "mode": x.mode, "name": x.name, "since": x.since, "epoch": x.epoch}
                for x in self.clients.values()
                if x.attached
            ],
            "log": {
                "seq": head[0],
                "hash": head[1],
                "failed": getattr(self.io, "failed", "") if self.io is not None else "",
            },
            "stopping": self.stopping,
        }

    def _log(self, direction: str, kind: str, text: str) -> None:
        if self.io is not None:
            self.io.frame(direction, kind, text)


def _int(v: Any) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0
