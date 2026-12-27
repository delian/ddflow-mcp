"""The `Endpoint` port: a duplex byte stream between two processes (RS-pty-ports).

The pty supervisor and its clients talk over a private, local, ordered byte stream. That is a
transport, so it is a port: `listen` makes a `Listener` that `accept`s `Stream`s, `connect` makes
one, and a stream sends and receives bytes, says whether its peer is the same user, and has a
descriptor a `Poller` can wait on. What is on the wire (the length-prefixed packets of
`services/ptysup/wire.py`) is the services' business; an adapter only moves bytes.

Several adapters can serve the port, each registered by name in `ENDPOINTS`: ``unix`` (a Unix-domain
socket, the default and the only one today). A TCP or TLS or SSH-tunnel or WebSocket transport, or a
named pipe on Windows, is a new adapter and no edit to the supervisor.

Rules every adapter keeps: a call never blocks past its timeout (0 = poll and return); a stream that
breaks raises `StreamError` (an `OSError`), a stream the peer closed reads b"" (end), and a read or a
write that would block says so (None, 0) rather than waiting; a stream whose peer cannot be identified
as this user answers False from `peer_is_me` (it is refused, never trusted).

The ``unix`` adapter: the socket is made 0600 (bound under umask 0177) in a directory its caller keeps
0700, a symlink is never followed, a stale socket file of a dead server is replaced and a live one is
not, and a path longer than a socket address allows (about 100 bytes; a linked worktree's is) is
reached through an open directory descriptor instead of being shortened or moved to /tmp.

Home: `ddflow.adapters.duplex` (`UnixEndpoint`, registered as ``unix``); fake `FakeEndpoint` in
`ddflow/adapters/fakes/duplex.py`.
"""

from __future__ import annotations

import contextlib
import errno
import os
import secrets
import socket
import struct
from collections.abc import Iterator
from pathlib import Path
from typing import Protocol, runtime_checkable

from .fsio import file_lock
from .fsio_beneath import open_folder
from .ports import port
from .registry import Registry

#: What `sun_path` can hold on Linux is 108 bytes including the NUL; stay under this to bind directly.
_DIRECT = 100
#: The accept queue of a supervisor's socket: a handful of clients, never a stampede.
BACKLOG = 16
#: The type of a raw Unix socket, for the one module (`adapters.pty`'s compatibility names) that hands one out.
Socket = socket.socket


class StreamError(OSError):
    """A stream broke: reset by the peer, closed under a call, or a bind that could not be made."""


@runtime_checkable
class Stream(Protocol):
    """One connected duplex byte stream. A handle type, not a port: an `Endpoint` makes them."""

    def recv(self, size: int, timeout: float = 0.0) -> bytes | None:
        """Up to ``size`` bytes. None when nothing came within ``timeout`` seconds (0 = just look),
        b"" when the peer closed. Raises `StreamError` on a broken stream."""

    def send(self, data: bytes) -> int:
        """Send what the stream takes NOW; the byte count (0 when it would block). Never waits."""

    def send_all(self, data: bytes, timeout: float = 5.0) -> None:
        """Send all of ``data``, waiting at most ``timeout`` seconds for room; `StreamError` when it
        could not (the peer is gone, or the wait ran out)."""

    def peer_is_me(self) -> bool:
        """Whether the process at the other end runs as this user (False when it cannot be told)."""

    def fileno(self) -> int:
        """The descriptor a `Poller` waits on."""

    def close(self) -> None:
        """Close the stream; closing twice is harmless."""


@runtime_checkable
class Listener(Protocol):
    """A server's listening side. A handle type: `Endpoint.listen` makes one."""

    def accept(self) -> Stream | None:
        """The next waiting client, or None when there is none. Never waits."""

    def fileno(self) -> int:
        """The descriptor a `Poller` waits on."""

    def reachable(self) -> bool | None:
        """Whether its address still leads here: False when the socket file is gone or is another
        listener's, None when that cannot be told."""

    def close(self) -> None:
        """Stop listening and remove what was made to listen (a socket file, when it is still this
        listener's); harmless twice."""


@port
class Endpoint(Protocol):
    """Make a `Listener` or connect a `Stream` at an address. A multi-adapter family: ``name`` is the
    registry key in `ENDPOINTS`. Home: `ddflow.adapters.duplex` (`UnixEndpoint`)."""

    name: str

    def unsupported(self) -> str:
        """Why this adapter cannot run on this platform, or "" when it can."""

    def listen(self, address: str, backlog: int = 16) -> Listener:
        """Listen at ``address`` (private to this user). `StreamError` when it is served by a live
        listener already, is a symlink, or cannot be bound."""

    def connect(self, address: str, timeout: float) -> Stream:
        """Connect to a listener at ``address`` within ``timeout`` seconds; `StreamError` if none answers."""


