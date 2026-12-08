"""A first-in, first-out line in front of the append lock (CM-append-lock-fairness).

The events flock alone is a race: every waiter polls it and whoever polls right after a
release wins, so under load one writer can starve while later arrivals pass it, until its
bounded wait ends in `AppendLockTimeout`. This module orders the waiters and says who holds
the lock; it never replaces the lock and changes nothing in the log.

* A waiter that finds the flock busy (or a line already formed) takes a TICKET: a file
  ``<lock dir>/local/events.lock.q/<arrival ns>-<pid>.ticket`` that it holds an flock on.
  Only the oldest live ticket may try the events flock, so writers are served in arrival
  order. A ticket is created under a hidden name, locked, then renamed into place, so it is
  never visible unlocked while its owner lives.
* A DEAD waiter's ticket frees itself: its flock goes with the process, and the next scan
  finds the file unlocked and unlinks it. That is the liveness test (stronger than a pid
  check, which a recycled pid fools); the pid and start time written into a holder note are
  for NAMING the holder and for telling a stale note from a live one.
* The holder writes ``events.lock.holder`` (pid, start time, command, agent, when) while it
  holds the lock and removes it before releasing, so a timeout names the holder even where
  /proc/locks cannot. A note whose pid is dead, or was reused (start time differs), is
  ignored.
* With no line and a free lock the fast path takes the flock directly, with no file made.

The files live under ``.ddflow/local`` (git-ignored, machine-local), never in the lock file
(which stays empty so an un-adopted project that commits it cannot get merge conflicts).
Everything here is best effort: when the queue directory cannot be used (read-only, a
filesystem without flock on it) the wait degrades to the bare polled flock, never fails.

Ports and adapters (r-hexagonal-clean-architecture): layer `infra.log`. Time comes from the
`Clock` port (`adapters.clock`, a fake in tests), locks from `fsio.file_lock`, the pid from
`adapters.proc` and `DDFLOW_AGENT` from the `Env` port. The one non-port coupling is Linux
`/proc/<pid>/stat` and `cmdline`, read only to name a holder and to tell a reused pid; with no
/proc the note falls back to a pid-only liveness test. The queue layout is
`<lock dir>/local/<lock name>.q` and `<lock name>.holder`. No dependency beyond these.
Tunables: the wait is `[log].lock_timeout_s` and the single notice `[log].lock_wait_notice_s`
(both passed in by the caller); the head poll divisor and the orphan age are internal
constants (registered in docs/ddflow/constants-exemptions.d), not operator knobs.
"""

from __future__ import annotations

import contextlib
import json
import secrets
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from ...adapters import env, proc
from ...adapters.clock import DEFAULT as CLOCK
from .. import fsio

#: A hidden `.new` file left by a creator killed before the rename is removed after this.
_ORPHAN_S = 60.0
#: How much of the holder's command line goes in its note.
_CMD_MAX = 200
#: A hidden ticket file this young counts as a waiter even before its creator has locked it.
_PENDING_S = 1.0
#: The waiter at the head of the line polls the lock this many times faster than the others.
_HEAD_DIVISOR = 4


def queue_dir(lock: Path) -> Path:
    """Where the waiters' tickets for `lock` live."""
    return lock.parent / "local" / f"{lock.name}.q"


def note_path(lock: Path) -> Path:
    """Where the current holder of `lock` writes who it is."""
    return lock.parent / "local" / f"{lock.name}.holder"


