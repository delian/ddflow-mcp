"""The shipped fakes of the `Pty`, `Terminal` and `Detach` ports: no real pty, no real terminal.

`FakePty.spawn` returns a `FakePtySession`, a scripted child. By default it behaves like the small
echo program the conformance cases also run for real: every line it is given is printed back, and
the line ``exit N`` ends it with exit code N. A test drives it by hand: `emit` makes it print,
`finish` / `die` end it, `stall_input` makes it stop reading (so `write` returns 0: a child that does
not read), and `ignores` names the signals it survives. It records what it was given (`written`,
`signals`, `sizes`) and the argv, cwd, env and size it was started with. `ready()` gives the READ and
WRITE bits a `FakePoller` asks for.

`FakeTerminal` is a terminal a test types into (`type`) and reads from (`screen`); `resize_to` is a
window resize. `FakeDetach` records the fork and the redirect and answers as the child.
"""

from __future__ import annotations

import signal
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager

from ..poller import READ, WRITE
from ..pty import Detach, Pty, PtySession, Terminal
from . import fake


class FakePtySession(PtySession):
    """A scripted child on a pty. Not a port: `FakePty.spawn` makes it."""

    #: The signals that end the child by default; SIGKILL always does.
    ENDING = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT)

    def __init__(
        self,
        argv: Sequence[str],
        *,
        cwd: str | None,
        env: Mapping[str, str],
        rows: int,
        cols: int,
        pid: int,
        echo: bool,
    ) -> None:
        self.argv, self.cwd, self.env = list(argv), cwd, dict(env)
        self.rows, self.cols = rows, cols
        self.pid = pid
        self.echo = echo
        self.out = bytearray()  #: what the child printed and nobody read yet
        self.written = bytearray()  #: everything the supervisor wrote to it
        self.signals: list[int] = []
        self.sizes: list[tuple[int, int]] = [(rows, cols)]
        self.exit_code: int | None = None  #: None while running; negative = killed by that signal
        self.closed = False
        self.input_capacity = 0  #: bytes `write` accepts at a time; 0 = unlimited
        self.stalled = False  #: the child reads no input: `write` returns 0
        self.ignores: set[int] = set()  #: signals the child survives (not SIGKILL)
        self._line = bytearray()

    # -- the PtySession port ----------------------------------------------------------------

    def process_id(self) -> int:
        return self.pid

    def poll(self) -> int | None:
        return self.exit_code

    def read(self, size: int) -> bytes | None:
        if self.out:
            data = bytes(self.out[:size])
            del self.out[:size]
            return data
        return b"" if self.exit_code is not None else None

    def write(self, data: bytes) -> int:
        if self.exit_code is not None or self.stalled or self.closed:
            return 0
        take = len(data) if not self.input_capacity else min(len(data), self.input_capacity)
        chunk = data[:take]
        self.written += chunk
        if self.echo:
            self._echo(chunk)
        return take

    def resize(self, rows: int, cols: int) -> None:
        self.rows, self.cols = max(1, rows), max(1, cols)
        self.sizes.append((self.rows, self.cols))

    def signal_group(self, sig: int) -> bool:
        if self.exit_code is not None:
            return False
        self.signals.append(sig)
        if sig == signal.SIGKILL or (sig in self.ENDING and sig not in self.ignores):
            self.die(sig)
        return True

    def fileno(self) -> int:
        return id(self) & 0x7FFFFFFF

    def close(self) -> None:
        self.closed = True

    # -- driving the script -----------------------------------------------------------------

    def emit(self, data: bytes | str) -> None:
        """The child prints ``data`` (what a client sees as output)."""
        self.out += data.encode() if isinstance(data, str) else data

    def finish(self, code: int = 0) -> None:
        """The child exits with ``code``."""
        if self.exit_code is None:
            self.exit_code = code

    def die(self, sig: int) -> None:
        """The child is killed by signal ``sig`` (it exits as minus that number)."""
        self.finish(-int(sig))

    def stall_input(self, on: bool = True) -> None:
        self.stalled = on

    def _echo(self, chunk: bytes) -> None:
        self._line += chunk
        while b"\n" in self._line:
            raw, _, rest = bytes(self._line).partition(b"\n")
            self._line = bytearray(rest)
            line = raw.rstrip(b"\r").decode("utf-8", "replace")
            self.emit(line.encode() + b"\r\n")
            if line.startswith("exit "):
                self.finish(int(line.split()[1]))
                return

    def ready(self) -> int:
        if self.closed:
            return 0
        return (READ if self.out or self.exit_code is not None else 0) | (
            WRITE if not self.stalled and self.exit_code is None else 0
        )


