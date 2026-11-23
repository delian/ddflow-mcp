"""Talk to a pty supervisor: status, send, signal, and an interactive attach (RS-pty-supervisor).

Every call is bounded by a timeout and ends with the connection closed. A refusal (stale epoch,
writer lease held, lane ended) comes back as a reason, never as an exception; a supervisor that does
not answer is `unreachable`, which the caller reads against the state file (`spec.read_state`).
"""

from __future__ import annotations

import selectors
import signal
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ...adapters import proc as P
from ...adapters import pty as PT
from ...adapters.clock import DEFAULT as CLOCK
from . import wire as W

_CHUNK = 65_536  #: bytes of one socket or terminal read
_TICK_S = 0.25  #: how often an attach looks for a terminal resize while the terminal and the socket are quiet
_MAX_PACKET = 1_048_576  #: the largest packet a client accepts from a supervisor: a client is not a place to hold more


@dataclass
class Hello:
    """What an attach says about itself: mode (ro, rw, ctl), the control session and epoch it acts as."""

    mode: str = "ro"
    owner: str = ""
    epoch: int = 0
    name: str = ""
    rows: int = 0
    cols: int = 0
    replay: int | None = None

    def packet(self) -> bytes:
        body: dict[str, Any] = {
            "v": W.PROTOCOL,
            "mode": self.mode,
            "owner": self.owner,
            "epoch": self.epoch,
            "client": self.name or f"pid-{P.current_pid()}",
        }
        if self.rows and self.cols:
            body.update(rows=self.rows, cols=self.cols)
        if self.replay is not None:
            body["replay"] = self.replay
        return W.pack_json(W.HELLO, body)


@dataclass
class Reply:
    """The answer of one call: ``ok``; ``reason`` when refused or unreachable; the supervisor's
    ``status``; ``output`` the replayed tail (bytes) an attach received before it returned."""

    ok: bool
    reason: str = ""
    status: dict[str, Any] = field(default_factory=dict)
    output: bytes = b""
    unreachable: bool = False


class Link:
    """One connected socket with a packet reader."""

    def __init__(self, sock: PT.Socket) -> None:
        self.sock = sock
        self.dec = W.Decoder(_MAX_PACKET)
        self.queue: list[tuple[bytes, bytes]] = []

    def send(self, packet: bytes) -> None:
        self.sock.sendall(packet)

    def packet(self, timeout: float) -> tuple[bytes, bytes] | None:
        """The next packet, None at timeout or when the supervisor closed the connection."""
        end = CLOCK.monotonic() + timeout
        while not self.queue:
            left = end - CLOCK.monotonic()
            if left <= 0:
                return None
            self.sock.settimeout(left)
            try:
                data = self.sock.recv(_CHUNK)
            except (TimeoutError, OSError):
                return None
            if not data:
                return None
            self.queue.extend(self.dec.feed(data))
        return self.queue.pop(0)

    def close(self) -> None:
        self.sock.close()


def connect(path: Path, timeout: float) -> Link | str:
    """A link to the supervisor at ``path``, or why none (it is not running, or not ours)."""
    try:
        return Link(PT.connect_unix(path, timeout))
    except OSError as exc:
        return f"no supervisor answers at {path}: {exc.strerror or exc}"


def _hello(link: Link, hello: Hello, timeout: float) -> Reply:
    """Say hello; the accepted status plus any replay that came with it, or the refusal."""
    link.send(hello.packet())
    out = bytearray()
    status: dict[str, Any] = {}
    while True:
        got = link.packet(timeout)
        if got is None:
            return Reply(
                False,
                "the supervisor closed the connection or did not answer",
                unreachable=not status,
            )
        kind, payload = got
        if kind == W.REFUSE:
            return Reply(False, str(W.unjson(payload).get("reason") or "refused"))
        if kind == W.ACCEPT:
            status = W.unjson(payload)
            break
    want = int(status.get("replay") or 0)
    while (
        want and len(out) < want
    ):  # the replay follows the accept as one packet of exactly that size
        got = link.packet(timeout)
        if got is None:
            break
        if got[0] == W.OUTPUT:
            out += got[1]
    return Reply(True, status=status, output=bytes(out))


def status(path: Path, timeout: float) -> Reply:
    """The supervisor's state without attaching (no hello, no fence: it only reads)."""
    link = connect(path, timeout)
    if isinstance(link, str):
        return Reply(False, link, unreachable=True)
    try:
        link.send(W.pack(W.STATUS))
        while (got := link.packet(timeout)) is not None:
            if got[0] == W.REPLY:
                return Reply(True, status=W.unjson(got[1]))
        return Reply(False, "no status answer", unreachable=True)
    except OSError as exc:
        return Reply(False, f"{exc.strerror or exc}", unreachable=True)
    finally:
        link.close()


