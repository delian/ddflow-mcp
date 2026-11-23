"""The pty and Unix-socket primitives of the lane pty supervisor (RS-pty-supervisor).

One place for the operating-system calls a terminal needs (`openpty`, window size, controlling
terminal, non-blocking reads and writes, raw mode) and for the private Unix socket a supervisor
serves, so `services/ptysup` is plain logic. Linux and macOS only (POSIX ptys); a platform without
them gets a refusal from `unsupported`, never a half-working supervisor.

The socket: made 0600 in a directory the caller keeps 0700, bound under a restrictive umask (never
world-reachable even for an instant), and every accepted peer is checked with SO_PEERCRED / its
uid. `sun_path` holds about 100 bytes and a repository path in a linked worktree is longer, so a long
path is reached through an open directory descriptor (`/proc/self/fd/<n>/<name>`) instead of being
shortened or moved to /tmp.
"""

from __future__ import annotations

import contextlib
import errno
import os
import socket
import struct
import termios
import tty
from collections.abc import Iterator, Mapping, Sequence
from pathlib import Path
from typing import Any

from . import proc as P

#: The type of a connected or listening Unix socket, for the modules that hold one (they import no `socket`).
Socket = socket.socket

#: What `sun_path` can hold on Linux is 108 bytes including the NUL; stay under this to bind directly.
_DIRECT = 100
#: The accept queue of a supervisor's socket: a handful of clients, never a stampede.
BACKLOG = 16


def unsupported() -> str:
    """Why this platform cannot run a pty supervisor, or "" when it has POSIX ptys and Unix sockets."""
    if os.name != "posix" or not hasattr(socket, "AF_UNIX"):
        return "ptys and Unix sockets need a POSIX platform"
    return ""


def supported() -> bool:
    """Whether this platform can run a pty supervisor (`unsupported()` has nothing to say)."""
    return not unsupported()


# -- the pty ----------------------------------------------------------------------------------


def set_winsize(fd: int, rows: int, cols: int) -> None:
    """Set the terminal size of the pty ``fd``; raises OSError."""
    termios.tcsetwinsize(fd, (max(1, rows), max(1, cols)))


def get_winsize(fd: int) -> tuple[int, int] | None:
    """(rows, cols) of the terminal ``fd``, or None when it is not one."""
    try:
        rows, cols = termios.tcgetwinsize(fd)
    except (OSError, termios.error):
        return None
    return (rows, cols) if rows and cols else None


def set_nonblocking(fd: int) -> None:
    os.set_blocking(fd, False)


def open_pty(rows: int, cols: int) -> tuple[int, int]:
    """(master, slave) of a new pty of the given size; the master is non-blocking and close-on-exec."""
    master, slave = os.openpty()
    try:
        set_winsize(slave, rows, cols)
        set_nonblocking(master)
        os.set_inheritable(master, False)
    except OSError:
        os.close(master)
        os.close(slave)
        raise
    return master, slave


def _login_tty() -> None:
    """In the child: a session of its own whose controlling terminal is fd 0 (the pty slave), so
    Ctrl-C reaches the process group and a program that opens /dev/tty finds it (`os.login_tty`:
    setsid, TIOCSCTTY and the three standard descriptors)."""
    os.login_tty(0)


def spawn(argv: Sequence[str], slave: int, *, cwd: str | None, env: Mapping[str, str]) -> Any:
    """Start ``argv`` (a list, never a shell line) with the pty slave as stdin, stdout and stderr, in
    a session of its own that has the slave as controlling terminal (`_login_tty`). Raises OSError / ValueError."""
    return P.popen(
        list(argv),
        stdin=slave,
        stdout=slave,
        stderr=slave,
        cwd=cwd,
        env=dict(env),
        close_fds=True,
        preexec_fn=_login_tty,
    )


def read_fd(fd: int, size: int) -> bytes:
    """Up to ``size`` bytes from the (blocking) descriptor ``fd``; b"" at the end. Raises OSError."""
    return os.read(fd, size)


def detach_process() -> bool:
    """Fork once and leave the launcher's session: False in the parent (which should return at once),
    True in the child, now a session leader of its own. Call before any thread exists."""
    if os.fork():
        return False
    os.setsid()
    return True


def redirect_stdio(log_fd: int) -> None:
    """Standard input from /dev/null, standard output and error to ``log_fd`` (a daemon's stdio)."""
    devnull = os.open(os.devnull, os.O_RDWR)
    os.dup2(devnull, 0)
    os.dup2(log_fd, 1)
    os.dup2(log_fd, 2)
    os.close(devnull)


def path_separator() -> str:
    """The separator of a PATH-like variable on this platform."""
    return os.pathsep


def read_nb(fd: int, size: int) -> bytes | None:
    """Up to ``size`` bytes of a non-blocking descriptor: None when nothing is there yet, b"" at the
    end (EOF, or EIO once the slave side is closed, which is how a pty says the child is gone)."""
    try:
        return os.read(fd, size)
    except BlockingIOError:
        return None
    except InterruptedError:
        return None
    except OSError as exc:
        if exc.errno in (errno.EIO, errno.EBADF):
            return b""
        raise


def write_nb(fd: int, data: bytes) -> int:
    """Write what a non-blocking descriptor takes now; the byte count (0 when it would block)."""
    try:
        return os.write(fd, data)
    except (BlockingIOError, InterruptedError):
        return 0


# -- the socket -------------------------------------------------------------------------------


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


def listen_unix(path: Path, backlog: int = BACKLOG) -> socket.socket:
    """A listening, non-blocking Unix socket at ``path`` (mode 0600 by the umask 0177 it is bound under). A stale
    socket file of a dead supervisor at the same path is replaced; a live one is not (OSError)."""
    if path.is_symlink():
        raise OSError(errno.ELOOP, f"{path} is a symlink")
    if path.exists():
        if _answers(path):
            raise OSError(errno.EADDRINUSE, f"{path} is served by a live supervisor")
        path.unlink()
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    old = os.umask(0o177)
    try:
        with _address(path) as addr:
            sock.bind(addr)
        sock.listen(backlog)
        sock.setblocking(False)
    except OSError:
        sock.close()
        raise
    finally:
        os.umask(old)
    return sock


def _answers(path: Path) -> bool:
    try:
        probe = connect_unix(path, 0.5)
    except OSError:
        return False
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
        sock.settimeout(None)  # the timeout was for the connect; the session itself blocks
    except OSError:
        sock.close()
        raise
    return sock


def peer_is_me(sock: socket.socket) -> bool:
    """Whether the process at the other end of ``sock`` runs as this user (SO_PEERCRED); False when
    the platform cannot say, so an unknown peer is refused."""
    opt = getattr(socket, "SO_PEERCRED", None)
    if opt is None:
        return False
    try:
        pid, uid, gid = struct.unpack(
            "3i", sock.getsockopt(socket.SOL_SOCKET, opt, struct.calcsize("3i"))
        )
    except OSError:
        return False
    del pid, gid
    return uid == os.getuid()


# -- the client's terminal --------------------------------------------------------------------


@contextlib.contextmanager
def raw_mode(fd: int) -> Iterator[bool]:
    """Put the terminal ``fd`` in raw mode for an interactive attach and restore it after; yields
    whether it is a terminal (a pipe is left alone)."""
    if not os.isatty(fd):
        yield False
        return
    saved = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        yield True
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, saved)


def terminal_size(fd: int) -> tuple[int, int] | None:
    return get_winsize(fd)
