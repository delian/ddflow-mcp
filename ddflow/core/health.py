"""What is wrong with the lanes, as a pure function of facts (DX-health-watch).

On 2026-10-15 an agent sat idle for an hour behind a lease its heartbeat loop kept
renewing, three agents deadlocked for 45 minutes, and a stopped agent was found by
reading timestamps by hand. This module is the inspection that would have said so: it
takes plain values -- one `Lane` per lease, one `Proc` per job, the standing waits and
the wait-for cycles -- and returns `Finding`s. No state, no clock, no I/O, so `doctor`,
`status`, `ddflow health` and the periodic pass read one answer.

Six conditions, each with evidence and the command that corrects it:

* IDLE         a current lease whose holder shows no progress for ``idle_s`` (earlier than
               STALLED): a nudge, nothing is taken.
* STALLED      the same for ``stall_s`` (a heartbeat is not progress: the watermark is the
               newest event, commit or file change).
* UNRESPONSIVE a nudge or stop request that no progress or release answered for ``reply_s``.
* LOCKED       a lane in a cycle of the wait-for graph, or waiting on a stalled lane's lease.
* CRASHED      a lease that ran out (or was recorded expired) over a worktree that holds work,
               or one that could not be measured; or a live lease whose holder's process is
               gone and which was last renewed ``crash_s`` ago: the work is at risk, never the
               lane's fault.
* RUNAWAY      a job still running after ``runaway_s``.
* ORPHAN_WAIT  a lane showing no progress for ``orphan_s`` whose newest registered run (a
                gate, review, ci or pins run in the live-run registry) is already finished
                -- its outcome recorded -- or whose process is gone with no outcome: the
                lane is 'waiting on nothing' and the run must be rerun. A holder that renewed
                its lease after the outcome landed has moved on, and is not reported.
* LAPSED_ALIVE a lease that lapsed while its holder's process still lives (a long gate or
                review outlived the TTL, or its heartbeat thread died): NEVER a crash, the
                holder resumes with ``resume_own``, and nothing is recorded expired.
* RESTARTED    the machine restarted (the boot id changed, `infra.worktree.restart_record`): ONE
               finding naming the lanes that died with it, the recorded /tmp files that
               vanished and the next call (`ddflow handoff`); the per-lane IDLE and
               ORPHAN_WAIT noise of those lanes is suppressed for ``window_s`` (CRASHED is
               not: recovery still needs it). Advice only.
* READY_TO_LAND a finished item that never merged: its gates are done (only ``merge``
                owed) and commits sit ahead of the base. Proposed, never landed.
* MERGE_INTERRUPTED a merge left mid-flight (MERGE_HEAD / unmerged paths) or one that
                landed in git without a logged merge/complete. Only the landed-unlogged
                half is SAFE_AUTO (record it); a conflicced merge waits for its owner.


Nothing here decides to act; `services.healthwatch` turns findings into corrections.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import clock

RESTARTED = "restarted"
STALLED, LOCKED, CRASHED, RUNAWAY = "stalled", "locked", "crashed", "runaway"
IDLE, UNRESPONSIVE = "idle", "unresponsive"
ORPHAN_WAIT = "orphan_wait"
LAPSED_ALIVE = "lapsed_alive"
READY_TO_LAND = "ready_to_land"
MERGE_INTERRUPTED = "merge_interrupted"
KINDS = (
    RESTARTED,
    CRASHED,
    LOCKED,
    UNRESPONSIVE,
    STALLED,
    IDLE,
    ORPHAN_WAIT,
    RUNAWAY,
    LAPSED_ALIVE,
    READY_TO_LAND,
    MERGE_INTERRUPTED,
)


@dataclass(frozen=True)
class Lane:
    """One lease and what is known of its holder's progress."""

    item: str
    holder: str
    live: bool  # inside its TTL and not recorded expired
    progress_at: float  # epoch seconds of the newest work (never a renewal)
    #: True = the worktree holds work, False = measured clean, None = could not measure
    work: bool | None = False
    #: an expiry is already recorded in the log (the lane was marked recoverable)
    recorded: bool = False
    worktree: str = ""
    #: when the lease was last renewed (epoch seconds)
    renewed_at: float = 0.0
    #: the holder's declared process has exited (`harness_identity.liveness`), with its pids
    gone: bool = False
    pids: tuple[int, ...] = ()
    #: when the newest nudge or stop request for this lease was made; 0.0 for none
    asked_at: float = 0.0
    #: the lease lapsed but the holder's declared process is still alive (research row f):
    #: NEVER treated as crashed, NEVER recorded expired while its process lives
    lapsed_alive: bool = False
    #: the live pids proving ``lapsed_alive`` (a long gate/review outlived its TTL, or the
    #: heartbeat thread died while the foreground command lives on)
    live_pids: tuple[int, ...] = ()
    #: when the lease runs out (renewed_at + ttl_s), 0 = unknown: what RESTARTED says it expires at
    expires_at: float = 0.0


