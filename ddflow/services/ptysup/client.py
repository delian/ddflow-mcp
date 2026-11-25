"""Talk to a pty supervisor: status, send, signal, and an interactive attach (RS-pty-supervisor).

Every call is bounded by a timeout and ends with the connection closed. A refusal (stale epoch,
writer lease held, lane ended) comes back as a reason, never as an exception; a supervisor that does
not answer is `unreachable`, which the caller reads against the state file (`spec.read_state`).
"""

from __future__ import annotations

import errno
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ...adapters import proc as P
from ...adapters.clock import DEFAULT as CLOCK
from ...adapters.duplex import Endpoint, Stream, StreamError
from ...adapters.poller import READ, Poller
from ...adapters.pty import Terminal
from . import wire as W
from . import wiring

_PEER_GONE = (
    errno.EPIPE,
    errno.ECONNRESET,
)  #: what a peer that exited leaves; a timeout is not one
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
    """One connected stream with a packet reader."""

    def __init__(self, sock: Stream, send_timeout: float = 5.0) -> None:
        self.sock = sock
        self.send_timeout = send_timeout  #: the longest a send waits for room: the call's timeout
        self.dec = W.Decoder(_MAX_PACKET)
        self.queue: list[tuple[bytes, bytes]] = []

    def send(self, packet: bytes) -> None:
        self.sock.send_all(packet, self.send_timeout)

    def packet(self, timeout: float) -> tuple[bytes, bytes] | None:
        """The next packet, None at timeout or when the supervisor closed the connection."""
        end = CLOCK.monotonic() + timeout
        while not self.queue:
            left = end - CLOCK.monotonic()
            if left <= 0:
                return None
            try:
                data = self.sock.recv(_CHUNK, left)
            except StreamError:
                return None
            if data is None:
                continue  # nothing yet: the loop's own deadline ends the wait
            if not data:
                return None
            self.queue.extend(self.dec.feed(data))
        return self.queue.pop(0)

    def close(self) -> None:
        self.sock.close()


def _ends(endpoint: Endpoint | None) -> Endpoint:
    """``endpoint``, or the default transport (`wiring.endpoint`)."""
    return endpoint if endpoint is not None else wiring.endpoint()


def connect(path: Path, timeout: float, *, endpoint: Endpoint | None = None) -> Link | str:
    """A link to the supervisor at ``path``, or why none (it is not running, or not ours)."""
    try:
        return Link(_ends(endpoint).connect(str(path), timeout), timeout)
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


def status(path: Path, timeout: float, *, endpoint: Endpoint | None = None) -> Reply:
    """The supervisor's state without attaching (no hello, no fence: it only reads)."""
    link = connect(path, timeout, endpoint=endpoint)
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


def _session(
    path: Path,
    hello: Hello,
    timeout: float,
    *packets: bytes,
    endpoint: Endpoint | None = None,
    gone_ok: bool = False,
) -> Reply:
    """Hello, then ``packets``, then detach; the reply carries what the supervisor refused, if anything.

    ``gone_ok``: a stop acts on the supervisor's own life, so a peer that went away after it accepted
    the hello (a broken pipe on the next write) did what the call asked; that is not a failure."""
    link = connect(path, timeout, endpoint=endpoint)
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
        if gone_ok and got.ok and exc.errno in _PEER_GONE:
            return got
        return Reply(False, f"{exc.strerror or exc}", unreachable=True)
    finally:
        link.close()


def send(
    path: Path, hello: Hello, data: bytes, timeout: float, *, endpoint: Endpoint | None = None
) -> Reply:
    """Write ``data`` to the lane (takes the writer lease for the moment; refused while another holds it)."""
    return _session(
        path,
        replace(hello, mode="rw"),
        timeout,
        *(W.pack(W.INPUT, data[i : i + 65_536]) for i in range(0, len(data), 65_536)),
        endpoint=endpoint,
    )


