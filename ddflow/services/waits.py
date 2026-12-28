"""Waiting on another agent's claim — and being woken the moment it ends.

Before this, an agent refused by a conflict ("globs overlap B16 held by agent-a") had
two moves: poll `next` on a timer it had to invent, or stop and wait for a person to
say "try again". Both were observed on this repository's own queue: six items sat
blocked behind one lease while their agents idled, and the only thing that ever resumed
them was an operator reading the board. Nothing recorded that anyone was waiting, so the
holder -- the one agent who could have finished sooner, or narrowed its globs -- never
knew it was holding anyone up.

Two halves, deliberately asymmetric:

* **The waiter watches the log.** Every release, completion and abandonment is an event,
  so "has anything changed?" is `EventLog.mark(clock=False)` -- a `stat` per shard,
  no reads -- and the state is re-folded only when it has. A lease that simply EXPIRES appends
  nothing, so the state is also re-checked every `RECHECK_S` regardless.
* **The holder is told, not interrupted.** Waiters register in `.ddflow/local/waits/`,
  which is gitignored: a wait is a fact about a running process on this machine, not a
  fact about the project, and committing it would replay a wait nobody is doing. The
  holder's `heartbeat`, `release` and `complete` read the registry and name who is
  waiting, so the holder learns it at the moments it is already talking to ddflow.

A registration is live only while its process is and its deadline has not passed. A
waiter killed mid-wait leaves a file that the next reader prunes; it can never make a
holder believe someone is waiting who is not.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..core import clock
from ..core.digest import content_digest
from ..core.slug import safe_filename
from ..infra import fsio
from ..infra import hostinfo as H
from ..infra.tomlcfg import atomic_write
from .jobs import alive, proc_start

#: Where waits are registered. Under `.ddflow/local/`, which carries its own `*`
#: `.gitignore` -- see `infra.log._clone_suffix`.
WAITS_DIR = Path(".ddflow") / "local" / "waits"

#: Seconds between `stat` passes over the log shards. Cheap enough to be short; a
#: waiter that notices a release two seconds late has lost nothing.
POLL_S = 2.0

#: Seconds between full re-evaluations when the log has NOT grown. A lease that expires
#: appends no event, so without this a waiter behind a crashed holder would sleep until
#: its own deadline.
RECHECK_S = 30.0


@dataclass
class Waiter:
    """One registered wait: who, for what, blocked on which items, until when."""

    agent: str
    item: str = ""  #: "" = waiting for ANYTHING to become ready
    phase: str = ""
    waiting_on: list[str] = field(default_factory=list)
    reason: str = ""
    since: float = 0.0
    until: float = 0.0
    pid: int = 0
    #: The kernel's start time of ``pid`` when it registered (`jobs.proc_start`): a pid
    #: the kernel has since handed to another process does not keep a dead wait live
    #: (B7395b84149). "" for a registration written before this field, or off Linux.
    pid_start: str = ""
    host: str = ""
    #: Deadline-only: valid until ``until`` whatever its process does. Set when a wait
    #: WAKES (the process then exits, and the agent claims in another one) and for a
    #: place in line held by a refused `claim` (no process to watch). This is the
    #: reservation: a place in line that outlives the process that earned it, but only
    #: for a bounded time.
    woken: bool = False
    #: Refusals of a polling claim (0 for a `wait`). One ask is only a pending place: it
    #: reserves nothing until the agent asks AGAIN (see `reserves`).
    asks: int = 0
    #: How to reach this waiter when its wake fires (`wait --notify`): "" = it polls with
    #: `ddflow wait`; ``send_message:<session-id>`` = the harness session to resume
    #: (SendMessage); ``watch:<url>`` = an inbound URL to POST the wake to (R-wait-wake,
    #: DX-wake-waiters). Advisory: a mechanism ddflow cannot drive is surfaced, not sent.
    notify: str = ""
    path: str = ""  #: the registration file; not serialised

    def live(self, now: float | None = None) -> bool:
        """Past its deadline, or its process gone: not waiting, whatever the file says."""
        now = time.time() if now is None else now
        if self.until and now > self.until:
            return False
        if self.woken:
            return bool(self.until)  # no process to fall back on: only a deadline lapses it
        if not H.same_host(self.host):
            # Another machine sharing the checkout (NFS). Its pid means nothing here, so
            # the deadline is the only evidence -- and it has not passed.
            return True
        return _pid_alive(self.pid, self.pid_start)

    def reserves(self) -> bool:
        """Does this place hold a file against others? A `wait` does; a polling claim only
        from its second ask: one refused agent that took the offered alternative and never
        came back must hold nothing."""
        return self.asks != 1

    def summary(self, now: float | None = None) -> dict[str, object]:
        now = time.time() if now is None else now
        return {
            "agent": self.agent,
            "item": self.item,
            "phase": self.phase,
            "waiting_on": list(self.waiting_on),
            "waiting_s": round(max(0.0, now - self.since)),
            "notify": self.notify,
        }


def _pid_alive(pid: int, started: str = "") -> bool:
    # `jobs.alive` is the one liveness test (it also sees through zombies). pid 0 is
    # guarded here because `kill(0, 0)` signals the whole process GROUP and succeeds.
    if not (pid > 0 and alive(pid)):
        return False
    # Alive -- but the same process? A start time that differs is a reused pid. One that
    # cannot be read now ("") says nothing either way, so it does not overrule `alive`.
    now = proc_start(pid) if started else ""
    return not (started and now and now != started)


def _dir(repo: Path) -> Path:
    return Path(repo) / WAITS_DIR


def register(repo: Path, w: Waiter) -> Waiter:
    """Record ``w`` and return it with its file path set. Written whole, then renamed,
    so a reader never sees half a registration.

    Advisory: where the registry cannot be written (a read-only checkout), the wait
    still runs -- only the holder goes untold -- so this never raises for that.
    """
    d = _dir(repo)
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        return w
    with contextlib.suppress(OSError):
        fsio.ensure_ignored_dir(d.parent)
    w.pid = w.pid or os.getpid()
    if not w.pid_start:
        w.pid_start = proc_start(w.pid)
    w.host = w.host or H.hostname()
    w.since = w.since or time.time()
    if not w.path:
        safe = safe_filename(w.agent, repl="_", unicode=True)
        w.path = str(d / f"{safe}-{w.pid}-{clock.run_stamp()}.json")
    _write(w)
    return w


def update(w: Waiter, *, waiting_on: list[str], reason: str) -> None:
    """Re-point a registration: what blocks a waiter can change while it waits."""
    if waiting_on == w.waiting_on and reason == w.reason:
        return
    w.waiting_on, w.reason = list(waiting_on), reason
    _write(w)


def _write(w: Waiter) -> None:
    if not w.path:
        return  # never registered: the registry was not writable
    body = {k: v for k, v in asdict(w).items() if k != "path"}
    with contextlib.suppress(OSError):
        atomic_write(Path(w.path), json.dumps(body))


def unregister(w: Waiter) -> None:
    if w.path:
        with contextlib.suppress(OSError):
            Path(w.path).unlink()


def mark_woken(w: Waiter, window_s: float) -> None:
    """Keep ``w``'s place in line for ``window_s`` more seconds, whatever its process does.

    A wait returns the moment its item is claimable and exits; the agent claims a moment
    later, from another process. Dropping the registration at the return would leave that
    gap -- the very moment the queue exists for -- open to whoever polls first.
    """
    if not w.path:
        return
    # Not waiting any more, so no holder is told it holds this agent up.
    w.woken, w.waiting_on, w.until = True, [], time.time() + window_s
    _write(w)


def _queue_path(repo: Path, agent: str, item: str) -> Path:
    # Sanitised for the filesystem, then keyed by a hash of the exact pair: two pairs that
    # sanitise alike ("a/b" and "a_b") must not share one place in line.
    digest = content_digest(f"{agent}\0{item}", "sha1", errors="surrogateescape", length=10)
    safe = safe_filename(f"{agent}-q-{item}", repl="_", unicode=True, max=80)
    return _dir(repo) / f"{safe}-{digest}.json"


def queue(
    repo: Path, agent: str, item: str, *, waiting_on: list[str], reason: str, window_s: float
) -> None:
    """Hold ``agent``'s place in line for ``item`` after a refused claim.

    A claim that is refused and tried again is a waiter that never typed `wait`: it polls.
    Its place is its FIRST refusal, but the first refusal is only a PENDING place that
    reserves nothing (an agent that follows the refusal's alternative never returns); the
    second ask makes it real. Each refusal renews the deadline, so it stays in line while
    it keeps asking and loses the place ``window_s`` after it stops. Advisory: an
    unwritable registry means no queue, never a failed claim.
    """
    path = _queue_path(repo, agent, item)
    now = time.time()
    since = now
    with contextlib.suppress(OSError, ValueError, TypeError, KeyError):
        old = json.loads(path.read_text("utf-8"))
        if float(old["until"]) > now:  # a lapsed place is gone: the next refusal re-joins
            since = float(old["since"])
    # A place the agent already holds for this item (a live `wait`, or a wait that woke
    # and has not been claimed on yet) is the place: renew it, never start a younger one.
    for w in live_waiters(repo, now):
        if w.agent == agent and w.item == item:
            if w.woken:
                w.until = now + window_s
                if w.path == str(path):
                    w.asks += 1
                _write(w)
            return
    w = Waiter(
        agent=agent,
        item=item,
        waiting_on=list(waiting_on),
        reason=reason,
        since=since,
        until=now + window_s,
        woken=True,
        asks=1,
        path=str(path),
    )
    w.host = H.hostname()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fsio.ensure_ignored_dir(path.parent.parent)
    except OSError:
        return
    _write(w)


def clear(repo: Path, agent: str, item: str) -> None:
    """``agent`` got ``item``: every place in line it held for it is spent."""
    for w in live_waiters(repo):
        if w.agent == agent and w.item == item:
            unregister(w)


def drop_queue(repo: Path, agent: str, item: str) -> None:
    """Remove the place a refused claim holds (a `wait` for the item has taken it over)."""
    with contextlib.suppress(OSError):
        _queue_path(repo, agent, item).unlink()


def take_place(repo: Path, agent: str, item: str) -> float:
    """When ``agent`` joined the line for ``item`` (its earliest live place), or 0.0 for
    "now". A place held by a refused claim is handed to the wait that follows it (the
    wait carries this ``since`` and then `drop_queue`s the old record, in that order, so
    there is no moment with no place on disk), so typing `wait` never sends an agent to
    the back of a line it has stood in for an hour."""
    if not item:
        return 0.0
    since = [w.since for w in live_waiters(repo) if w.agent == agent and w.item == item]
    return min(since) if since else 0.0


def _well_formed(w: Waiter) -> bool:
    """Every field the right type. Checked whole, up front: a field that is only wrong
    when USED (`since` in the sort) once broke the read for every waiter beside it."""

    def num(v: object) -> bool:
        # Finite: json.loads reads Infinity and NaN, and an infinite `since` never lapses.
        if not isinstance(v, (int, float)) or isinstance(v, bool):
            return False
        try:
            return math.isfinite(v)
        except OverflowError:
            return False  # an integer too large for a float: arithmetic on it would raise

    return (
        all(isinstance(v, str) for v in (w.agent, w.item, w.phase, w.reason, w.host, w.pid_start))
        and isinstance(w.notify, str)
        and isinstance(w.waiting_on, list)
        and all(isinstance(i, str) for i in w.waiting_on)
        and num(w.since)
        and num(w.until)
        and isinstance(w.pid, int)
        and not isinstance(w.pid, bool)
        and isinstance(w.woken, bool)
        and isinstance(w.asks, int)
        and not isinstance(w.asks, bool)
    )


def live_waiters(repo: Path, now: float | None = None) -> list[Waiter]:
    """Every wait still in progress. Dead registrations are pruned as they are found."""
    return live_waiters_checked(repo, now)[0]


def live_waiters_checked(repo: Path, now: float | None = None) -> tuple[list[Waiter], bool]:
    """``(waiters, whole)``: `live_waiters`, and whether every registration could be read. False:
    a wait may be in progress that is not listed. A file removed meanwhile is a wait that ended."""
    now = time.time() if now is None else now
    try:
        files = list(_dir(repo).iterdir())
    except FileNotFoundError:
        return [], True
    except OSError:
        return [], False
    out: list[Waiter] = []
    whole = True
    for path in sorted(f for f in files if f.suffix == ".json"):
        try:
            raw = json.loads(path.read_text("utf-8"))
            if not isinstance(raw, dict):
                continue  # foreign: valid JSON, but no registration, so no wait is missed
            w = Waiter(**{k: v for k, v in raw.items() if k in Waiter.__dataclass_fields__})
            if not _well_formed(w):  # an older format, a hand-written file: skipped whole
                whole = False
                continue
            live = w.live(now)
        except FileNotFoundError:
            continue
        except (OSError, ValueError, TypeError):
            whole = False  # torn or foreign; not ours to delete
            continue
        w.path = str(path)
        if live:
            out.append(w)
        else:
            with contextlib.suppress(OSError):
                path.unlink()
    return sorted(out, key=lambda x: x.since), whole


def waiting_on(repo: Path, item: str, now: float | None = None) -> list[dict[str, object]]:
    """Summaries of the live waits that ``item`` is holding up."""
    now = time.time() if now is None else now
    return [
        w.summary(now) for w in live_waiters(repo, now) if item in w.waiting_on and w.reserves()
    ]