@dataclass(frozen=True)
class Proc:
    """One job that has not ended."""

    id: str
    item: str
    started_at: float
    running: bool


@dataclass(frozen=True)
class Wait:
    """``agent`` waits on ``item`` behind the leases ``on`` (``(item, holder)`` pairs)."""

    item: str
    agent: str
    on: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class Run:
    """One registered gate/review/ci/pins run of an item (the live-run registry,
    `services.gates.running`). `alive` says whether the process is still going (None =
    unknown: another host, or the run left no marker); `outcome` is the recorded outcome
    of a run that finished ("" while none is recorded); `ended_at` is when it ended (0 =
    unknown: unfinished, or left no record of when it stopped); `expected_s` is how long
    it was expected to take (0 = unknown)."""

    item: str
    gate: str
    pid: int = 0
    started_at: float = 0.0
    alive: bool | None = None
    log_path: str = ""
    outcome: str = ""
    ended_at: float = 0.0
    expected_s: float = 0.0


@dataclass(frozen=True)
class Limits:
    """Seconds; 0 turns a check off. The shipped values are `[health]`'s, not these."""

    stall_s: float = 3600
    runaway_s: float = 14400
    idle_s: float = 0
    reply_s: float = 0
    crash_s: float = 0
    orphan_s: float = 0


@dataclass(frozen=True)
class Ready:
    """An item that finished its gates but never ran merge/complete: only landing is owed.

    Gathered (with git) by `services.healthwatch`; here it is the plain facts a judge reads.
    ``owed`` is the still-unsettled required gates — for a ready-to-land item exactly
    ``("merge",)`` — and ``commits_ahead`` the commits its branch holds beyond the base."""

    item: str
    holder: str
    commits_ahead: int = 0
    owed: tuple[str, ...] = ()
    branch: str = ""


@dataclass(frozen=True)
class MergeHang:
    """A merge that did not conclude cleanly (research row h).

    ``merging``       MERGE_HEAD is set or a path is left unmerged in ``tree``: a merge
                      genuinely mid-flight, whose owner alone may conclude or abort it.
    ``landed_unlogged`` the branch head is on the base but no ``merge``/``complete`` was
                      logged: SAFE_AUTO may record it, idempotently (verify the head is an
                      ancestor of the base).
    """

    item: str
    holder: str
    tree: str = ""
    merging: bool = False
    landed_unlogged: bool = False
    head: str = ""
    base: str = ""


@dataclass(frozen=True)
class Restart:
    """A restart of the machine, from the kept record (`services.recovery_boot.fact`).

    ``boot_time`` is when the machine booted (0 = unknown: ``detected_at`` stands in); a lease last
    renewed before it belongs to a holder the restart killed. ``window_s`` is how long the finding
    and its suppression last, ``lanes_max`` how many lanes and files the finding names."""

    previous: str
    boot_id: str
    detected_at: float
    boot_time: float = 0.0
    window_s: float = 3600
    lanes_max: int = 10
    vanished: tuple[str, ...] = ()


@dataclass(frozen=True)
class Finding:
    kind: str
    item: str
    holder: str
    age_s: float
    detail: str
    fix: str
    #: extra structured evidence a correction reads (a cycle, the waiters, a job id)
    evidence: dict[str, Any] = field(default_factory=dict)

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.kind, self.item, self.holder)

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "item": self.item,
            "holder": self.holder,
            "age_s": round(self.age_s, 1),
            "detail": self.detail,
            "fix": self.fix,
            "evidence": self.evidence,
        }

    def render(self) -> str:
        return f"{self.kind.upper()} {self.item} ({self.holder}): {self.detail}. Fix: {self.fix}"


