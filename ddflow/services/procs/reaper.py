"""Decide which ledgered processes are orphans and stop them (PROC-ledger-reaper).

The safe boundary is OWNERSHIP, not a pattern: only a process the ledger shows ddflow started
(boot id + pid + kernel start time) is ever a target, and only when its owner is gone. At the
moment of the signal the identity is read again (`ProcControl.inspect`): another start time is a
recycled pid, another argv is a process this entry no longer describes, another boot id is a
restarted machine; none of them is signalled. The group is signalled only when the entry says
ddflow made the group for the process AND the process still leads that very group, and never
this process or its own group. Unknown-origin processes are listed (`lookalikes`), never stopped.

Everything is bounded: a grace period, a number of reaps per pass.
"""

from __future__ import annotations

import signal
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from ...adapters.clock import Clock
from ...adapters.proccontrol import ProcControl
from ...adapters.procscan import ProcInfo
from . import ledger as L
from . import model as M

# Verdicts of `assess`: what the ledger and the kernel say about one open entry.
LIVE = "live"  # its owner is running: not ours to stop
ORPHAN = "orphan"  # nothing owns it any more: a candidate
KEPT = "kept"  # its lifetime class outlives its owner and it is not old enough to go
GONE = "gone"  # the process is no longer there (or the machine restarted)
RECYCLED = "recycled"  # the pid now belongs to another process life
MISMATCH = "mismatch"  # same life, another command line: not the process this entry describes

# Results of one reap.
TERMINATED = "terminated"
KILLED = "killed"
SURVIVED = "survived"
REFUSED = "refused"


@dataclass(frozen=True)
class Policy:
    """The bounds of a pass (`[procs]`): the grace between TERM and KILL, how many processes one
    pass may stop, the age after which a durable or shared-daemon process (or one with no owner
    process) is an orphan (0: never), and how often the grace is polled."""

    grace_s: float = 5.0
    max_per_pass: int = 20
    max_age_s: float = 0.0
    poll_s: float = 0.2


@dataclass(frozen=True)
class Assessment:
    entry: M.Entry
    verdict: str
    reason: str


@dataclass(frozen=True)
class Outcome:
    entry: M.Entry
    result: str
    reason: str


def _owner_alive(e: M.Entry, table: ProcControl) -> bool:
    if e.owner_pid <= 0 or not e.owner_start:
        return False
    seen = table.inspect(e.owner_pid)
    return seen is not None and seen.start == e.owner_start


def assess(e: M.Entry, table: ProcControl, policy: Policy, *, now: float) -> Assessment:
    """What is true of one open entry right now. Never signals."""
    if e.boot_id != table.boot_id():
        return Assessment(e, GONE, "the machine restarted since it was recorded")
    seen = table.inspect(e.pid)
    if seen is None:
        return Assessment(e, GONE, "no such process any more")
    if seen.start != e.start:
        return Assessment(e, RECYCLED, f"pid {e.pid} now belongs to another process life")
    if L.argv_digest(seen.argv) != e.argv_digest:
        return Assessment(e, MISMATCH, "its command line is not the recorded one")
    if _owner_alive(e, table):
        return Assessment(e, LIVE, f"owner {e.owner or e.owner_pid} (pid {e.owner_pid}) is running")
    old = policy.max_age_s > 0 and e.started_at > 0 and now - e.started_at >= policy.max_age_s
    has_owner = e.owner_pid > 0
    if e.lifetime == M.EPHEMERAL and has_owner:
        return Assessment(e, ORPHAN, f"owner {e.owner or e.owner_pid} (pid {e.owner_pid}) is gone")
    if old:
        who = "no owner process" if not has_owner else "its owner is gone"
        return Assessment(e, ORPHAN, f"{e.lifetime}, {who}, older than {policy.max_age_s:g}s")
    why = "no owner process is watched" if not has_owner else f"{e.lifetime} outlives its owner"
    return Assessment(e, KEPT, why)


def report(
    entries: Iterable[M.Entry], table: ProcControl, policy: Policy, *, now: float
) -> list[Assessment]:
    """The assessment of every open entry, oldest first. Reads only."""
    open_ = sorted((e for e in entries if e.state == M.RUNNING), key=lambda e: (e.started_at, e.id))
    return [assess(e, table, policy, now=now) for e in open_]


