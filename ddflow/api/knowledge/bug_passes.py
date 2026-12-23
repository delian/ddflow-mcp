"""Closing a bug whose tests stopped failing, on the whole-suite runs the log recorded."""

from __future__ import annotations

from functools import partial
from pathlib import Path
from typing import Any

from ...core import outcome as O
from ...services.ci import bug_passes as BP
from ...services.logview import log_view
from .._base import _load
from .bugs import _unknown_bug
from .fix_task_drop import _drop_fix_task, _fix_task_snapshot

KIND = "bug.stopped_failing"


def _worked(st, rec, by_hand: str = "") -> str:
    """Why the bug's fix task is somebody's work, not a queue entry to drop; "" when it is not: a
    lease, a worktree that may hold a fix, or a landed fix not yet completed. ``by_hand`` is the
    agent closing the bug itself: its own lease and an unleased worktree do not hold it back (the
    worktree is kept, as `bug invalid` keeps it)."""
    task = st.items.get(rec.fix_task) if rec.fix_task else None
    if task is None or task.removed or task.terminal:
        return ""
    if task.lease and task.lease.holder != by_hand:
        return f"{task.id} is held by {task.lease.holder}"
    if task.merged_sha:
        return f"{task.id} landed a fix: complete it"
    if task.worktree and not by_hand:
        return f"{task.id} has a worktree with work: {task.worktree}"
    return ""


def close_stopped(log, cfg, bug: str, *, by_hand: bool = False) -> O.Outcome:
    """Close ``bug`` when its recorded runs support it, judged under the append lock. Unless
    ``by_hand``, any work on its fix task keeps it open: the run that closes bugs may carry the
    very identity that is fixing one."""
    needed = BP.runs_needed(cfg.bugs.close_after_passes)
    snapshot = partial(_fix_task_snapshot, log, chain_ledger=cfg.lanes.chain_ledger)
    with log_view(), log.decide_then_append(snapshot) as (st, ledger):
        rec = st.bugs.get(bug)
        if rec is None:
            return _unknown_bug(KIND, bug, st)
        if not rec.open:
            return O.refused(KIND, f"bug {bug} is already closed ({rec.resolution}).", id=bug)
        judged = BP.standing(rec, needed)
        if not judged.ready:
            return O.refused(KIND, f"bug {bug} stays open: {judged.why}.", id=bug)
        if worked := _worked(st, rec, log.agent_id if by_hand else ""):
            return O.refused(KIND, f"bug {bug} stays open: {worked}.", id=bug, held=worked)
        runs = [{"sha": p["sha"], "run": p["run"]} for p in rec.passes]
        evidence: dict[str, Any] = {
            "failed_sha": rec.failed_sha,
            "failed_run": rec.failed_run,
            "passed_sha": runs[-1]["sha"],
            "runs": runs,
        }
        log.append(KIND, bug, evidence)
        removed, kept = _drop_fix_task(
            log, st, rec, ledger=ledger, closed="as stopped failing, no fix identified"
        )
    return O.ok(
        KIND, id=bug, **evidence, fix_task=rec.fix_task, fix_task_removed=removed,
        fix_task_kept=kept,
    )  # fmt: skip


def bug_stopped_failing(repo: Path, bug: str = "", *, agent: str = "") -> O.Outcome:
    """Close ``bug`` as "failed at one commit, passes at another, fix not identified".

    The evidence is never an argument: it is the runs ddflow itself recorded, so the claim
    cannot be made without them (exit 3 says what is missing). Without ``bug``: every open bug
    the deferred run filed, with the passing runs it has and what it still needs."""
    log, cfg, st = _load(repo, agent)
    if bug:
        return close_stopped(log, cfg, bug, by_hand=True)
    needed = BP.runs_needed(cfg.bugs.close_after_passes)
    rows = []
    for rec in sorted(st.bugs.values(), key=lambda b: (b.found_at, b.id)):
        if rec.open and BP.filed_by_run(rec):
            judged = BP.standing(rec, needed)
            why = _worked(st, rec) if judged.ready else judged.why
            rows.append(
                {
                    "id": rec.id,
                    "file": BP.file_named(rec),
                    "ready": judged.ready and not why,
                    "flaky": rec.flaky,
                    "passes": judged.passes,
                    "why": why or judged.why,
                }
            )
    return O.ok(KIND, rows=rows, needed=needed)