def _stalled(lane: Lane, waiters: list[str], age: float) -> Finding:
    if waiters:
        fix = (
            f"`ddflow claim {waiters[0]} --break` (its work is kept), or ask {lane.holder} to yield"
        )
        why = f"{', '.join(waiters)} waits for its files"
    else:
        fix = f"nudge {lane.holder}; nothing waits for it, so nothing is taken"
        why = "nothing waits for it"
    return Finding(
        STALLED,
        lane.item,
        lane.holder,
        age,
        f"lease is current but no progress for {_age(age)}; {why}",
        fix,
        {"waiters": waiters},
    )


def _age(s: float) -> str:
    return clock.fmt_age(s)


def _idle(lane: Lane, age: float) -> Finding:
    return Finding(
        IDLE,
        lane.item,
        lane.holder,
        age,
        f"lease is renewed but no progress for {_age(age)}",
        f"nudge {lane.holder}; nothing is taken",
        {},
    )


def _unresponsive(lane: Lane, waiters: list[str], now: float) -> Finding:
    asked = now - lane.asked_at
    if waiters:
        fix = (
            f"park {lane.holder}'s lane and `ddflow claim {waiters[0]} --break` "
            "(its work is kept), or wait for it"
        )
    else:
        fix = f"nothing waits for it, so nothing is taken; ask the operator about {lane.holder}"
    return Finding(
        UNRESPONSIVE,
        lane.item,
        lane.holder,
        asked,
        f"asked {_age(asked)} ago, no progress and no release since",
        fix,
        {"waiters": waiters, "asked_s": round(asked, 1)},
    )


def _dead(ln: Lane, now: float) -> Finding:
    held = {None: "unmeasurable work", False: "no work to lose"}.get(
        ln.work, "unmerged or uncommitted work"
    )
    pids = ", ".join(map(str, ln.pids))
    return Finding(
        CRASHED,
        ln.item,
        ln.holder,
        now - ln.renewed_at,
        f"holder's process is gone (pid {pids}) with {held} in {ln.worktree or 'its tree'}; "
        f"last renewed {_age(now - ln.renewed_at)} ago",
        f"`ddflow recover` shows the work; `ddflow health --run --mode apply` records the lease "
        f"expired (the work is kept), then `ddflow claim {ln.item}` resumes it",
        {"worktree": ln.worktree, "recorded": ln.recorded, "work": ln.work, "pids": list(ln.pids)},
    )


def _crashed(ln: Lane, now: float) -> Finding:
    where = f" in {ln.worktree}" if ln.worktree else ""
    held = "unmeasurable work" if ln.work is None else "unmerged or uncommitted work"
    return Finding(
        CRASHED,
        ln.item,
        ln.holder,
        now - ln.progress_at,
        f"lease expired with {held}{where}"
        + ("; recorded expired, awaiting recovery" if ln.recorded else ""),
        f"`ddflow recover` shows the work; `ddflow claim {ln.item}` resumes it",
        {"worktree": ln.worktree, "recorded": ln.recorded, "work": ln.work},
    )


def _lapsed_alive(ln: Lane, now: float) -> Finding:
    """A lease that lapsed while its holder's process lives on (research row f): the opposite
    of a crash. Never recorded expired, never offered to another agent unsolicited."""
    pids = ", ".join(map(str, ln.live_pids))
    return Finding(
        LAPSED_ALIVE,
        ln.item,
        ln.holder,
        now - ln.renewed_at,
        f"lease lapsed but the holder's process is alive (pid {pids}); a long gate or "
        "review outlived the TTL, or the heartbeat thread died",
        f"the holder re-claims its own work with `ddflow claim {ln.item}` (resume_own); "
        "its lease is never recorded expired while its process lives",
        {"pids": list(ln.live_pids), "worktree": ln.worktree, "renewed_at": ln.renewed_at},
    )


