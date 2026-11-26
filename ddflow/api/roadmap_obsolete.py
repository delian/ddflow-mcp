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

Ports and adapters: no new port. The scratch checkout is the existing git-worktree port in
`ddflow/infra/worktree` (`scratch_tree`, `rev`, `default_branch`); the test command runs through
the existing gate runner `services.gates.run_command_gate` (the same pair `api.gate_baseline`
uses to measure a base); the open bugs are read from the folded `State` handed in. This module
is api-layer orchestration; the judging is the pure service `roadmap_review.obsolete`. Both
side effects are injectable for tests and fakes: ``runner(..., gates=, run=)`` and
``findings(..., make_runner=)``.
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
from ..services.roadmap_review import classes as C
from ..services.roadmap_review import obsolete as OBS
from ..services.roadmap_review import proposals as PR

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


def _open(st, rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """``(rows still to recheck, how many already have an open proposal)``: a bug whose
    obsolete proposal is still open is not run again, so the cap advances to the rest."""
    held = PR.open_keys(st)
    todo = [r for r in rows if C.key_of(OBS.KIND, [r["target"]], None) not in held]
    return todo, len(rows) - len(todo)


def _merge_shared(found: list[C.Finding]) -> list[C.Finding]:
    """One proposal per fix task: bugs that share a fix task are named together, so neither
    is dropped as a duplicate of the other (same kind, ids and op give the same key)."""
    by: dict[tuple[str, ...], list[C.Finding]] = {}
    for f in found:
        by.setdefault(f.ids, []).append(f)
    out: list[C.Finding] = []
    for ids, group in by.items():
        if len(group) == 1:
            out.append(group[0])
            continue
        out.append(
            C.Finding(
                group[0].kind,
                group[0].cls,
                ids,
                "; ".join(f.detail for f in group),
                "; ".join(f.evidence for f in group),
            )
        )
    return out


def findings(repo: Path, cfg, st, snap, *, make_runner=None) -> OBS.Report:
    """The obsolete-bug proposals of one roadmap review pass, with every note."""
    rows, notes = candidates(st, snap)
    rows, known = _open(st, rows)
    if known:
        notes.append(f"obsolete_baseline_red: {known} bug(s) already have an open proposal")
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
    report = _judged(repo, cfg, rows, make_runner or runner)
    report.notes[:0] = notes
    return report


def _judged(repo: Path, cfg, rows: list[dict[str, Any]], make_runner) -> OBS.Report:
    """The detector over ``rows``, with one proposal per fix task -- and none for a fix task
    another of its bugs still needs (that bug still fails, or could not be judged)."""
    wanted = {r["id"]: list(r["regression_tests"]) for r in rows}
    with make_runner(repo, cfg, wanted) as recheck:
        report = OBS.baseline_red(rows, recheck)
    proposed = {OBS.bug_of(f) for f in report.findings}
    held: dict[str, list[str]] = {}
    for r in rows:
        if r["id"] not in proposed:
            held.setdefault(r["target"], []).append(r["id"])
    kept = []
    for f in report.findings:
        if f.ids[0] in held:
            report.notes.append(
                f"{f.ids[0]}: not proposed: its other bug(s) {', '.join(held[f.ids[0]])} "
                "did not pass on the base"
            )
            continue
        kept.append(f)
    report.findings = _merge_shared(kept)
    return report


def _unavailable(why: str) -> OBS.Recheck:
    return OBS.Recheck("unavailable", detail=why)


def _names(failed: str, test_id: str) -> bool:
    """Does the failing node id ``failed`` belong to the named ``test_id`` (itself, one of its
    parameters, or a test in a named file)?"""
    return failed == test_id or failed.startswith((f"{test_id}[", f"{test_id}::"))


def _strs(ev: dict[str, Any], key: str) -> list[str]:
    return [str(f) for f in ev.get(key) or ()]


def _clean_pass(sha: str, where: str, ev: dict[str, Any]) -> OBS.Recheck:
    """A passing run of one id: passed only with at least one pass and nothing else counted
    (no skip, deselect, xfail or error: an empty file collects nothing and never passes)."""
    counts = counts_of(" ".join(_strs(ev, "summary")))
    other = sorted(k for k in counts if k not in _CLEAN)
    if not other and counts.get("passed", 0) >= 1:
        return OBS.Recheck("passed", commit=sha)
    why = ", ".join(f"{counts[k]} {k}" for k in other) or "no test passed"
    return _unavailable(f"{where} passed without running it to a pass: {why}")


def _verdict(test_id: str, sha: str, outcome: str, ev: dict[str, Any]) -> OBS.Recheck:
    """The outcome of ``test_id`` run ALONE: failed only when a failure (not an error alone)
    names it; a run that neither passed cleanly nor failed it is no verdict."""
    where = f"the run on {sha[:8]}"
    failing = _strs(ev, "failed_tests")
    if outcome == "passed" and not failing:
        return _clean_pass(sha, where, ev)
    errored = set(_strs(ev, "errored_tests")) - set(_strs(ev, "failed_also"))
    if outcome == "failed" and any(_names(f, test_id) for f in failing if f not in errored):
        return OBS.Recheck("failed", commit=sha)
    if any(_names(f, test_id) for f in errored):
        return _unavailable(f"{where}: it errored (setup, import or teardown), not a verdict")
    return _unavailable(f"{where} ended {outcome or 'without a verdict'} (exit {ev.get('exit')})")


@contextlib.contextmanager
def runner(
    repo: Path, cfg, wanted: Mapping[str, list[str]], *, gates=None, run=None
) -> Iterator[Recheck]:
    """A ``recheck(bug_id, test_id)`` over the base tip: each named id runs ALONE (its own
    verdict, never one read off a shared total) in one scratch checkout made for the pass.
    ``wanted`` names the bugs and ids the pass may ask about; anything else is not run."""
    gdef = (load_gates(repo, cfg) if gates is None else gates).get("unit_tests")
    base = W.default_branch(repo)
    sha = W.rev(repo, base) if base else ""
    execute = run or (lambda g, where: G.run_command_gate(g, where, cfg=cfg))
    done: dict[str, OBS.Recheck] = {}
    with contextlib.ExitStack() as stack:
        tree: list[Path | None] = []

        def checkout() -> Path | None:
            if not tree:
                made = stack.enter_context(
                    W.scratch_tree(repo, sha, detach=True, prefix="ddflow-obsolete.", quiet=True)
                )
                tree.append(made.path)
            return tree[0]

        def measure(test_id: str) -> OBS.Recheck:
            if gdef is None:
                return _unavailable("no unit_tests gate to run the test with")
            if not sha:
                return _unavailable(f"the base {base or '(none)'} does not resolve")
            where = checkout()
            if where is None:
                return _unavailable("no scratch checkout of the base could be made")
            cmd = TS.run_command(gdef.command, [test_id], where)
            if not cmd:
                return _unavailable("the unit_tests command does not run pytest")
            outcome, ev = execute(replace(gdef, command=cmd), where)
            return _verdict(test_id, sha, outcome, ev)

        def recheck(bug_id: str, test_id: str) -> OBS.Recheck:
            if test_id not in (wanted.get(bug_id) or ()):
                return _unavailable(f"{test_id} is not a named id of {bug_id}")
            if test_id not in done:
                done[test_id] = measure(test_id)
            return done[test_id]

        yield recheck