def _group_ok(e: M.Entry, live_pgid: int, table: ProcControl) -> bool:
    return e.group and live_pgid == e.pgid and e.pgid > 1 and e.pgid != table.own_pgid()


def _stop(e: M.Entry, table: ProcControl, clock: Clock, policy: Policy) -> Outcome:
    """TERM, wait the grace, KILL: each step re-reading the identity first."""
    if e.pid <= 1 or e.pid == table.own_pid():
        return Outcome(e, REFUSED, "never this process or pid 1")
    seen = table.inspect(e.pid)
    if seen is None or seen.start != e.start or L.argv_digest(seen.argv) != e.argv_digest:
        return Outcome(e, REFUSED, "the process changed before it could be signalled")
    group = _group_ok(e, seen.pgid, table)
    if e.group and not group and seen.pgid == table.own_pgid():
        return Outcome(e, REFUSED, "its group is this process's own group")
    table.signal(e.pid, signal.SIGTERM, group=group)
    waited = 0.0
    while waited < policy.grace_s:
        step = min(max(policy.poll_s, 0.01), policy.grace_s - waited)
        clock.sleep(step)
        waited += step
        now = table.inspect(e.pid)
        if now is None or now.start != e.start:
            return Outcome(e, TERMINATED, "stopped by SIGTERM")
    again = table.inspect(e.pid)
    if again is None or again.start != e.start or L.argv_digest(again.argv) != e.argv_digest:
        return Outcome(e, TERMINATED, "stopped by SIGTERM")
    table.signal(e.pid, signal.SIGKILL, group=_group_ok(e, again.pgid, table))
    final = table.inspect(e.pid)
    if final is None or final.start != e.start:
        return Outcome(e, KILLED, f"SIGTERM ignored for {policy.grace_s:g}s; stopped by SIGKILL")
    return Outcome(e, SURVIVED, "still running after SIGKILL")


def reap(
    log: L.Appender,
    table: ProcControl,
    clock: Clock,
    policy: Policy,
    entries: Iterable[M.Entry],
    *,
    now: float | None = None,
) -> list[Outcome]:
    """Stop the orphans among ``entries`` (the caller folds the log: `ledger.entries`) and record
    each outcome. Entries whose process is gone or recycled are closed without a signal; a live
    owner's, a kept one and a mismatching one are left alone. At most ``max_per_pass`` are
    stopped; the rest wait for the next pass. Returns what was decided, in order."""
    at = clock.wall() if now is None else now
    out: list[Outcome] = []
    stopped = 0
    for a in report(entries, table, policy, now=at):
        if a.verdict in (GONE, RECYCLED):
            L.record_ended(log, a.entry.id, reason=a.reason)
            out.append(Outcome(a.entry, a.verdict, a.reason))
        elif a.verdict == ORPHAN and stopped < policy.max_per_pass:
            stopped += 1
            res = _stop(a.entry, table, clock, policy)
            if res.result in (TERMINATED, KILLED):
                log.append(
                    L.REAPED,
                    a.entry.id,
                    {"result": res.result, "sig": signal.SIGKILL if res.result == KILLED else signal.SIGTERM,
                     "reason": f"{a.reason}; {res.reason}"[: L.BOUNDS.reason_chars]},
                )  # fmt: skip
            out.append(Outcome(a.entry, res.result, f"{a.reason}; {res.reason}"))
        elif a.verdict == MISMATCH:
            out.append(Outcome(a.entry, MISMATCH, a.reason))
    return out


def lookalikes(
    snapshot: Sequence[ProcInfo], entries: Iterable[M.Entry], patterns: Sequence[str]
) -> list[ProcInfo]:
    """Processes whose command line contains one of ``patterns`` and that the ledger does not
    know (no open entry has that pid and command line). A LIST for a person: nothing here
    signals anything, and a pattern is never a licence to stop a process."""
    known = {(e.pid, e.argv_digest) for e in entries if e.state == M.RUNNING}
    wanted = [p for p in patterns if p.strip()]
    return [
        p
        for p in snapshot
        if (p.pid, L.argv_digest(p.argv)) not in known
        and any(w in " ".join(p.argv) for w in wanted)
    ]