# -- the Unix-domain adapter ------------------------------------------------------------------


@contextlib.contextmanager
def _address(path: Path) -> Iterator[str]:
    """The address to use for ``path``: itself when short, else through its parent directory's descriptor."""
    text = os.fspath(path)
    if len(os.fsencode(text)) < _DIRECT:
        yield text
        return
    dirfd = os.open(os.fspath(path.parent), os.O_RDONLY | os.O_DIRECTORY)
    try:
        yield f"/proc/self/fd/{dirfd}/{path.name}"
    finally:
        os.close(dirfd)


_ALONE_S = 5.0  #: how long a listener waits for another one to be made or closed
#: Which file one is. The inode of a bound socket is not used again while the socket is open.
FileId = tuple[int, int]


def _file_at(name: Path | str, folder: int | None = None) -> FileId | None:
    """The file ``name`` (in the open ``folder``), None for none. `OSError` when it cannot be looked at."""
    try:
        st = os.stat(name, dir_fd=folder, follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return st.st_dev, st.st_ino


def listen_unix(path: Path, backlog: int = BACKLOG) -> socket.socket:
    """The socket of `_listen` alone."""
    sock, _made, folder = _listen(path, backlog)
    os.close(folder)
    return sock


def _listen(path: Path, backlog: int) -> tuple[socket.socket, FileId, int]:
    """A listening, non-blocking Unix socket at ``path`` (mode 0600 by the umask 0177 it is bound under), its
    file, and the open folder it is in. A stale socket file of a dead server at the same path is replaced; a
    live one, or one that comes meanwhile, is not (OSError). It is bound under a name of its own and linked to
    its place, which replaces nothing; all of it in ONE folder, whatever is at that path by then, and one
    listener at a time (`_alone`)."""
    if not path.name:
        raise OSError(errno.EINVAL, f"{str(path)!r} names no socket file")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        folder = open_folder(path.parent)
    except OSError:
        sock.close()
        raise
    own, bound, done = path.with_name(f".{secrets.token_hex(4)}"), False, False
    try:
        with _alone(path.parent):
            _make_room(path, folder)
            old = os.umask(0o177)
            try:
                with _address(own) as addr:
                    sock.bind(addr)
                bound = True
            finally:
                os.umask(old)
            sock.listen(backlog)
            sock.setblocking(False)
            made = _file_at(own.name, folder)
            if made is None:  # it was bound in the folder that is there now
                own.unlink(missing_ok=True)
                raise OSError(errno.ENOENT, f"the folder of {path} was replaced")
            try:
                os.link(
                    own.name, path.name, src_dir_fd=folder, dst_dir_fd=folder, follow_symlinks=False
                )
            except FileExistsError as exc:
                raise OSError(errno.EADDRINUSE, f"{path} was taken meanwhile") from exc
            done = True
    finally:
        if bound:  # else a file of that name is not this one's
            with contextlib.suppress(OSError):
                os.unlink(own.name, dir_fd=folder)
        if not done:
            sock.close()
            os.close(folder)
    return sock, made, folder


def _alone(folder: Path) -> contextlib.AbstractContextManager[None]:
    """No other listener is made or closed in ``folder`` meanwhile: each looks at a name and then
    removes it. The lock is on the folder itself, so there is no lock file."""
    return file_lock(folder, _ALONE_S, create=False, read_only=True)


def _make_room(path: Path, folder: int) -> None:
    """Remove a dead server's socket file from the open ``folder``; a live one's is refused."""
    if path.is_symlink():
        raise OSError(errno.ELOOP, f"{path} is a symlink")
    there = _file_at(path.name, folder)
    if there is None:
        return
    if _answers(path):
        raise OSError(errno.EADDRINUSE, f"{path} is served by a live supervisor")
    if _file_at(path) != there:  # so another folder's was asked, and nothing is known of this one
        raise OSError(errno.ENOENT, f"the folder of {path} was replaced")
    os.unlink(path.name, dir_fd=folder)


#: What a connection to a place nobody listens at ends with. Any other error is not known to be that: a
#: live listener whose queue is full answers EAGAIN.
_NOBODY = (errno.ECONNREFUSED, errno.ENOENT, errno.ENOTDIR)


def _answers(path: Path) -> bool:
    """Whether a listener may be there: False only when it is known that there is none."""
    try:
        probe = connect_unix(path, 0.5)
    except OSError as exc:
        return exc.errno not in _NOBODY
    probe.close()
    return True


def connect_unix(path: Path, timeout: float) -> socket.socket:
    """A connected Unix socket to ``path`` (blocking, with ``timeout`` for the connect); OSError when
    nothing listens."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        with _address(path) as addr:
            sock.connect(addr)
        sock.settimeout(None)  # the timeout was for connecting; the session itself blocks
    except OSError:
        sock.close()
        raise
    return sock


def _peer_is_me(sock: socket.socket) -> bool:
    opt = getattr(socket, "SO_PEERCRED", None)
    if opt is None:
        return False
    try:
        _pid, uid, _gid = struct.unpack(
            "3i", sock.getsockopt(socket.SOL_SOCKET, opt, struct.calcsize("3i"))
        )
    except OSError:
        return False
    return uid == os.getuid()


class UnixStream:
    """A `Stream` over a connected Unix-domain socket. Each call sets the timeout it needs."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock

    def recv(self, size: int, timeout: float = 0.0) -> bytes | None:
        self._sock.settimeout(max(0.0, timeout))
        try:
            return self._sock.recv(size)
        except (BlockingIOError, TimeoutError, InterruptedError):
            return None
        except OSError as exc:
            raise StreamError(exc.errno, exc.strerror or str(exc)) from exc

    def send(self, data: bytes) -> int:
        self._sock.settimeout(0.0)
        try:
            return self._sock.send(data)
        except (BlockingIOError, InterruptedError):
            return 0
        except OSError as exc:
            raise StreamError(exc.errno, exc.strerror or str(exc)) from exc

    def send_all(self, data: bytes, timeout: float = 5.0) -> None:
        self._sock.settimeout(max(0.0, timeout))
        try:
            self._sock.sendall(data)
        except (
            OSError
        ) as exc:  # includes a timeout: the data may be partly sent, the stream is not usable
            raise StreamError(exc.errno, exc.strerror or str(exc)) from exc

    def peer_is_me(self) -> bool:
        return _peer_is_me(self._sock)

    def fileno(self) -> int:
        return self._sock.fileno()

    def close(self) -> None:
        self._sock.close()


class UnixListener:
    """A `Listener` on a Unix-domain socket; closing it removes the socket file."""

    def __init__(self, sock: socket.socket, path: Path, made: FileId, folder: int) -> None:
        self._sock, self._path, self._made, self._folder = sock, path, made, folder

    def reachable(self) -> bool | None:
        try:
            return _file_at(self._path) == self._made
        except OSError:
            return None

    def accept(self) -> Stream | None:
        try:
            conn, _ = self._sock.accept()
        except (BlockingIOError, InterruptedError):
            return None
        except OSError as exc:
            raise StreamError(exc.errno, exc.strerror or str(exc)) from exc
        return UnixStream(conn)

    def fileno(self) -> int:
        return self._sock.fileno()

    def close(self) -> None:
        if self._folder < 0:
            return
        # In its own folder, and before the socket: nobody takes the place of one that answers.
        with contextlib.suppress(OSError), _alone(self._path.parent):
            if _file_at(self._path.name, self._folder) == self._made:
                os.unlink(self._path.name, dir_fd=self._folder)
        os.close(self._folder)
        self._folder = -1
        self._sock.close()


class UnixEndpoint:
    """The default `Endpoint`: a private Unix-domain socket at a path (``address``)."""

    name = "unix"

    def unsupported(self) -> str:
        if os.name != "posix" or not hasattr(socket, "AF_UNIX"):
            return "Unix-domain sockets need a POSIX platform"
        return ""

    def listen(self, address: str, backlog: int = BACKLOG) -> Listener:
        path = Path(address)
        try:
            sock, made, folder = _listen(path, backlog)
            return UnixListener(sock, path, made, folder)
        except OSError as exc:
            raise StreamError(exc.errno, exc.strerror or str(exc)) from exc

    def connect(self, address: str, timeout: float) -> Stream:
        try:
            return UnixStream(connect_unix(Path(address), timeout))
        except OSError as exc:
            raise StreamError(exc.errno, exc.strerror or str(exc)) from exc


#: The endpoint adapters, keyed by `name`. A new transport registers here from its own module.
ENDPOINTS: Registry[type[Endpoint]] = Registry("duplex endpoint", same_ok=True)
ENDPOINTS.register(UnixEndpoint, "unix")  # type: ignore[arg-type]