@fake
class FakePty(Pty):
    """Spawns scripted children. ``script(session)`` runs once per spawn (a banner, an exit)."""

    def __init__(
        self,
        script: Callable[[FakePtySession], None] | None = None,
        *,
        echo: bool = True,
        reason: str = "",
    ) -> None:
        self.script, self.echo, self.reason = script, echo, reason
        self.sessions: list[FakePtySession] = []
        self._next_pid = 1000

    def unsupported(self) -> str:
        return self.reason

    def spawn(
        self, argv: Sequence[str], *, cwd: str | None, env: Mapping[str, str], rows: int, cols: int
    ) -> PtySession:
        if not argv:
            raise ValueError("an empty argv")
        if self.reason:
            raise OSError(self.reason)
        self._next_pid += 1
        session = FakePtySession(
            argv, cwd=cwd, env=env, rows=rows, cols=cols, pid=self._next_pid, echo=self.echo
        )
        self.sessions.append(session)
        if self.script is not None:
            self.script(session)
        return session


@fake
class FakeTerminal(Terminal):
    """A terminal a test types into and reads the screen of."""

    def __init__(self, rows: int = 24, cols: int = 80, *, tty: bool = True) -> None:
        self.rows, self.cols, self.tty = rows, cols, tty
        self.typed = bytearray()
        self.screen = bytearray()
        self.input_closed = False
        self.raw_entered = 0
        self._resized = False

    def type(self, data: bytes | str) -> None:
        self.typed += data.encode() if isinstance(data, str) else data

    def close_input(self) -> None:
        self.input_closed = True

    def resize_to(self, rows: int, cols: int) -> None:
        self.rows, self.cols, self._resized = rows, cols, True

    def read(self, size: int) -> bytes:
        if not self.typed:
            if self.input_closed:
                return b""
            raise BlockingIOError("a fake terminal read with nothing typed would hang: poll first")
        out = bytes(self.typed[:size])
        del self.typed[:size]
        return out

    def write(self, data: bytes) -> None:
        self.screen += data

    def size(self) -> tuple[int, int] | None:
        return (self.rows, self.cols) if self.tty else None

    def resized(self) -> bool:
        was, self._resized = self._resized, False
        return was

    def interactive(self) -> AbstractContextManager[bool]:
        @contextmanager
        def scope() -> Iterator[bool]:
            self.raw_entered += 1
            yield self.tty

        return scope()

    def fileno(self) -> int:
        return id(self) & 0x7FFFFFFF

    def ready(self) -> int:
        return READ if self.typed or self.input_closed else 0


@fake
class FakeDetach(Detach):
    """Records `detach` and `redirect`; answers as the surviving child (True) unless told it is the parent."""

    def __init__(self, *, parent: bool = False) -> None:
        self.parent = parent
        self.calls: list[tuple] = []
        self.stop: Callable[[str], None] = lambda why: None

    def detach(self) -> bool:
        self.calls.append(("detach",))
        return not self.parent

    def redirect(self, log_fd: int) -> None:
        self.calls.append(("redirect", log_fd))

    def handle_stop(self, callback: Callable[[str], None]) -> None:
        self.calls.append(("handle_stop",))
        self.stop = callback

    def deliver_stop(self, why: str = "SIGTERM to the supervisor") -> None:
        """A stop request arrives (what a signal would do): the installed callback runs."""
        self.stop(why)
