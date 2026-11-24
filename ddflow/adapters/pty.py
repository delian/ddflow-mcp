"""The `Pty`, `Terminal` and `Detach` ports: a lane's pseudo-terminal, the user's terminal and the
daemon's own process hygiene (RS-pty-supervisor, RS-pty-ports).

The pty supervisor (`services/ptysup`) is plain logic over these ports and `adapters.duplex`'s
streams: it imports no `os`, `termios` or `socket`. Each port has one default adapter here and a
shipped fake in `ddflow/adapters/fakes/pty.py`, so the supervisor runs against a scripted child and
an in-memory terminal with no real pty. Linux and macOS (POSIX ptys); a platform without them gets a
refusal from `unsupported()`, never a half-working supervisor. A Windows pty (ConPTY) is a new
`Pty` adapter and no change to the supervisor.

* `Pty.spawn` starts a command (an argv LIST, never a shell line) on a pty it owns and returns a
  `PtySession`: read what the child printed, write what it should read, resize the terminal, signal
  its process group, and say whether it ended. A read or a write that would block answers None or 0
  rather than waiting; a closed pty reads b"" (how a pty says the child is gone).
* `Terminal` is the person's terminal: typed input and screen output, its size, whether it was
  resized, and a raw-mode `interactive()` scope for an attach.
* `Detach` is the daemon's fork, its standard streams and its stop handlers.

Homes: `ddflow.adapters.pty` (`OsPty`, `OsTerminal`, `OsDetach`); fakes `FakePty`, `FakeTerminal`,
`FakeDetach` in `ddflow/adapters/fakes/pty.py`.

Compatibility: `supported()`, `unsupported()`, `read_nb`, `set_nonblocking`, `listen_unix` and
`connect_unix` keep their old import path here (the module's first form was free functions); the
socket pair now lives in `ddflow.adapters.duplex`.
"""

from __future__ import annotations

import contextlib
import errno
import os
import signal
import termios
import tty
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager
from typing import Any, Protocol, runtime_checkable

from . import proc as P
from .duplex import UnixEndpoint, connect_unix, listen_unix
from .ports import port

__all__ = [
    "Detach",
    "OsDetach",
    "OsPty",
    "OsTerminal",
    "Pty",
    "PtySession",
    "Terminal",
    "connect_unix",
    "listen_unix",
    "read_nb",
    "set_nonblocking",
    "supported",
    "unsupported",
]


@runtime_checkable
class PtySession(Protocol):
    """One child on a pty and the master end of that pty. A handle type: `Pty.spawn` makes one."""

    def process_id(self) -> int:
        """The child's process id (it leads a session and a process group of its own)."""

    def poll(self) -> int | None:
        """None while the child runs; its exit code, or minus the signal number that killed it."""

    def read(self, size: int) -> bytes | None:
        """Up to ``size`` bytes the child printed: None when there are none yet, b"" when the pty is closed."""

    def write(self, data: bytes) -> int:
        """Give the child some input: the byte count taken now (0 when it would block). Never waits."""

    def resize(self, rows: int, cols: int) -> None:
        """Set the pty's window size (the child is not told: signal it with SIGWINCH)."""

    def signal_group(self, sig: int) -> bool:
        """Send ``sig`` to the child's whole process group; False when it is gone or not ours to signal."""

    def fileno(self) -> int:
        """The descriptor a `Poller` waits on."""

    def close(self) -> None:
        """Close the master end (a child still running is hung up by the kernel); harmless twice."""


@port
@runtime_checkable
class Pty(Protocol):
    """Start a command on a pty. Home: `ddflow.adapters.pty` (`OsPty`); fake `FakePty`."""

    def unsupported(self) -> str:
        """Why this platform cannot run a pty ("" when it can)."""

    def spawn(
        self, argv: Sequence[str], *, cwd: str | None, env: Mapping[str, str], rows: int, cols: int
    ) -> PtySession:
        """Run ``argv`` on a new pty of the given size with exactly ``env``; OSError or ValueError when it cannot start."""


@port
@runtime_checkable
class Terminal(Protocol):
    """The person's terminal, as an attach uses it. Home: `ddflow.adapters.pty` (`OsTerminal`); fake `FakeTerminal`."""

    def read(self, size: int) -> bytes:
        """What the person typed (blocks until there is some); b"" when the input is closed."""

    def write(self, data: bytes) -> None:
        """Show ``data`` on the screen."""

    def size(self) -> tuple[int, int] | None:
        """(rows, columns), or None when this is not a terminal."""

    def resized(self) -> bool:
        """Whether the window size changed since the last call (inside `interactive`)."""

    def interactive(self) -> AbstractContextManager[bool]:
        """A scope that puts a terminal in raw mode and watches for resizes, and restores it on exit;
        yields whether this is a terminal (a pipe is left alone)."""

    def fileno(self) -> int:
        """The descriptor of the typed input, for a `Poller`."""


@port
@runtime_checkable
class Detach(Protocol):
    """A daemon leaving its launcher and hearing a stop request. Home: `ddflow.adapters.pty` (`OsDetach`); fake `FakeDetach`."""

    def detach(self) -> bool:
        """Fork once and leave the launcher's session: False in the parent (return at once), True in the child."""

    def redirect(self, log_fd: int) -> None:
        """Standard input from /dev/null, standard output and error to ``log_fd``."""

    def handle_stop(self, callback: Callable[[str], None]) -> None:
        """Call ``callback(why)`` when the process is asked to stop (SIGTERM, SIGINT) and ignore a
        hangup. The callback runs between two bytecodes of the program: it must only record the request."""


