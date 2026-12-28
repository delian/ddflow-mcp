"""The places in a host-wide line of waiters: ticket files (split out of `suitelock`).

A waiter takes a TICKET, a file in a queue directory named by its arrival, holds an flock on it (a
dead waiter's ticket frees itself with the process) and touches it as a heartbeat. The suite lock
and the worker pool (`workerpool`) each have a queue of their own."""

from __future__ import annotations

import contextlib
import json
import re
from pathlib import Path

from ..adapters.clock import DEFAULT as CLOCK
from ..core.digest import content_digest
from ..infra import fsio
from . import suitequeue as SQ

#: A ticket this young may be one whose owner has not locked it yet.
NEW_S = 1.0
#: How long a new waiter waits for its own ticket's lock: a scan may hold it for an instant.
LOCK_S = 5.0


def beat(path: Path) -> None:
    """The heartbeat: a waiter that stops touching its ticket is passed over."""
    with contextlib.suppress(OSError):
        fsio.refresh(path)


# Every check here is check-then-use on a shared directory, so none is atomic; the contract is
# that a scan never CREATES a ticket and that any misreading (a ghost, a late unlink of a retry's
# new file) lasts one poll at most, because every poll rescans.
def live(queue: Path, stale_s: float, grace_s: float, mine: str = "") -> list[str]:
    """The names of the tickets still waiting, oldest first.

    A ticket is live when its owner holds the flock on it and beat within ``stale_s``; a
    PARKED one (its owner gave up the wait) while it is younger than ``grace_s``. Anything
    else is dead and removed: a killed waiter's lock went with it."""
    now = CLOCK.wall()
    found = []
    for path in sorted(queue.glob("*.ticket")) + sorted(queue.glob("*.parked")):
        if path.name == mine:
            found.append(path.name)
            continue
        try:
            age = now - path.stat().st_mtime
        except OSError:
            continue
        if path.suffix == ".parked":
            if age <= grace_s:
                found.append(path.name)
                continue
            try:  # expired: gone, unless a retry is taking it back right now
                with fsio.file_lock(path, 0, create=False):
                    with contextlib.suppress(OSError):
                        path.unlink()
            except fsio.LockTimeout:
                if path.exists():  # a retry holds it, and it is still named
                    found.append(path.name)
            except FileNotFoundError:
                pass  # its owner took it or removed it: nothing to count, nothing to recreate
            continue
        try:
            with fsio.file_lock(path, 0, create=False):  # got it: nobody owns this ticket (yet)
                if not path.exists():  # unlinked after the open: the lock is on a dead inode
                    continue
                if age <= NEW_S:  # created, its owner has not locked it yet: it still has its place
                    found.append(path.name)
                else:
                    with contextlib.suppress(OSError):
                        path.unlink()
        except fsio.LockTimeout:
            if age <= stale_s and path.exists():  # held, and still named (not unlinked meanwhile)
                found.append(path.name)
        except FileNotFoundError:
            continue  # the owner left between the stat and the lock: no ghost is made
    return sorted(found, key=lambda n: n.split(".")[0])


def key(holder: str) -> str:
    holder = re.sub(r"\s*\(pid \d+\)", "", holder)  # a retry is another process: same place
    shown = "".join(c if c.isalnum() else "_" for c in holder)[:80]
    return f"{shown}_{content_digest(holder, length=8)}"  # two holders may read alike when cut


def _parked_for(queue: Path, key: str, grace_s: float) -> Path | None:
    """A ticket this holder parked on an earlier try, still within its grace: its place, to be
    taken back."""
    for path in sorted(queue.glob(f"*-{key}.parked")):
        with contextlib.suppress(OSError):
            if CLOCK.wall() - path.stat().st_mtime <= grace_s:
                return path
    return None


class Ticket:
    """A waiter's place in the queue: a file it holds the flock on."""

    def __init__(
        self,
        queue: Path,
        holder: str,
        grace_s: float,
        note: tuple[str, float, str] | None = None,
        run_id: str = "",
    ) -> None:
        queue.mkdir(parents=True, exist_ok=True)
        self.note = note
        self.run_id = run_id
        self._retaken = False
        name = key(holder)
        self.path = queue / f"{CLOCK.wall_ns():020d}-{name}.ticket"
        if (parked := _parked_for(queue, name, grace_s)) is not None:
            # A retry takes its place back. The rename is atomic: of two retries racing for
            # one parked ticket exactly one wins it, the other queues anew.
            taken = queue / f"{parked.name[: -len('.parked')]}.ticket"
            try:
                parked.rename(taken)
            except OSError:
                pass
            else:
                self.path = taken
                self._retaken = True  # its note was written by the earlier try
                beat(taken)  # young: counted live until its owner has locked it
        self.name = self.path.name
        self.park = False
        self._lock = contextlib.ExitStack()

    def __enter__(self) -> Ticket:
        # A scan that finds an unlocked ticket may hold its lock for an instant (hence LOCK_S);
        # one younger than NEW_S is not removed, so a new owner is never lost in between.
        if self.note is None and not self.run_id and not self._retaken:
            self._lock.enter_context(fsio.file_lock(self.path, LOCK_S))
        elif self._retaken:
            self._lock.enter_context(fsio.file_lock(self.path, LOCK_S))
            if self.run_id:
                note = SQ.read_note(self.path)
                note["run_id"] = self.run_id
                with contextlib.suppress(OSError):
                    fsio.write_in_place(self.path, json.dumps(note))
        else:
            # The note is written BEFORE the ticket has its public name: a scan that globs
            # `*.ticket` the instant the file exists would read an empty note and take a waiter
            # with a class for one without (B-suite-ticket-note-race). The flock follows the
            # inode through the rename.
            pending = self.path.with_name(f".{self.path.name}.new")
            try:
                self._lock.enter_context(fsio.file_lock(pending, LOCK_S))
                if self.note is not None:
                    SQ.write_note(pending, *self.note)
                if self.run_id:
                    note = SQ.read_note(pending) if self.note is not None else {}
                    note["run_id"] = self.run_id
                    fsio.write_in_place(pending, json.dumps(note))
                pending.rename(self.path)
            except BaseException:
                with contextlib.suppress(OSError):
                    pending.unlink()
                self._lock.close()
                raise
        beat(self.path)
        return self

    def __exit__(self, *exc: object) -> None:
        with contextlib.suppress(OSError):
            if self.park:
                beat(self.path)  # the grace runs from now, not from the last look
                self.path.rename(self.path.with_suffix(".parked"))
            else:
                self.path.unlink()
        self._lock.close()
