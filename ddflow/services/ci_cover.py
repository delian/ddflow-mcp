"""When an item's recorded ci run stands in for its unit_tests gate (`testscope` asks): did it run on the
code this tree holds, did it run the suite at all, and did the gate not fail after it."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core.bookkeeping import is_state
from ..infra import worktree as W
from . import gates as G
from . import logblobs as LB
from .testselect import Selected, run_command
from .unit_scope import Scope

GATE = "unit_tests"


def ran_here(it: Any, tree: Path, *, clean: bool = True) -> bool:
    """Whether the item's ci ran on exactly the code ``tree`` holds now, clean: on this very commit, or
    on the merge of an earlier one with the base whose code this commit has since taken over (ddflow's
    own `.ddflow/` files apart). A commit that is gone, or a git that cannot say, is no. ``clean``
    False accepts the very same uncommitted edits, too."""
    ci = it.gates.get("ci")
    ev = (ci.evidence or {}) if ci is not None else {}
    ran, now = (
        G.normal_fingerprint(ev.get("tree_sha", "")),
        G.normal_fingerprint(G.tree_identity(tree)),
    )
    if ran and ran == now and not clean:
        return True
    if not ran.endswith("+clean"):
        return False
    if ran == now:
        return True
    tested = str((LB.value(ev, "ci_run") or {}).get("tested_sha") or "")
    if not tested or not now.endswith("+clean"):
        return False
    changed = W.git(tree, "diff", "--name-only", "--no-renames", tested, "HEAD", z=True).paths()
    return changed is not None and all(is_state(p) for p in changed)


def suite_ran(it: Any) -> bool:
    """Whether the item's whole-suite ci run shows that it ran tests: a runner's summary in its output,
    or its tests hook recorded as passed (a passing hook prints no summary, Ba630a3fd6c)."""
    ci = (getattr(it, "gates", None) or {}).get("ci")
    ev = LB.full(getattr(ci, "evidence", None) or {})
    return bool(ev.get("summary")) or (ev.get("ci_scope") or {}).get("suite") == "passed"


def _unsettled(it: Any) -> Any:
    """The gate's last failure that no later run has answered, or None. A run that could not finish
    (`unavailable`) answers nothing, so the failure before it stands."""
    runs = [r for r in getattr(it, "gate_history", None) or () if r.gate == GATE]
    now = (getattr(it, "gates", None) or {}).get(GATE)
    for run in reversed([*runs, *([now] if now is not None else [])]):
        if run.outcome == "failed":
            return run
        if run.outcome in ("passed", "partial", "skipped"):
            return None
    return None


def failed_since(scope: Scope, it: Any, command: str, tree: Path) -> Scope:
    """``scope``, unless it is covered by a run that is older than a failure of this gate: a failure is not
    settled by what ran before it (Becacc5e96b). Its tests run again; when they cannot be named, or
    the command cannot be narrowed to them, a new ci has to say."""
    unit = _unsettled(it) if scope.scope == "covered" else None
    if unit is None:
        return scope
    ci = it.gates.get("ci") if scope.covered_by.startswith("ci ") else None
    ran = str(scope.via.get("covering_at") or (ci.at if ci is not None else ""))
    if not ran or unit.at <= ran:  # by no run (a change that alters no code), or by a newer one
        return scope
    ev = LB.full(unit.evidence or {})
    # a list that says it left some out names no whole failure
    ids = [] if ev.get("failed_tests_more") else [str(t) for t in ev.get("failed_tests") or ()]
    why = f"this gate failed after the run that would cover it ({scope.covered_by})"
    cmd = run_command(command, ids, tree) if ids else ""
    if not cmd:
        said = (
            "its failing tests are not all on record"
            if not ids
            else "the command takes no test ids"
        )
        return Scope(
            "full", f"{why}, and {said}: rerun ci", changed_lines=scope.changed_lines, needs_ci=True
        )
    return Scope(
        "selected",
        f"{why}: its {len(ids)} failing test(s) run again",
        command=cmd,
        tests=[Selected(t, "failed in the last run of this gate") for t in ids],
        changed_lines=scope.changed_lines,
    )