def _session(path: Path, hello: Hello, timeout: float, *packets: bytes) -> Reply:
    """Hello, then ``packets``, then detach; the reply carries what the supervisor refused, if anything."""
    link = connect(path, timeout)
    if isinstance(link, str):
        return Reply(False, link, unreachable=True)
    try:
        got = _hello(link, hello, timeout)
        if not got.ok:
            return got
        for p in packets:
            link.send(p)
        link.send(W.pack(W.DETACH))
        while (
            pk := link.packet(timeout)
        ) is not None:  # until BYE: a refusal of a packet comes before it
            if pk[0] == W.REFUSE:
                return Reply(
                    False, str(W.unjson(pk[1]).get("reason") or "refused"), status=got.status
                )
            if pk[0] == W.BYE:
                break
        return got
    except OSError as exc:
        return Reply(False, f"{exc.strerror or exc}", unreachable=True)
    finally:
        link.close()


def send(path: Path, hello: Hello, data: bytes, timeout: float) -> Reply:
    """Write ``data`` to the lane (takes the writer lease for the moment; refused while another holds it)."""
    return _session(
        path,
        replace(hello, mode="rw"),
        timeout,
        *(W.pack(W.INPUT, data[i : i + 65_536]) for i in range(0, len(data), 65_536)),
    )


def signal_lane(path: Path, hello: Hello, sig: str, timeout: float) -> Reply:
    """Signal the lane's process group (``STOP`` = TERM, then KILL after the grace), without a writer lease."""
    return _session(path, replace(hello, mode="ctl"), timeout, W.pack_json(W.SIGNAL, {"sig": sig}))


def redraw(path: Path, hello: Hello, timeout: float) -> Reply:
    return _session(path, replace(hello, mode="ctl"), timeout, W.pack(W.REDRAW))


def tail(path: Path, hello: Hello, replay: int, timeout: float) -> Reply:
    """Attach read-only just long enough to read the replayed tail (``replay`` bytes at most)."""
    hello = replace(hello, mode="ro", replay=replay)
    link = connect(path, timeout)
    if isinstance(link, str):
        return Reply(False, link, unreachable=True)
    try:
        got = _hello(link, hello, timeout)
        if got.ok:
            link.send(W.pack(W.DETACH))
        return got
    except OSError as exc:
        return Reply(False, f"{exc.strerror or exc}", unreachable=True)
    finally:
        link.close()


def attach(
    path: Path, hello: Hello, *, stdin: int, stdout: int, detach_key: str, timeout: float
) -> Reply:
    """Interactive attach: terminal in raw mode, output to ``stdout``, input from ``stdin`` until
    ``detach_key`` (never sent), the lane's exit or the supervisor closing. Resizes follow SIGWINCH."""
    link = connect(path, timeout)
    if isinstance(link, str):
        return Reply(False, link, unreachable=True)
    try:
        size = PT.terminal_size(stdout)
        if size:
            hello = replace(hello, rows=size[0], cols=size[1])
        got = _hello(link, hello, timeout)
        if not got.ok:
            return got
        P.write_fd(stdout, got.output)
        why = _pump(link, hello, stdin, stdout, detach_key)
        return Reply(True, reason=why, status=got.status)
    except OSError as exc:
        return Reply(False, f"{exc.strerror or exc}", unreachable=True)
    finally:
        link.close()


def _pump(link: Link, hello: Hello, stdin: int, stdout: int, detach_key: str) -> str:
    """Move bytes between the terminal and the socket until something ends the session; why it ended."""
    sel = selectors.DefaultSelector()
    sel.register(link.sock, selectors.EVENT_READ, "sock")
    sel.register(stdin, selectors.EVENT_READ, "tty")
    resized: list[int] = []
    old = signal.signal(signal.SIGWINCH, lambda *_: resized.append(1))
    link.sock.setblocking(True)
    try:
        with PT.raw_mode(stdin):
            while True:
                for k, _ in sel.select(timeout=_TICK_S):
                    why = (
                        _from_tty(link, hello, stdin, detach_key)
                        if k.data == "tty"
                        else _from_socket(link, stdout)
                    )
                    if why:
                        return why
                if resized and hello.mode == "rw":
                    resized.clear()
                    if size := PT.terminal_size(stdout):
                        link.send(W.pack_json(W.RESIZE, {"rows": size[0], "cols": size[1]}))
    finally:
        signal.signal(signal.SIGWINCH, old)
        sel.close()


def _from_tty(link: Link, hello: Hello, stdin: int, detach_key: str) -> str:
    """Input from the terminal to the lane (a reader sends none); the detach key ends the session."""
    data = PT.read_fd(stdin, _CHUNK)
    if not data:
        return "input closed"
    key = detach_key.encode()
    detach = bool(key) and key in data
    if detach:
        data = data.split(key, 1)[0]
    if data and hello.mode == "rw":
        link.send(W.pack(W.INPUT, data))
    if detach:
        link.send(W.pack(W.DETACH))
        return "detached"
    return ""


def _from_socket(link: Link, stdout: int) -> str:
    """Output from the lane to the terminal; why the session ended, '' to go on."""
    try:
        raw = link.sock.recv(_CHUNK)
    except OSError:
        return "connection lost"
    if not raw:
        return "the supervisor closed the connection"
    for kind, payload in link.dec.feed(raw):
        if kind == W.OUTPUT:
            P.write_fd(stdout, payload)
        elif kind == W.EXIT:
            return f"the lane ended: {W.unjson(payload)}"
        elif kind == W.REFUSE:
            return str(W.unjson(payload).get("reason") or "refused")
        elif kind == W.BYE:
            return "detached"
    return ""
