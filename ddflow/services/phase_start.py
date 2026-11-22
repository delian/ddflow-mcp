"""When a phase falls due for an agent review (RR-phase-start, D-roadmap-review-modes).

The counterpart of the phase-end review. Two reasons make an open phase due, each as a cadence row
`phase_review:<phase>` that `ddflow cadence`, the brief and `doctor` list like any other pass:

* START: its first task became claimable. The phase is open, its own needs are done, NOTHING under it
  has been started or finished, at least one task has all its needs done, and no review of it was
  ever recorded. This needs no new event: a phase that has begun is one whose tasks have a lease or
  are done, which the folded state already says;
* WEEKLY: it has BEGUN (a task started or finished, or a review was recorded) and CHANGED (a task
  added, started or completed) within the last `[roadmap].phase_review_every_days`, and was last
  reviewed longer ago than that, or never. A phase that never began waits for its START review.

The review is `ddflow roadmap review full --phase <phase>` then `collect <run>`: read-only reviewers
file PROPOSALS for that phase; `collect` records the pass under the same cadence name. The safe
mechanical classes are applied only by the deterministic `roadmap review run`, never from here.
Pure over a folded state: it reads, it writes nothing.
"""

from __future__ import annotations

from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..core import clock
from .schedule import last_run_epoch

NAME = "phase_review"


def cadence_name(phase: str) -> str:
    return f"{NAME}:{phase}"


def _epoch(text: str) -> float:
    return clock.epoch(text, default=0.0)


def _done(st, iid: str) -> bool:
    it = st.items.get(iid)
    return it is not None and it.state == "done"


def open_tasks(st, phase: str) -> list:
    return [t for t in st.tasks(phase) if not t.terminal and t.kind != "phase"]


def claimable(st, phase: str) -> list:
    """Open, unleased tasks of ``phase`` whose every need is done."""
    return [
        t for t in open_tasks(st, phase) if t.lease is None and all(_done(st, n) for n in t.needs)
    ]


def untouched(st, phase: str) -> bool:
    """Nothing under the phase has been started (leased, running) or finished."""
    return not any(t.state in ("done", "running") or t.lease is not None for t in st.tasks(phase))


def activity(st, phase: str) -> float:
    """The newest time a task of the phase was added, leased or completed (0.0: none readable)."""
    best = 0.0
    for t in st.tasks(phase):
        best = max(best, _epoch(t.created_at), _epoch(t.completed_at))
        if t.lease is not None:
            best = max(best, float(t.lease.acquired_at or 0.0))
    return best


def why(st, phase_item, now: float, every_days: float, on_start: bool, last: float) -> str:
    """Why ``phase_item`` is due ("start" or "weekly"), or ""."""
    pid = phase_item.id
    if not open_tasks(st, pid):
        return ""
    if on_start and not last and untouched(st, pid) and claimable(st, pid):
        if all(_done(st, n) for n in phase_item.needs):
            return "start"
    begun = bool(last) or not untouched(st, pid)  # a phase that never began waits for its START
    if every_days > 0 and begun and (not last or (now - last) / 86400 >= every_days):
        if activity(st, pid) >= now - every_days * 86400:
            return "weekly"
    return ""


def due(ctx) -> list[dict[str, Any]]:
    """`cadence` evaluator: one row per phase due for its agent review, the START ones first."""
    r = ctx.cfg.roadmap
    if (
        r.mode == "off"
        or not r.phase_review_max_due
        or not (r.phase_review_on_start or r.phase_review_every_days)
    ):
        return []
    now = CLOCK.wall() if ctx.now is None else ctx.now
    rows: list[tuple[int, float, dict[str, Any]]] = []
    for phase in sorted(ctx.st.phases(), key=lambda p: p.id):
        if phase.terminal:
            continue
        name = cadence_name(phase.id)
        last = last_run_epoch(ctx.st, name)
        reason = why(
            ctx.st,
            phase,
            now,
            float(r.phase_review_every_days),
            bool(r.phase_review_on_start),
            last,
        )
        if not reason:
            continue
        rows.append(
            (
                0 if reason == "start" else 1,
                _epoch(phase.created_at),
                {
                    "cadence": name,
                    "since": "never" if not last else clock.fmt_age(now - last, "days", places=1),
                    "every": float(r.phase_review_every_days),
                    "unit": "days",
                    "phase": phase.id,
                    "why": "its first task is claimable"
                    if reason == "start"
                    else "it changed since the last review",
                    "runs": f"`ddflow roadmap review full --phase {phase.id}`, then `ddflow roadmap review collect <run>`: "
                    "read-only reviewers file PROPOSALS for this phase only",
                },
            )
        )
    rows.sort(key=lambda x: (x[0], x[1], x[2]["cadence"]))
    return [row for _k, _t, row in rows[: r.phase_review_max_due]]
