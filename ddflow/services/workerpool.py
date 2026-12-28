"""One host-wide pool of test workers (DX-suite-slots-weighted-by-workers).

The suite lock counts runs, and `workers.compute` reads a load that lags: runs that start together
each see an idle host and each take the most (seven runs of 96 workers, load 234, 2026-12-28). So a
run DRAWS its workers from a pool all runs of the host share:

* the budget is the share of the cores `workers.compute` aims at (`[schedule.signals.load_per_core]
  .high`); a run alone gets what it asks for, one beside others at most half of what is free;
* a draw is all or nothing, under one mutex, and a run draws once: nobody holds some workers while
  it waits for more;
* a run started inside a run that holds a grant (this thread, or a process below the holder's) has
  a grant of its own, for both may test at once, but it never waits: the outer run may be waiting
  for it. From a full pool it gets the floor, the one way over the budget;
* a grant is a file whose name carries the pid and the units and whose flock its owner holds: the
  workers of a dead run come back with its process;
* waiters go first in, first out (`suitetickets`), so small runs cannot starve a big one.

The wait is queue time: it happens before the command starts and never comes off its timeout.

Ports and adapters: no new port. Time through `adapters.clock`, the process table through
`adapters.proccontrol`, locks through `infra.fsio`."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.proc import current_pid
from ..adapters.proccontrol import DEFAULT as PROCS
from ..infra import fsio
from . import suitetickets as TK
from . import workers as WK
from .procs.ledger import descends

DIR = "workers"
#: Seconds between two looks of a waiting run (it also beats its ticket then).
POLL_S = 0.25


class PoolBusy(RuntimeError):
    """No room for this run's workers for the whole wait. It could not run; it did not fail.
    ``holder`` is the note of the run that has held workers longest, as the suite lock words one."""

    def __init__(self, why: str, held: list[_Held]) -> None:
        super().__init__(why)
        self.holder: dict[str, Any] = held[0].note() if held else {}


@dataclass(frozen=True)
class Grant:
    n: int  #: the most workers the run may start
    waited_s: float = 0.0
    nested: bool = False  #: started inside a run that holds a grant: it did not wait


@dataclass(frozen=True)
class _Held:
    pid: int
    units: int
    holder: str
    since: float  #: epoch seconds

    def note(self) -> dict[str, Any]:
        at_iso = datetime.fromtimestamp(self.since).astimezone().strftime("%H:%M:%S")
        return {"holder": self.holder, "pid": self.pid, "at": self.since, "at_iso": at_iso}


def _held(base: Path, *, sweep: bool = False) -> list[_Held]:
    """The live grants, oldest first. ``sweep`` removes the file of a dead one, which only the
    holder of the mutex may do: another could take one for dead that is being made. A name that is
    none of ours is not a grant."""
    rows = []
    for path in sorted(base.glob("*.grant")):
        try:
            at, pid, units = path.name.removesuffix(".grant").split("-")
            row = _Held(int(pid), int(units), "", int(at) / 1e9)
        except ValueError:
            continue
        try:
            with fsio.file_lock(path, 0, create=False):
                if sweep:
                    with contextlib.suppress(OSError):
                        path.unlink()
        except fsio.LockTimeout:
            who = ""
            with contextlib.suppress(OSError):
                who = path.read_text(encoding="utf-8", errors="replace").strip()
            rows.append(replace(row, holder=who))
        except FileNotFoundError:
            continue
    return rows


def _is_nested(base: Path) -> bool:
    """Whether a run that holds a grant started this one: in this thread, or a process above."""
    pids = {h.pid for h in _held(base)}
    return bool(WK.granted()) or bool(pids and descends(PROCS, current_pid(), pids))


def _grant(stack: contextlib.ExitStack, base: Path, n: int, holder: str) -> None:
    """Note ``n`` workers as held until ``stack`` ends. Only the holder of the mutex may."""
    path = base / f"{CLOCK.wall_ns():020d}-{current_pid()}-{n}.grant"
    stack.enter_context(_granted_file(path, holder))


def _share(ask: int, floor: int, least: int, free: int, *, alone: bool, last: bool) -> int:
    """What a run gets now, 0 for "wait": all it asks for when it is alone, else at most half of
    what is free, but no less than ``least``; on its ``last`` look its floor is enough."""
    if alone:
        return ask
    if free >= least:
        return min(ask, free, max(least, free // 2))
    return min(ask, free) if last and free >= floor else 0


def _full(held: list[_Held], total: int, need: int) -> str:
    who = ", ".join(f"{h.holder or f'pid {h.pid}'} ({h.units})" for h in held)
    used = sum(h.units for h in held)
    return f"waiting for test workers: {used} of {total} in use by {who}; this run needs {need}"


@contextlib.contextmanager
def draw(
    cfg: Any,
    want: int,
    holder: str,
    directory: Path | str,
    *,
    least: int | None = None,
    cores: int | None = None,
    wait_s: float | None = None,
    say: Callable[[str], None],
    tick: Callable[[], None] | None = None,
) -> Iterator[Grant]:
    """Hold up to ``want`` test workers of the pool in ``directory`` for the block, in arrival
    order; `workers.compute` answers no more than that inside it. ``least`` (default: the floor,
    ``[ci].suite_min_workers``) is what it waits for beside others. ``wait_s`` (default
    ``[ci].suite_wait_s``) bounds the wait: `PoolBusy` after it. ``tick`` runs at every look."""
    base = Path(directory) / DIR
    total = WK.budget(cfg, cores)
    ask = min(max(1, want), total)
    floor = min(ask, max(1, int(cfg.ci.suite_min_workers)))
    need = min(ask, max(floor, least or 0))
    wait = max(0.0, float(cfg.ci.suite_wait_s if wait_s is None else wait_s))
    start, said = CLOCK.monotonic(), ""
    with contextlib.ExitStack() as stack:
        if _is_nested(base):
            with fsio.file_lock(base / "pool.lock", TK.LOCK_S):
                free = total - sum(h.units for h in _held(base, sweep=True))
                n = max(floor, min(ask, free // 2))
                _grant(stack, base, n, holder)
            stack.enter_context(WK.limited_to(n))
            yield Grant(n, nested=True)
            return
        ticket = stack.enter_context(TK.Ticket(base / "queue", holder, 0.0))
        while True:
            last = CLOCK.monotonic() - start >= wait
            line = TK.live(base / "queue", float(cfg.ci.suite_queue_stale_s), 0.0, ticket.name)
            with fsio.file_lock(base / "pool.lock", TK.LOCK_S):
                held = _held(base, sweep=True)
                n = 0
                if line and line[0] == ticket.name:
                    free = total - sum(h.units for h in held)
                    n = _share(ask, floor, need, free, alone=not held, last=last)
                if n:
                    _grant(stack, base, n, holder)
                    break
            why = _full(held, total, need)
            if last:
                raise PoolBusy(why, held)
            if why != said:
                said = why
                say(why)
            CLOCK.sleep(POLL_S)
            TK.beat(ticket.path)
            if tick is not None:
                tick()
        with contextlib.suppress(OSError):
            ticket.path.unlink()  # the next in line may draw now
        with WK.limited_to(n):
            yield Grant(n, round(CLOCK.monotonic() - start, 3))


@contextlib.contextmanager
def _granted_file(path: Path, holder: str) -> Iterator[None]:
    with fsio.file_lock(path, TK.LOCK_S):
        try:
            with contextlib.suppress(OSError):
                fsio.write_in_place(path, holder)
            yield
        finally:
            with contextlib.suppress(OSError):
                path.unlink()