# -- the OS adapters ----------------------------------------------------------------------------


def _read_nb(fd: int, size: int) -> bytes | None:
    try:
        return os.read(fd, size)
    except (BlockingIOError, InterruptedError):
        return None
    except OSError as exc:
        if exc.errno in (errno.EIO, errno.EBADF):
            return b""  # the slave side is closed: how a pty says the child is gone
        raise


def read_nb(fd: int, size: int) -> bytes | None:
    """Up to ``size`` bytes of a non-blocking descriptor: None when nothing is there yet, b"" at the end."""
    return _read_nb(fd, size)


def set_nonblocking(fd: int) -> None:
    os.set_blocking(fd, False)


def _write_nb(fd: int, data: bytes) -> int:
    try:
        return os.write(fd, data)
    except (BlockingIOError, InterruptedError):
        return 0


def _login_tty() -> None:
    """In the child: a session of its own whose controlling terminal is fd 0 (the pty slave), so Ctrl-C
    reaches the process group and a program that opens /dev/tty finds it (`os.login_tty`: setsid,
    TIOCSCTTY and the three standard descriptors)."""
    os.login_tty(0)


class OsPtySession:
    """A `PtySession` over a master descriptor and the `Popen` of the child."""

    def __init__(self, master: int, child: Any) -> None:
        self._master, self._child = master, child

    def process_id(self) -> int:
        return int(self._child.pid)

    def poll(self) -> int | None:
        return self._child.poll()

    def read(self, size: int) -> bytes | None:
        return _read_nb(self._master, size)

    def write(self, data: bytes) -> int:
        return _write_nb(self._master, data)

    def resize(self, rows: int, cols: int) -> None:
        termios.tcsetwinsize(self._master, (max(1, rows), max(1, cols)))

    def signal_group(self, sig: int) -> bool:
        return P.signal_pid(self._child.pid, sig, group=True)

    def fileno(self) -> int:
        return self._master

    def close(self) -> None:
        if self._master >= 0:
            with contextlib.suppress(OSError):
                os.close(self._master)
            self._master = -1


class OsPty:
    """The default `Pty`: `os.openpty`, the child on the slave with `os.login_tty`."""

    def unsupported(self) -> str:
        return "" if os.name == "posix" else "ptys need a POSIX platform"

    def spawn(
        self, argv: Sequence[str], *, cwd: str | None, env: Mapping[str, str], rows: int, cols: int
    ) -> PtySession:
        master, slave = os.openpty()
        try:
            termios.tcsetwinsize(slave, (max(1, rows), max(1, cols)))
            os.set_blocking(master, False)
            os.set_inheritable(master, False)
            child = P.popen(
                list(argv),
                stdin=slave,
                stdout=slave,
                stderr=slave,
                cwd=cwd,
                env=dict(env),
                close_fds=True,
                preexec_fn=_login_tty,
            )
        except (OSError, ValueError):
            os.close(master)
            raise
        finally:
            os.close(slave)
        return OsPtySession(master, child)


class OsTerminal:
    """The default `Terminal`: a pair of descriptors (standard input and output by default)."""

    def __init__(self, stdin: int = 0, stdout: int = 1) -> None:
        self._in, self._out = stdin, stdout
        self._resized = False

    def read(self, size: int) -> bytes:
        return os.read(self._in, size)

    def write(self, data: bytes) -> None:
        view = memoryview(data)
        while view:
            view = view[os.write(self._out, view) :]

    def size(self) -> tuple[int, int] | None:
        try:
            rows, cols = termios.tcgetwinsize(self._out)
        except (OSError, termios.error):
            return None
        return (rows, cols) if rows and cols else None

    def resized(self) -> bool:
        was, self._resized = self._resized, False
        return was

    @contextlib.contextmanager
    def interactive(self) -> Iterator[bool]:
        old = signal.signal(signal.SIGWINCH, lambda *_: setattr(self, "_resized", True))
        try:
            if not os.isatty(self._in):
                yield False
                return
            saved = termios.tcgetattr(self._in)
            try:
                tty.setraw(self._in)
                yield True
            finally:
                termios.tcsetattr(self._in, termios.TCSADRAIN, saved)
        finally:
            signal.signal(signal.SIGWINCH, old)

    def fileno(self) -> int:
        return self._in


def _stop_handler(sig: int, callback: Callable[[str], None]) -> Callable[..., None]:
    """The handler of one signal: it tells ``callback`` which one asked, and nothing else."""
    why = f"{signal.Signals(sig).name} to the supervisor"
    return lambda *_: callback(why)


class OsDetach:
    """The default `Detach`: one fork, `setsid`, and the three standard descriptors."""

    def detach(self) -> bool:
        if os.fork():
            return False
        os.setsid()
        return True

    def redirect(self, log_fd: int) -> None:
        devnull = os.open(os.devnull, os.O_RDWR)
        os.dup2(devnull, 0)
        os.dup2(log_fd, 1)
        os.dup2(log_fd, 2)
        os.close(devnull)

    def handle_stop(self, callback: Callable[[str], None]) -> None:
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, _stop_handler(sig, callback))
        signal.signal(signal.SIGHUP, signal.SIG_IGN)


# -- compatibility with the module's first form ------------------------------------------------


def unsupported() -> str:
    """Why this platform cannot run a pty supervisor (no ptys, or no Unix-domain sockets), or ""."""
    return OsPty().unsupported() or UnixEndpoint().unsupported()


def supported() -> bool:
    """Whether this platform can run a pty supervisor (`unsupported()` has nothing to say)."""
    return not unsupported()