def proc_start(pid: int) -> str:
    """The start time (clock ticks since boot) of `pid` from /proc, '' when unknown.

    With the pid it identifies one process for good: a recycled pid has another start."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        return raw[raw.rindex(")") + 2 :].split()[19]
    except (OSError, ValueError, IndexError):
        return ""


def _alive(pid: int, start: str) -> bool:
    if pid <= 0:
        return False
    now = proc_start(pid)
    if now and start:
        return now == start  # /proc is there: the same process, or a reused pid
    # no /proc, or /proc/<pid> unreadable (hidepid): the weaker, pid-only test
    return proc.pid_exists(pid)  # no /proc (not Linux): the weaker, pid-only test


def _cmdline(pid: int) -> str:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return ""
    argv = [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]
    if argv:
        argv[0] = Path(argv[0]).name or argv[0]
    return " ".join(argv)[:_CMD_MAX]


# -- tickets ---------------------------------------------------------------------------


def _tickets(queue: Path) -> list[Path]:
    try:
        return sorted(p for p in queue.iterdir() if p.suffix == ".ticket")
    except OSError:
        return []


def _owned(path: Path) -> bool:
    """Does a live process hold the flock on this ticket? Unlinks it when none does."""
    try:
        with fsio.file_lock(path, 0, create=False):
            with contextlib.suppress(OSError):
                path.unlink()  # we got the lock: no owner is left
            return False
    except fsio.LockTimeout:
        return True  # held by its owner
    except FileNotFoundError:
        return False
    except OSError:
        return True  # cannot tell: keep it in line rather than let someone jump it


def live_tickets(queue: Path) -> list[Path]:
    """The tickets with a live owner, oldest first; the dead ones and orphans are removed."""
    now = CLOCK.wall()
    for p in _entries(queue, ".new"):
        with contextlib.suppress(OSError):  # one entry vanishing (renamed) must not end the sweep
            if now - p.stat().st_mtime > _ORPHAN_S:
                _owned(p)  # unlinks it when its creator is dead
    return [p for p in _tickets(queue) if _owned(p)]


def _entries(queue: Path, suffix: str) -> list[Path]:
    try:
        return sorted(p for p in queue.iterdir() if p.suffix == suffix)
    except OSError:
        return []


def _locked_by_other(path: Path) -> bool:
    """Does a live process hold the flock on `path`? Never unlinks (a young file may be mid-way
    to being locked by its creator)."""
    try:
        with fsio.file_lock(path, 0, create=False):
            return False
    except fsio.LockTimeout:
        return True
    except OSError:
        return False


def _pending_before(queue: Path, mine: str = "\uffff") -> bool:
    """Is a ticket older than `mine` still being made (its hidden `.new` file locked by its
    live creator)? It already has its place in line, so nobody may pass it."""
    now = CLOCK.wall()

    def making(p: Path) -> bool:
        if p.name[1:-4] >= mine:
            return False
        with contextlib.suppress(OSError):  # just created: its creator may not have locked it yet
            if 0 <= now - p.stat().st_mtime <= _PENDING_S:  # a future mtime is no proof of youth
                return True
        return _locked_by_other(p)

    return any(making(p) for p in _entries(queue, ".new"))


def in_line(queue: Path) -> bool:
    """Is anyone queueing, a ticket still being made included?"""
    return bool(live_tickets(queue)) or _pending_before(queue)


class Ticket:
    """One waiter's place in the line; hold it as a context manager."""

    def __init__(self, queue: Path) -> None:
        self.queue = queue
        self.path: Path | None = None
        self._stack = contextlib.ExitStack()

    def __enter__(self) -> Ticket:
        self.queue.mkdir(parents=True, exist_ok=True)
        # never older than a ticket already in line OR still being made (its hidden name); hidden
        # first: a ticket moves hidden -> visible, so scanning in that order cannot miss one
        seen = [
            p.name.lstrip(".").split("-", 1)[0]
            for p in _tickets(self.queue) + _entries(self.queue, ".new")
        ]
        floor = max((int(n) for n in seen if n.isdigit()), default=-1) + 1
        name = (
            f"{max(CLOCK.wall_ns(), floor):020d}-{proc.current_pid()}-{secrets.token_hex(4)}.ticket"
        )
        pending = self.queue / f".{name}.new"
        try:
            self._stack.enter_context(fsio.file_lock(pending, 1.0))
            fsio.write_in_place(
                pending,
                json.dumps({"pid": proc.current_pid(), "start": proc_start(proc.current_pid())}),
            )
            pending.rename(self.queue / name)  # the flock follows the inode
            self.path = self.queue / name
        except BaseException:
            with contextlib.suppress(OSError):
                pending.unlink()
            self._stack.close()
            raise
        return self

    def ahead(self) -> int:
        """How many live tickets are older than this one (stops counting at 1: all that
        matters is whether anyone is ahead, and a probe costs a syscall pair per ticket)."""
        mine = self.path.name if self.path else ""
        if _pending_before(self.queue, mine):
            return 1
        for p in _tickets(self.queue):
            if p.name >= mine:
                break
            if _owned(p):
                return 1
        return 0

    def __exit__(self, *exc: object) -> None:
        if self.path is not None:
            with contextlib.suppress(OSError):
                self.path.unlink()
        self._stack.close()


def queue_length(lock: Path) -> int:
    """How many waiters are in line for `lock` right now."""
    return len(live_tickets(queue_dir(lock)))


# -- the holder ------------------------------------------------------------------------


