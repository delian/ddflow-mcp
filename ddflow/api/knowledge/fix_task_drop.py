"""Dropping the fix task of a bug that is closed: what is removed, what is kept, and why."""

from __future__ import annotations

from typing import Any

from ...core.model import ABANDONED, OPEN, fold
from ...services import leases as L
from ...services.lanes.chain_writes import append_prepared_terminals, prepare_terminal_ledger
from ...services.logview import view_events, view_state


def _ended_by_abandon(log, item: str) -> bool:
    """Whether the item's last ending event was an abandonment (by this very call)."""
    it = fold(log.read_all(), strict=False).items.get(item)
    return it is not None and it.state == ABANDONED


def _fix_task_snapshot(log, *, chain_ledger: bool):
    events = view_events(log)
    return view_state(log), prepare_terminal_ledger(log, enabled=chain_ledger, events=events)


#: Why `bug invalid` left a fix task alone (`fix_task_kept`), with the words the surfaces
#: say: the queue still wants it (`STILL_QUEUED`), or there is nothing to remove. "" when
#: the bug has no fix task or it was removed. ONE vocabulary, read by the CLI, so a
#: reason added here cannot fall through to the wrong sentence there (roborev, job 1300).
STILL_QUEUED: dict[str, str] = {
    "held": "somebody holds it",
    "needed": "an item is filed under it or needs it",
    "shared": "it fixes another open bug too",
}
NOTHING_TO_REMOVE: dict[str, str] = {
    "finished": "already finished",
    "removed": "already removed from the queue",
    "missing": "not in the queue at all",
}


def _drop_fix_task(
    log, st, rec, *, ledger, reason: str = "", closed: str = "as invalid", moves: Any = None
) -> tuple[str, str]:
    removed, why = _drop_fix_task_unchecked(
        log, st, rec, ledger=ledger, reason=reason, closed=closed, moves=moves
    )
    assert not why or why in STILL_QUEUED or why in NOTHING_TO_REMOVE, why
    return removed, why


def _needs_moved(st, task: str, lander: str) -> dict[str, list[str]]:
    """The needs of every item that needs ``task`` (an ended one too: it may be reopened), with ``lander`` in its place (operator,
    Q23aee86904); {} when that cannot be said for all of them: no such item, or one of them is what
    the lander itself waits for."""
    to = st.items.get(lander) if lander else None
    if to is None or to.removed or to.state == ABANDONED or to.id == task:
        return {}
    ahead, seen = [to.id], {to.id}
    while ahead:
        for n in st.items[ahead.pop()].needs:
            if n in st.items and n not in seen:
                seen.add(n)
                ahead.append(n)
    waiting = [o for o in st.live_items() if task in o.needs]
    if any(o.id in seen for o in waiting):
        return {}
    return {o.id: list(dict.fromkeys(lander if n == task else n for n in o.needs)) for o in waiting}


def _end_fix_task_landed(
    log, fresh, bug: str, sha: str, *, ledger, lander: str = ""
) -> dict[str, Any]:
    """End the bug's fix task using the snapshot checked under the append lock. An item that needs the
    task needs ``lander`` from then on, the item that landed the fix (B0f1501fd09)."""
    rec = fresh.bugs.get(bug)
    if rec is None:
        return {}
    moves = _needs_moved(fresh, rec.fix_task, lander)
    removed, kept = _drop_fix_task(
        log,
        fresh,
        rec,
        moves=moves,
        ledger=ledger,
        reason=f"the fix already landed in {sha[:12]}",
        closed="as fixed",
    )
    abandoned = removed if removed and _ended_by_abandon(log, removed) else ""
    task = fresh.items.get(rec.fix_task) if rec.fix_task else None
    holder = task.lease.holder if kept == "held" and task and task.lease else ""
    return {
        "fix_task": rec.fix_task,
        "fix_task_removed": "" if abandoned else removed,
        "fix_task_abandoned": abandoned,
        "fix_task_kept": kept,
        "fix_task_holder": holder,
        "needs_moved": {"to": lander, "of": sorted(moves)} if moves and removed else {},
    }