def signal_lane(
    path: Path, hello: Hello, sig: str, timeout: float, *, endpoint: Endpoint | None = None
) -> Reply:
    """Signal the lane's process group (``STOP`` = TERM, then KILL after the grace), without a writer lease."""
    return _session(
        path,
        replace(hello, mode="ctl"),
        timeout,
        W.pack_json(W.SIGNAL, {"sig": sig}),
        endpoint=endpoint,
        gone_ok=sig == "STOP",
    )


def redraw(path: Path, hello: Hello, timeout: float, *, endpoint: Endpoint | None = None) -> Reply:
    return _session(path, replace(hello, mode="ctl"), timeout, W.pack(W.REDRAW), endpoint=endpoint)


def tail(
    path: Path, hello: Hello, replay: int, timeout: float, *, endpoint: Endpoint | None = None
) -> Reply:
    """Attach read-only just long enough to read the replayed tail (``replay`` bytes at most)."""
    hello = replace(hello, mode="ro", replay=replay)
    link = connect(path, timeout, endpoint=endpoint)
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
    path: Path,
    hello: Hello,
    *,
    stdin: int = 0,
    stdout: int = 1,
    detach_key: str,
    timeout: float,
    endpoint: Endpoint | None = None,
    terminal: Terminal | None = None,
    poller: Poller | None = None,
) -> Reply:
    """Interactive attach: terminal in raw mode, output to the screen, input from the keyboard until
    ``detach_key`` (never sent), the lane's exit or the supervisor closing. Resizes follow the
    window. ``stdin`` and ``stdout`` name the terminal's descriptors unless a ``terminal`` is given."""
    link = connect(path, timeout, endpoint=endpoint)
    if isinstance(link, str):
        return Reply(False, link, unreachable=True)
    term = terminal if terminal is not None else wiring.terminal(stdin, stdout)
    try:
        size = term.size()
        if size:
            hello = replace(hello, rows=size[0], cols=size[1])
        got = _hello(link, hello, timeout)
        if not got.ok:
            return got
        term.write(got.output)
        why = _pump(
            link, hello, term, detach_key, poller if poller is not None else wiring.poller()
        )
        return Reply(True, reason=why, status=got.status)
    except OSError as exc:
        return Reply(False, f"{exc.strerror or exc}", unreachable=True)
    finally:
        link.close()


def _pump(link: Link, hello: Hello, term: Terminal, detach_key: str, poller: Poller) -> str:
    """Move bytes between the terminal and the stream until something ends the session; why it ended."""
    poller.register(link.sock, READ, "sock")
    poller.register(term, READ, "tty")
    try:
        with term.interactive():
            while True:
                for tag, _ in poller.wait(_TICK_S):
                    why = (
                        _from_tty(link, hello, term, detach_key)
                        if tag == "tty"
                        else _from_socket(link, term)
                    )
                    if why:
                        return why
                if hello.mode == "rw" and term.resized() and (size := term.size()):
                    link.send(W.pack_json(W.RESIZE, {"rows": size[0], "cols": size[1]}))
    finally:
        poller.close()


def _from_tty(link: Link, hello: Hello, term: Terminal, detach_key: str) -> str:
    """Input from the terminal to the lane (a reader sends none); the detach key ends the session."""
    data = term.read(_CHUNK)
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


def _from_socket(link: Link, term: Terminal) -> str:
    """Output from the lane to the terminal; why the session ended, '' to go on."""
    try:
        raw = link.sock.recv(_CHUNK, 0.0)
    except StreamError:
        return "connection lost"
    if raw is None:
        return ""
    if not raw:
        return "the supervisor closed the connection"
    for kind, payload in link.dec.feed(raw):
        if kind == W.OUTPUT:
            term.write(payload)
        elif kind == W.EXIT:
            return f"the lane ended: {W.unjson(payload)}"
        elif kind == W.REFUSE:
            return str(W.unjson(payload).get("reason") or "refused")
        elif kind == W.BYE:
            return "detached"
    return ""