def _readies(ready: list[Ready]) -> list[Finding]:
    """Items that finished their gates but never merged: propose landing them, land nothing."""
    out: list[Finding] = []
    for r in ready:
        if r.commits_ahead <= 0:
            continue  # nothing ahead of the base: nothing to land, no recovery owed
        if any(g != "merge" for g in r.owed):
            continue  # owes work beyond merge: not ready to land
        owed = ", ".join(r.owed) if r.owed else "nothing"
        out.append(
            Finding(
                READY_TO_LAND,
                r.item,
                r.holder,
                0.0,
                f"{r.commits_ahead} commit(s) ahead on {r.branch or r.item}; owed: {owed}",
                f"propose `ddflow merge {r.item}` (never landed automatically)",
                {
                    "commits_ahead": r.commits_ahead,
                    "owed": list(r.owed),
                    "branch": r.branch,
                },
            )
        )
    return out


def _merge_hangs(merges: list[MergeHang]) -> list[Finding]:
    """A merge mid-flight, or one that landed without being logged (research row h)."""
    out: list[Finding] = []
    for m in merges:
        if m.merging:
            detail = f"a merge is mid-flight in {m.tree or 'its tree'}"
            fix = (
                "its owner concludes or aborts it; only a dead integrator's entries are "
                "requeued (SAFE_AUTO) — never `merge --abort` without the owner"
            )
        elif m.landed_unlogged:
            detail = (
                f"branch head {m.head[:8] or '?'} is in {m.base[:8] or 'its base'} but no "
                "merge/complete was logged"
            )
            fix = "record merge and complete (idempotent: verify `git merge-base --is-ancestor` first)"
        else:
            continue
        out.append(
            Finding(
                MERGE_INTERRUPTED,
                m.item,
                m.holder,
                0.0,
                detail,
                fix,
                {
                    "merging": m.merging,
                    "landed_unlogged": m.landed_unlogged,
                    "tree": m.tree,
                    "head": m.head,
                    "base": m.base,
                },
            )
        )
    return out


def _link_locks(k: dict[str, Any]) -> list[tuple[str, str]]:
    """The (item, holder) pairs one cycle link locks: the waiter's item, then each lease of
    the holder in its way (``blocker`` is the first; ``blockers`` names the rest)."""
    locks = [(k["item"], k["agent"])]
    blocks = [k["blocker"]] if k.get("blocker") else []
    blocks += list(k.get("blockers") or [])
    locks += [(b, k["holder"]) for b in dict.fromkeys(blocks) if b and b != k["item"]]
    return locks


def _cycle_locks(cycles: list[dict[str, Any]], seen: set[tuple[str, str]]) -> list[Finding]:
    out = []
    for c in cycles:
        loop = " -> ".join([*c["agents"], c["agents"][0]])
        for k in c["links"]:
            for item, holder in _link_locks(k):
                if (item, holder) in seen:
                    continue
                seen.add((item, holder))
                out.append(
                    Finding(
                        LOCKED,
                        item,
                        holder,
                        0.0,
                        f"in a lease deadlock {loop} over {', '.join(c['files']) or 'its files'}",
                        c["remedy"] or "`ddflow doctor` names the edge that ends it",
                        {"cycle": c["agents"], "via": "cycle"},
                    )
                )
    return out


def _stalled_locks(
    waits: list[Wait],
    by_item: dict[str, Lane],
    stalled: dict[str, Finding],
    seen: set[tuple[str, str]],
    now: float,
) -> list[Finding]:
    out = []
    for w in waits:
        behind = [b for b, _h in w.on if b in stalled and b != w.item]
        if (w.item, w.agent) in seen or not behind:
            continue
        seen.add((w.item, w.agent))
        lane = by_item[behind[0]]
        out.append(
            Finding(
                LOCKED,
                w.item,
                w.agent,
                now - lane.progress_at,
                f"waits on {behind[0]}, held by {lane.holder}, which has made no progress "
                f"for {_age(now - lane.progress_at)}",
                stalled[behind[0]].fix,
                {"behind": behind, "via": "stalled"},
            )
        )
    return out


def _runaways(procs: list[Proc], now: float, limit: float) -> list[Finding]:
    return [
        Finding(
            RUNAWAY,
            p.item,
            p.id,
            now - p.started_at,
            f"job {p.id} has run for {_age(now - p.started_at)}",
            f"`ddflow job list` shows it; end it yourself with `ddflow job end {p.id}` "
            "once you have looked (the watchdog never signals a process)",
            {"job": p.id},
        )
        for p in procs
        if limit > 0 and p.running and now - p.started_at >= limit
    ]