def _write_note(lock: Path) -> None:
    pid = proc.current_pid()
    note = {
        "pid": pid,
        "start": proc_start(pid),
        "agent": (env.DEFAULT.get("DDFLOW_AGENT") or ""),
        "cmd": _cmdline(pid),
        "at": CLOCK.wall(),
    }
    with contextlib.suppress(OSError):
        path = note_path(lock)
        path.parent.mkdir(parents=True, exist_ok=True)
        fsio.write_in_place(path, json.dumps(note))


def holder(lock: Path) -> dict[str, Any] | None:
    """The live holder's note, or None (no note, a dead holder's, or a reused pid's)."""
    try:
        note = json.loads(note_path(lock).read_text(encoding="utf-8"))
        pid = int(note["pid"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not isinstance(note, dict) or not _alive(pid, str(note.get("start", ""))):
        return None
    return note


def holder_text(lock: Path, *, full: bool = False) -> str:
    """`agent A, held 12s` for the timeout message, '' when no live note exists; `full` leads
    with the holder's pid and command (for when the kernel could not name it)."""
    note = holder(lock)
    if note is None:
        return ""
    parts = []
    if full:
        parts.append(f"pid {note['pid']}" + (f" ({note['cmd']})" if note.get("cmd") else ""))
    if note.get("agent"):
        parts.append(f"agent {note['agent']}")
    with contextlib.suppress(TypeError, ValueError, KeyError):
        parts.append(f"held {max(0.0, CLOCK.wall() - float(note['at'])):.0f}s")
    return ", ".join(parts)


def queue_text(lock: Path) -> str:
    """` N waiting in line.` (or '') for the timeout message."""
    n = queue_length(lock)
    return f" {n} waiting in line." if n else ""


# -- the lock --------------------------------------------------------------------------


@contextlib.contextmanager
def fair_lock(
    lock: Path,
    timeout_s: float,
    *,
    poll_s: float = 0.02,
    clock: Any = None,
    on_wait: Callable[[float], None] | None = None,
    notice_s: float = 5.0,
) -> Iterator[None]:
    """Hold the flock on `lock`, waiters served in arrival order; `fsio.LockTimeout` past
    `timeout_s` (the whole wait, from arrival, as the bare lock counted it).

    `on_wait(waited_s)` is called once when the wait has outlasted `notice_s` (as
    `fsio.file_lock` does), so the caller can say it is waiting; it never raises into the wait."""
    clock = CLOCK if clock is None else clock
    queue = queue_dir(lock)
    deadline = clock.monotonic() + max(0.0, timeout_s)
    with contextlib.ExitStack() as stack:
        _acquire(stack, lock, queue, deadline, timeout_s, poll_s, clock, on_wait, notice_s)
        _write_note(lock)
        try:
            yield
        finally:
            with contextlib.suppress(OSError):  # before the release, or we delete the next holder's
                note_path(lock).unlink()


def _acquire(
    stack: contextlib.ExitStack,
    lock: Path,
    queue: Path,
    deadline: float,
    timeout_s: float,
    poll_s: float,
    clock: Any,
    on_wait: Callable[[float], None] | None = None,
    notice_s: float = 5.0,
) -> None:
    started = clock.monotonic()
    told = on_wait is None or notice_s <= 0
    ticket: Ticket | None = None
    usable = True  # the queue directory works; else this is the bare polled flock
    try:
        while True:
            if usable and ticket is None:
                if not in_line(queue):
                    try:  # nobody ahead: the fast path, no ticket made
                        stack.enter_context(fsio.file_lock(lock, 0, poll_s=poll_s))
                        return
                    except fsio.LockTimeout:
                        pass
                try:
                    ticket = Ticket(queue).__enter__()
                except OSError:
                    usable = False
            head = ticket is None or ticket.ahead() == 0
            if head:
                try:
                    stack.enter_context(fsio.file_lock(lock, 0, poll_s=poll_s))
                    return
                except fsio.LockTimeout:
                    pass
            now = clock.monotonic()
            if now >= deadline:
                raise fsio.LockTimeout(lock, timeout_s)
            if not told and now - started >= notice_s:
                told = True
                with contextlib.suppress(Exception):
                    on_wait(now - started)  # type: ignore[misc]
            # the head alone races for the lock, so it polls fast (a quicker hand-off than the
            # free-for-all had); the rest cannot take it yet and poll at the normal pace
            step = poll_s / _HEAD_DIVISOR if head else poll_s
            clock.sleep(max(0.0, min(step, deadline - clock.monotonic())))
    finally:
        if ticket is not None:
            ticket.__exit__(None, None, None)


__all__ = [
    "Ticket",
    "fair_lock",
    "holder",
    "holder_text",
    "queue_dir",
    "queue_length",
    "queue_text",
]