def _finished(t, mine: bool) -> bool:
    """The fix task has nothing for a bug close to remove: done or abandoned; not open
    and not the closer's own (it ran under someone else); or already landed through
    ddflow's own merge (B-bug-fixed-removes-merged-fix-task) -- releasing at merge puts
    it back to OPEN, so the first two miss it. `merged_sha` is the one marker merge (and
    PR sync) sets, so it alone names a landed task; `landed_after` is NOT such a marker
    for THIS "should a bug close remove it" question (a task definition may carry one
    without a merge -- `_fixing_item` answers a different question and may still read it).
    A finished task is kept, not removed."""

    return t.terminal or (t.state != OPEN and not mine) or bool(t.merged_sha)


def _append_as_one(log, rows: list[tuple[str, str, dict[str, Any]]], ledger) -> None:
    """All of ``rows`` or none: needs that moved and a task that did not end would not fit."""
    if ledger is None:
        log.append_many(rows)
    else:
        append_prepared_terminals(
            log, rows, ledger
        )  # one `append_many`, with the ledger's own rows


def _still_needed(st, task: str, moves: dict[str, list[str]]) -> bool:
    """Whether something would be stranded without ``task``: open work filed under it, or an item that
    needs it and is not in ``moves``."""
    return bool(st.open_descendants(task)) or any(
        task in o.needs and o.id not in moves for o in st.live_items()
    )


def _drop_fix_task_unchecked(
    log, st, rec, *, ledger, reason: str = "", closed: str = "as invalid", moves: Any = None
) -> tuple[str, str]:
    """Take a false finding's fix task out of the queue, when nothing else wants it: it is
    still OPEN -- or, under the CALLER's own lease, in any non-terminal state (RUNNING,
    BLOCKED), when it is abandoned and released rather than removed (B8f9668d27d); a task
    held by anyone else stays. No other open bug may name it, nothing is filed under it and
    nothing `needs` it -- the guards `api.remove` applies, so a removal here strands no
    one. ``moves`` (item -> its new needs, `_needs_moved`) is the way out of the last guard: those
    needs are recorded together with the task's end, or not at all.
    Returns ``(removed id, "")`` or ``("", why kept)``, the reason a key of
    `STILL_QUEUED` or `NOTHING_TO_REMOVE` (asserted, so a new reason cannot reach the
    surfaces without its sentence),
    so the reply can say what is true: a task somebody has claimed, or that fixes a real
    bug too, stays and the agent decides; a finished or removed one is not "still queued"."""

    if not rec.fix_task:
        return "", ""
    t = st.items.get(rec.fix_task)
    if t is None:
        return "", "missing"
    if t.removed:
        return "", "removed"
    mine = bool(t.lease) and t.lease.holder == log.agent_id
    if t.lease and not mine:  # before the state: a claimed task is RUNNING, and held is the point
        return "", "held"
    if _finished(t, mine):
        return "", "finished"
    if any(b.open and b.id != rec.id and b.fix_task == t.id for b in st.bugs.values()):
        return "", "shared"
    if _still_needed(st, t.id, moves or {}):
        return "", "needed"
    why = f"bug {rec.id} closed {closed}" + (f": {reason}" if reason else "")
    rows = [
        (f"{st.items[i].family}.updated", i, {"needs": needs, "reason": f"{t.id} ends: {why}"})
        for i, needs in (moves or {}).items()
    ]
    if mine:  # the caller's own lease: end the task and release it, as `abandon` does
        _append_as_one(
            log, [*rows, ("item.abandoned", t.id, {"reason": why, "kind": t.kind})], ledger
        )
        L.release(log, t.id, note=f"abandoned: {why}")
        return t.id, ""
    _append_as_one(log, [*rows, ("task.removed", t.id, {"reason": why})], ledger)
    return t.id, ""