def _orphan(lane: Lane, run: Run, now: float) -> Finding:
    """One lane whose newest registered run is already over: it is 'waiting on nothing'."""
    name = f"{run.gate} run {run.pid}" if run.pid else run.gate
    if run.outcome:
        age = now - run.ended_at if run.ended_at else 0.0
        when = f" that ended {_age(age)} ago" if run.ended_at else ""
        detail = (
            f"waits on {name}{when} (outcome recorded: {run.outcome}, see `ddflow gate status`)"
        )
    else:
        where = f" (log: {run.log_path})" if run.log_path else ""
        detail = f"waits on {name} that died with no outcome{where}"
        age = now - run.started_at
    return Finding(
        ORPHAN_WAIT,
        lane.item,
        lane.holder,
        age,
        detail,
        f"rerun: `ddflow review {lane.item} --gate {run.gate}`",
        {"gate": run.gate, "pid": run.pid, "outcome": run.outcome, "log_path": run.log_path},
    )


def _orphans(lanes: list[Lane], runs: list[Run], now: float, limits: Limits) -> list[Finding]:
    """A lane that showed no progress for ``orphan_s`` while its newest registered run is
    finished, or whose pid is gone with no recorded outcome, is waiting on nothing."""
    if limits.orphan_s <= 0:
        return []
    newest: dict[str, Run] = {}
    for r in runs:
        if r.item not in newest or r.started_at > newest[r.item].started_at:
            newest[r.item] = r
    out: list[Finding] = []
    for ln in lanes:
        if not ln.live:
            continue
        r = newest.get(ln.item)
        if r is None:
            continue
        if now - ln.progress_at < limits.orphan_s:
            continue  # progress since the run: not waiting on nothing
        if r.outcome and r.ended_at and ln.renewed_at > r.ended_at:
            # The holder renewed its lease after the outcome landed: a run's own heartbeat
            # thread stops with the run, so that renewal is the lane's, which has seen the
            # outcome and moved on to later work (Be7622f23fc). Not waiting on that run.
            continue
        if r.outcome or r.alive is False:
            out.append(_orphan(ln, r, now))
    return out


def _judge(
    ln: Lane,
    waiters: list[str],
    now: float,
    limits: Limits,
    stalled: dict[str, Finding],
    out: list[Finding],
) -> None:
    """One lane's own findings: into ``out``, and its STALLED one also into ``stalled``."""
    age = now - ln.progress_at
    if ln.live and ln.gone and limits.crash_s > 0 and now - ln.renewed_at >= limits.crash_s:
        out.append(_dead(ln, now))
        return
    if ln.live and limits.stall_s > 0 and age >= limits.stall_s:
        stalled[ln.item] = _stalled(ln, waiters, age)
    elif ln.live and limits.idle_s > 0 and age >= limits.idle_s:
        out.append(_idle(ln, age))
    unanswered = ln.asked_at and ln.progress_at < ln.asked_at
    if ln.live and limits.reply_s > 0 and unanswered and now - ln.asked_at >= limits.reply_s:
        out.append(_unresponsive(ln, waiters, now))
    if not ln.live:
        _lapsed(ln, now, out)


def _lapsed(ln: Lane, now: float, out: list[Finding]) -> None:
    """A non-live lane: LAPSED_ALIVE when its holder lives on (never a crash), else CRASHED
    when it holds work."""
    if ln.lapsed_alive:
        out.append(_lapsed_alive(ln, now))
    elif ln.work is not False:
        out.append(_crashed(ln, now))


def _more(n: int, shown: int) -> str:
    return f" (+{n - shown} more)" if n > shown else ""


