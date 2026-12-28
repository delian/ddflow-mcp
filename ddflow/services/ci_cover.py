"""When an item's recorded ci run stands in for its unit_tests gate (`testscope` asks): did it run on the
code this tree holds, did it run the suite at all, and did the gate not fail after it."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core.blobref import Unavailable
from ..core.bookkeeping import is_state
from ..infra import worktree as W
from . import gates as G
from . import logblobs as LB
from .testselect import Selected, fail_fast, run_command
from .unit_scope import Scope

GATE = "unit_tests"


def _known(evidence: Any, key: str, kind: type) -> Any:
    """``evidence[key]`` read back, or an empty ``kind`` when it is absent, unreadable (its blob is
    gone: `Unavailable` is a text saying so, never a value) or anything else than ``kind``."""
    got = LB.value(evidence, key)
    return got if isinstance(got, kind) and not isinstance(got, Unavailable) else kind()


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
    tested = str(_known(ev, "ci_run", dict).get("tested_sha") or "")
    if not tested or not now.endswith("+clean"):
        return False
    changed = W.git(tree, "diff", "--name-only", "--no-renames", tested, "HEAD", z=True).paths()
    return changed is not None and all(is_state(p) for p in changed)


def suite_ran(it: Any) -> bool:
    """Whether the item's whole-suite ci run shows that it ran tests: a runner's summary in its output,
    or its tests hook recorded as passed (a passing hook prints no summary, Ba630a3fd6c)."""
    ci = (getattr(it, "gates", None) or {}).get("ci")
    ev = getattr(ci, "evidence", None) or {}
    return (
        bool(_known(ev, "summary", list)) or _known(ev, "ci_scope", dict).get("suite") == "passed"
    )


def judged_whole(record: Any) -> bool:
    """Whether a recorded ci judged the whole suite: passed on the full scope, or partial there only
    because the base is red too (a red main must not block its own fix)."""
    ev = getattr(record, "evidence", None) or {}
    if _known(ev, "ci_scope", dict).get("scope") != "full":
        return False
    red = _known(ev, "baseline", dict).get("red") is True
    return record.outcome == "passed" or (record.outcome == "partial" and red)


def red_whole(it: Any, tree: Path) -> Scope | None:
    """The scope when ci ran the whole suite on this tree and failed only where the base fails: a second
    run would say the same. The gate is partial as ci is, on the measurement ci made; it is never
    passed by it. None for any other ci."""
    ci = it.gates.get("ci")
    if getattr(ci, "outcome", "") != "partial" or not judged_whole(ci):
        return None
    if not suite_ran(it) or not ran_here(it, tree):
        return None
    ev = ci.evidence or {}
    sha = str(_known(ev, "ci_scope", dict).get("sha", ""))[:12]
    return Scope(
        "covered",
        "the ci gate ran the whole suite on this tree; what failed there fails on the base too",
        covered_by=f"ci full run {sha}",
        via={k: LB.value(ev, k) for k in ("baseline", "failed_tests", "summary") if k in ev},
        red=ci.reason or "baseline-red",
    )


def _unsettled(it: Any) -> Any:
    """The gate's last failure with no pass after it, or None: a run that could not finish, a skip and a
    partial one do not say that what failed passes now."""
    runs = [r for r in getattr(it, "gate_history", None) or () if r.gate == GATE]
    now = (getattr(it, "gates", None) or {}).get(GATE)
    for run in reversed([*runs, *([now] if now is not None else [])]):
        if run.outcome == "failed":
            return run
        if run.outcome == "passed":
            return None
    return None


def _failed_ids(evidence: dict[str, Any], command: str, tree: Path) -> list[str]:
    """The failing tests a run recorded; none when it stopped at the first ones or left some out, or
    the list cannot be read."""
    more = LB.value(evidence, "failed_tests_more")
    ran = _known(evidence, "command", str) or command
    return (
        []
        if more or fail_fast(ran, root=tree)
        else [str(t) for t in _known(evidence, "failed_tests", list)]
    )


def _newer_failure(scope: Scope, it: Any) -> tuple[str, Any]:
    """The run ``scope`` rests on -- covered by it, or the tests it left out (``via["rests_on"]``) -- and
    this gate's failure after it (None: there is none)."""
    # a scope double that predates these fields rests on no run
    via = getattr(scope, "via", None) or {}
    rests_on = getattr(scope, "covered_by", "") or str(via.get("rests_on") or "")
    unit = _unsettled(it) if rests_on else None
    if unit is None:
        return rests_on, None
    ci = it.gates.get("ci") if rests_on.startswith("ci ") else None
    ran = str(via.get("covering_at") or (ci.at if ci is not None else ""))
    # by no run (a change that alters no code), or by a newer one
    return rests_on, unit if ran and unit.at > ran else None


def failed_since(scope: Scope, it: Any, command: str, tree: Path) -> Scope:
    """``scope``, unless the run it rests on is older than a failure of this gate: a failure is not settled
    by what ran before it (Becacc5e96b). Its tests run again beside the scope's own; when they cannot
    be named, or the command cannot be narrowed to them, a new ci has to say."""
    rests_on, unit = _newer_failure(scope, it)
    if unit is None:
        return scope
    ids = _failed_ids(unit.evidence or {}, command, tree)
    why = f"this gate failed after the run that would cover it ({rests_on})"
    held = {t.path for t in scope.tests}
    again = [t for t in ids if t not in held and t.split("::")[0] not in held]
    tests = [*scope.tests, *(Selected(t, "failed in the last run of this gate") for t in again)]
    cmd = run_command(command, [t.path for t in tests], tree) if ids else ""
    if not cmd:
        said = "the command takes no test ids" if ids else "its failing tests are not all on record"
        return Scope(
            "full", f"{why}, and {said}: rerun ci", changed_lines=scope.changed_lines, needs_ci=True
        )
    beside = f", beside {scope.why}" if scope.tests else ""
    return Scope(
        "selected",
        f"{why}: its {len(ids)} failing test(s) run again{beside}",
        command=cmd,
        tests=tests,
        changed_lines=scope.changed_lines,
    )
