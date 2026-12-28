"""The shipped fake of the `Endpoint` port: duplex streams in memory, scripted to misbehave.

`FakeEndpoint` keeps its listeners by address; `connect` makes a pair of `FakeStream`s, queues the
server end on the listener and returns the client end, so a server and its clients run in one
process with no socket and no wait. A stream's behaviour is data a test sets:

* ``capacity`` -- the most bytes that may wait unread at the PEER (a full peer makes `send` return
  0: a client that does not read, a backlog) and ``chunk`` -- the most bytes one `send` takes (a
  partial send); both default to no limit;
* ``trusted`` -- the answer of `peer_is_me`;
* ``closed_by_peer`` / `break_with` -- the peer closed (reads b"" once drained) or the stream broke
  (every call raises `StreamError`).

`ready()` gives the READ and WRITE bits a `FakePoller` asks for. Nothing here touches the operating
system: a recv with a timeout does not wait (it answers what is there), so a test steps a loop by
hand and asserts what each side saw.
"""

from __future__ import annotations

import errno
from collections import deque

from ..duplex import Endpoint, Listener, Stream, StreamError
from ..poller import READ, WRITE
from . import fake


class FakeStream(Stream):
    """One end of an in-memory stream. Build a connected pair with `FakeStream.pair()`."""

    def __init__(self, capacity: int = 0, chunk: int = 0, trusted: bool = True) -> None:
        self.inbox = bytearray()
        self.peer: FakeStream | None = None
        self.capacity = capacity  #: how many bytes may wait unread at the peer; 0 = no limit
        self.chunk = chunk  #: the most one `send` takes; 0 = no limit
        self.trusted = trusted
        self.closed = False
        self.eof = False  #: the peer closed: a drained inbox reads b""
        self.error: str = ""  #: set to break the stream: every call then raises
        self.sent: list[bytes] = []  #: what each `send` accepted, in order

    @classmethod
    def pair(cls, **kw: int | bool) -> tuple[FakeStream, FakeStream]:
        a, b = cls(**kw), cls(**kw)  # type: ignore[arg-type]
        a.peer, b.peer = b, a
        return a, b

    def _check(self) -> None:
        if self.error:
            raise StreamError(errno.ECONNRESET, self.error)
        if self.closed:
            raise StreamError(errno.EBADF, "the stream is closed")

    def recv(self, size: int, timeout: float = 0.0) -> bytes | None:
        self._check()
        if self.inbox:
            out = bytes(self.inbox[:size])
            del self.inbox[:size]
            return out
        return b"" if self.eof else None

    def space(self) -> int:
        """How many bytes the peer's inbox has room for."""
        peer = self.peer
        if peer is None or peer.closed:
            return 0
        return 1 << 30 if not self.capacity else max(0, self.capacity - len(peer.inbox))

    def send(self, data: bytes) -> int:
        self._check()
        take = min(len(data), self.space(), self.chunk or len(data))
        if take and self.peer is not None:
            self.peer.inbox += data[:take]
            self.sent.append(bytes(data[:take]))
        return take

    def send_all(self, data: bytes, timeout: float = 5.0) -> None:
        self._check()
        if self.space() < len(data):
            raise StreamError(errno.EAGAIN, f"no room for {len(data)} bytes within {timeout:g}s")
        view = memoryview(data)
        while view:  # a partial `send` is finished: send_all sends everything or fails
            view = view[self.send(bytes(view)) :]

    def peer_is_me(self) -> bool:
        return self.trusted

    def fileno(self) -> int:
        return id(self) & 0x7FFFFFFF

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        if self.peer is not None:
            self.peer.eof = True

    def ready(self) -> int:
        """READ when a read would not block (data or end), WRITE when a send would take something."""
        if self.closed:
            return 0
        return (READ if self.inbox or self.eof or self.error else 0) | (
            WRITE if self.space() else 0
        )


class FakeListener(Listener):
    def __init__(self, address: str) -> None:
        self.address = address
        self.pending: deque[FakeStream] = deque()
        self.closed = False
        #: What `reachable` says; a test sets it.
        self.leads_here: bool | None = True

    def reachable(self) -> bool | None:
        return self.leads_here

    def accept(self) -> Stream | None:
        return self.pending.popleft() if self.pending else None

    def fileno(self) -> int:
        return id(self) & 0x7FFFFFFF

    def close(self) -> None:
        self.closed = True

    def ready(self) -> int:
        return READ if self.pending else 0


@fake
class FakeEndpoint(Endpoint):
    """An in-memory transport. ``stream_kw`` is passed to every pair it makes (capacity, chunk ...)."""

    def __init__(self, **stream_kw: int | bool) -> None:
        self.name = "fake"
        self.stream_kw = stream_kw
        self.listeners: dict[str, FakeListener] = {}
        self.clients: list[FakeStream] = []  #: every client end `connect` returned, in order

    def unsupported(self) -> str:
        return ""

    def listen(self, address: str, backlog: int = 16) -> Listener:
        live = self.listeners.get(address)
        if live is not None and not live.closed:
            raise StreamError(errno.EADDRINUSE, f"{address} is served already")
        self.listeners[address] = FakeListener(address)
        return self.listeners[address]

    def connect(self, address: str, timeout: float) -> Stream:
        listener = self.listeners.get(address)
        if listener is None or listener.closed:
            raise StreamError(errno.ECONNREFUSED, f"nothing listens at {address}")
        client, server = FakeStream.pair(**self.stream_kw)
        listener.pending.append(server)
        self.clients.append(client)
        return client