def _restarted(r: Restart, dead: list[Lane], now: float) -> Finding:
    """The one RESTARTED finding: who died with the machine, what vanished, what to run."""
    cap = max(1, r.lanes_max)
    shown = sorted(dead, key=lambda ln: (ln.item, ln.holder))[:cap]
    rows = [
        {
            "item": ln.item,
            "holder": ln.holder,
            "live": ln.live,
            "lease_left_s": max(0, int(ln.expires_at - now)) if ln.expires_at else 0,
        }
        for ln in shown
    ]
    lost = list(r.vanished)[:cap]
    who = ", ".join(f"{ln.holder}/{ln.item}" for ln in shown) or "none held a lease"
    text = (
        f"the machine restarted (boot {r.previous[:8]} -> {r.boot_id[:8]}, seen {_age(now - r.detected_at)}"
        f" ago): {len(dead)} lane(s) died with it: {who}{_more(len(dead), len(shown))}"
    )
    if r.vanished:
        text += f"; {len(r.vanished)} recorded /tmp file(s) are gone: {', '.join(lost)}"
        text += _more(len(r.vanished), len(lost))
    return Finding(
        RESTARTED,
        "",
        "",
        now - r.detected_at,
        text,
        "ddflow handoff",
        {
            "owner": "the lead session (coordinator): it resumes the lanes",
            "next": "ddflow handoff",
            "dedupe": f"restarted:{r.boot_id}",
            "previous": r.previous,
            "boot_id": r.boot_id,
            "detected_at": r.detected_at,
            "boot_time": r.boot_time,
            "lanes": rows,
            "lanes_total": len(dead),
            "vanished": lost,
        },
    )


def _restart_noise(
    found: list[Finding], restart: Restart, lanes: list[Lane], now: float, alive_s: float = 0
) -> list[Finding]:
    """``found`` with the IDLE/ORPHAN_WAIT of the lanes the restart killed folded into ONE RESTARTED
    finding. The folding lasts ``window_s``; the finding itself lasts as long as a lane that died with
    the restart still holds a lease (an owner has not resumed it yet) or the window runs."""
    if restart.window_s <= 0:
        return found
    cut = restart.boot_time or restart.detected_at
    # died WITH the restart: the lease was last renewed shortly before the boot (within ``alive_s``
    # of the real boot time, when it is known: a holder that stopped renewing earlier was already dead) and was still
    # running at it (a lease that had lapsed before the boot belongs to a holder that died earlier)
    dead = [
        ln
        for ln in lanes
        if ln.renewed_at < cut
        and (alive_s <= 0 or not restart.boot_time or cut - ln.renewed_at <= alive_s)
        and (not ln.expires_at or ln.expires_at >= cut)
    ]
    within = now - restart.detected_at <= restart.window_s
    if not within and not dead:
        return found
    kept = found
    if within:
        items = {ln.item for ln in dead}
        kept = [f for f in found if not (f.kind in (IDLE, ORPHAN_WAIT) and f.item in items)]
    return [*kept, _restarted(restart, dead, now)]


def inspect(
    lanes: list[Lane],
    procs: list[Proc],
    waits: list[Wait],
    cycles: list[dict[str, Any]],
    now: float,
    limits: Limits,
    runs: list[Run] = (),
    ready: list[Ready] = (),
    merges: list[MergeHang] = (),
    restart: Restart | None = None,
) -> list[Finding]:
    """Every finding for these facts, ordered by `KINDS`, then by item.

    ``cycles`` are `leasewait.Cycle.as_dict()` rows. A lane is judged on its own facts: a
    lane in a cycle is LOCKED even when it is also stalled (both are reported). ``runs``
    are the live-run registry rows (`Run`): a lane waiting on one that is already over is
    ORPHAN_WAIT. ``ready`` names items whose gates are done except merge (READY_TO_LAND);
    ``merges`` names a merge left mid-flight or landed-but-unlogged (MERGE_INTERRUPTED)."""
    out: list[Finding] = []
    by_item = {ln.item: ln for ln in lanes}
    waiting_for: dict[str, list[str]] = {}
    for w in waits:
        for blocker, _h in w.on:
            if blocker != w.item:
                waiting_for.setdefault(blocker, []).append(w.item)
    stalled: dict[str, Finding] = {}
    for ln in lanes:
        _judge(ln, sorted(set(waiting_for.get(ln.item, []))), now, limits, stalled, out)
    seen: set[tuple[str, str]] = set()
    out += stalled.values()
    out += _cycle_locks(cycles, seen)
    out += _stalled_locks(waits, by_item, stalled, seen, now)
    out += _runaways(procs, now, limits.runaway_s)
    out += _orphans(lanes, runs, now, limits)
    out += _readies(list(ready))
    out += _merge_hangs(list(merges))
    if restart is not None:
        out = _restart_noise(out, restart, lanes, now, limits.stall_s)
    return sorted(out, key=lambda f: (KINDS.index(f.kind), f.item, f.holder))
