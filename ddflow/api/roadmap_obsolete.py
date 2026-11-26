"""The production half of the obsolete-bug pass (B1f7c53e77e, D-roadmap-review-modes).

`services.roadmap_review.obsolete` JUDGES; this module reads the queue and runs the tests:

* ``findings`` picks the open bugs tagged ``baseline-red``, reads each one's failing test ids
  back from the summary the baseline-red filer wrote (`services.gates.baseline_summary`), and
  hands them with a recheck runner to the detector. Every candidate becomes a PROPOSAL filed
  on the bug's live fix task (the roadmap review's queue holds work items, not bugs). Bounded:
  at most `[roadmap].max_proposals` bugs are rechecked per pass; the rest are named in a note.
* ``runner`` rechecks one bug's ids TOGETHER in ONE scratch checkout of the base tip (made
  once per pass, removed whatever happens) with the project's own unit_tests command. Only a
  run that passed and counted at least one pass per id is ``passed``; a test the base no longer
  has, a command that is not pytest, no unit_tests gate, no base or no scratch tree is
  ``unavailable`` with the reason -- never a pass.

Nothing here closes a bug or abandons a task: the operator decides each proposal.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..infra import worktree as W
from ..services import gates as G
from ..services import testselect as TS
from ..services.gates import baseline_summary as BSUM
from ..services.gates.defs import load_gates
from ..services.gates.testcmd import counts_of
from ..services.roadmap_review import obsolete as OBS

TAG = "baseline-red"
#: How many deferred bug ids a note names before it only counts the rest.
SHOWN = 20
#: Summary counts a passing recheck may carry: anything else (skipped, xfailed, deselected,
#: error ...) means some named id did not run to a pass.
_CLEAN = ("passed", "warning")
Recheck = Callable[[str, str], OBS.Recheck]


def candidates(st, snap: Mapping[str, Mapping[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    """``(rows for the detector, notes)``: every open baseline-red bug with readable test ids
    and a live fix task; each one left out for another reason is a note, never silence."""
    rows: list[dict[str, Any]] = []
    notes: list[str] = []
    for bug in sorted(st.bugs.values(), key=lambda b: b.id):
        if bug.fixed_at or bug.invalid_at or TAG not in bug.tags:
            continue
        ids = BSUM.ids_of_summary(bug.summary)
        if not ids:
            notes.append(f"{bug.id}: cannot read a failing test id from its summary")
            continue
        task = snap.get(bug.fix_task) if bug.fix_task else None
        if task is None or task.get("terminal"):
            notes.append(f"{bug.id}: no live fix task to attach an obsolete proposal to")
            continue
        rows.append(
            {
                "id": bug.id,
                "state": "open",
                "tags": list(bug.tags),
                "regression_tests": ids,
                "target": bug.fix_task,
            }
        )
    return rows, notes


def findings(repo: Path, cfg, st, snap, *, make_runner=None) -> OBS.Report:
    """The obsolete-bug proposals of one roadmap review pass, with every note."""
    rows, notes = candidates(st, snap)
    cap = max(0, int(cfg.roadmap.max_proposals))
    if len(rows) > cap:
        rest = [r["id"] for r in rows[cap:]]
        shown = ", ".join(rest[:SHOWN]) + (f" (+{len(rest) - SHOWN})" if len(rest) > SHOWN else "")
        notes.append(
            f"obsolete_baseline_red: {len(rest)} more baseline-red bug(s) not rechecked "
            f"this pass ([roadmap].max_proposals = {cap}): {shown}"
        )
        rows = rows[:cap]
    if not rows:
        return OBS.Report(notes=notes)
    wanted = {r["id"]: list(r["regression_tests"]) for r in rows}
    with (make_runner or runner)(repo, cfg, wanted) as recheck:
        report = OBS.baseline_red(rows, recheck)
    report.notes[:0] = notes
    return report


def _unavailable(ids: list[str], why: str) -> dict[str, OBS.Recheck]:
    return {i: OBS.Recheck("unavailable", detail=why) for i in ids}


def _clean_pass(ids: list[str], sha: str, counts: dict[str, int]) -> dict[str, OBS.Recheck]:
    """A passing run: every id passed only when nothing was skipped, deselected or errored and
    at least one pass per id was counted."""
    other = sorted(k for k in counts if k not in _CLEAN)
    if not other and counts.get("passed", 0) >= len(ids):
        return {i: OBS.Recheck("passed", commit=sha) for i in ids}
    why = ", ".join(f"{counts[k]} {k}" for k in other) or "fewer passes than named ids"
    return _unavailable(ids, f"the run on {sha[:8]} passed but not every id ran: {why}")


def _still_red(ids: list[str], sha: str, failing: set[str], partial: bool):
    """A failed run that named failing ids: those failed; the rest passed, unless the run
    stopped short of a verdict on some of them (`_stopped_short`), when they are unreached."""

    def failed(i: str) -> bool:
        return i in failing or any(f.startswith(f"{i}[") for f in failing)

    unreached = OBS.Recheck("unavailable", detail="no verdict (fail-fast, cut list, skip or error)")
    return {
        i: OBS.Recheck("failed", commit=sha)
        if failed(i)
        else (unreached if partial else OBS.Recheck("passed", commit=sha))
        for i in ids
    }


def _stopped_short(cmd: str, ev: dict[str, Any]) -> bool:
    """Did a failed run leave some named id without a verdict? A fail-fast stop, a cut list,
    or any skip, deselect or error in its summary (only passes and failures are verdicts)."""
    counts = counts_of(" ".join(str(s) for s in ev.get("summary") or ()))
    unclean = any(k not in (*_CLEAN, "failed") for k in counts)
    return bool(TS.fail_fast(cmd) or ev.get("failed_tests_more") or unclean)


def _judge(ids: list[str], sha: str, cmd: str, outcome: str, ev: dict[str, Any]):
    """Per-id outcome of one run of ``ids``; a run with no verdict on them is unavailable."""
    failing = {str(f) for f in ev.get("failed_tests") or ()}
    if outcome == "passed" and not failing:
        return _clean_pass(ids, sha, counts_of(" ".join(str(s) for s in ev.get("summary") or ())))
    if outcome == "failed" and failing:
        judged = _still_red(ids, sha, failing, _stopped_short(cmd, ev))
        if any(r.status == "failed" for r in judged.values()):
            return judged
    return _unavailable(
        ids, f"the run on {sha[:8]} ended {outcome or 'without a verdict'} (exit {ev.get('exit')})"
    )


@contextlib.contextmanager
def runner(
    repo: Path, cfg, wanted: Mapping[str, list[str]], *, gates=None, run=None
) -> Iterator[Recheck]:
    """A ``recheck(bug_id, test_id)`` over the base tip; each bug's ids run once, together."""
    gdef = (load_gates(repo, cfg) if gates is None else gates).get("unit_tests")
    base = W.default_branch(repo)
    sha = W.rev(repo, base) if base else ""
    execute = run or (lambda g, where: G.run_command_gate(g, where, cfg=cfg))
    done: dict[str, dict[str, OBS.Recheck]] = {}
    with contextlib.ExitStack() as stack:
        tree: list[Path | None] = []

        def checkout() -> Path | None:
            if not tree:
                made = stack.enter_context(
                    W.scratch_tree(repo, sha, detach=True, prefix="ddflow-obsolete.", quiet=True)
                )
                tree.append(made.path)
            return tree[0]

        def measure(ids: list[str]) -> dict[str, OBS.Recheck]:
            if gdef is None:
                return _unavailable(ids, "no unit_tests gate to run the test with")
            if not sha:
                return _unavailable(ids, f"the base {base or '(none)'} does not resolve")
            where = checkout()
            if where is None:
                return _unavailable(ids, "no scratch checkout of the base could be made")
            cmd = TS.run_command(gdef.command, ids, where)
            if not cmd:
                return _unavailable(ids, "the unit_tests command does not run pytest")
            outcome, ev = execute(replace(gdef, command=cmd), where)
            return _judge(ids, sha, cmd, outcome, ev)

        def recheck(bug_id: str, test_id: str) -> OBS.Recheck:
            if bug_id not in done:
                done[bug_id] = measure(list(wanted.get(bug_id) or [test_id]))
            return done[bug_id].get(test_id) or OBS.Recheck("unavailable", detail="not run")

        yield recheck
