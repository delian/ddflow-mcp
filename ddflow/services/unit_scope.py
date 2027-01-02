"""What the unit_tests gate runs for one item, and why: the answer `testscope` gives (split out of
it, r-small-files)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ..infra import worktree as W
from .testselect import Selected, changed_files


@dataclass
class Scope:
    """What the unit_tests gate runs for one item, and why: the whole suite, or only the
    tests the change reaches. ``command`` is the command to run ("" = the gate's own)."""

    scope: str  #: "selected" | "full"
    why: str
    command: str = ""
    tests: list[Selected] = field(default_factory=list)
    changed_lines: int | None = None
    cut: list[Selected] = field(default_factory=list)  #: over `max_files`, not run
    cut_at: list[str] = field(default_factory=list)  #: hubs the import walk did not pass
    max_files: int = 0
    #: "covered by ci ...": the item's ci gate already ran every test this gate would, on
    #: this very tree, so there is nothing to run (scope is then "covered").
    covered_by: str = ""
    #: The whole suite is what this would run only because the item's ci gate has not passed
    #: on this tree: the gate refuses and says to rerun ci (B9de2a7dc3e).
    needs_ci: bool = False
    #: Why the covering ci run is partial (red only where the base is): the gate it covers is, too.
    red: str = ""
    #: extra evidence keys of a covered scope (the run that covered it)
    via: dict[str, object] = field(default_factory=dict)
    #: The tests here stand in for a whole suite nobody asked for: a pass is PARTIAL, the whole
    #: suite is left to the scheduled run (`deferred_outcome.settle_unit_tests`).
    deferred: bool = False

    def evidence(self) -> dict[str, object]:
        ev: dict[str, object] = {"scope": self.scope, "scope_why": self.why}
        if self.changed_lines is not None:
            ev["changed_lines"] = self.changed_lines
        if self.covered_by:
            ev["covered_by"] = self.covered_by
        ev.update(self.via)
        if self.scope == "selected":
            ev["selected_tests"] = [{"path": t.path, "reason": t.reason} for t in self.tests]
            ev["max_files"] = self.max_files
            ev["cut_tests"] = [{"path": t.path, "reason": t.reason} for t in self.cut]
            ev["cut_at_hubs"] = self.cut_at
        return ev


def nothing_since_landing(tree: Path, base: str, landed: str) -> str:
    """Why a selected run of an item that ``landed`` can judge nothing, or "": ``tree`` adds
    nothing to ``base``, so the run would pass having tested none of the change
    (B-ci-after-landing-passes-testing-nothing). Unknown to git is not "nothing"."""
    if not landed or changed_files(tree, base) != []:
        return ""
    return (
        f"nothing of the change is tested here: it landed as {landed[:12]} and this tree adds "
        f"nothing to {base[:12]}, so a selected run has no test of it to run"
    )


def unless_nothing_left(cfg, it, tree: Path, scope: Scope) -> Scope:
    """``scope``, unless no selection can judge ``it``: it landed and its tree adds nothing to
    the base (B-ci-after-landing-passes-testing-nothing). A phase, a promotion, a project configured
    for the whole suite and a run ``covered`` by one that tested the landing keep
    theirs, and so does any run of the whole suite: it tests what landed."""
    if scope.scope == "full" and not scope.needs_ci:
        return scope
    landed = getattr(it, "merged_sha", "") or getattr(it, "reopened_merge", "")
    if not landed or scope.scope == "covered" or cfg.gates.unit_tests_scope != "selected":
        return scope
    if it.kind == "phase" or it.promote_to:
        return scope
    try:
        base = it.base or cfg.worktree.base_ref or W.default_branch(W.repo_root(tree))
    except W.GitError:
        return scope
    why = nothing_since_landing(tree, W.rev(tree, base) or base, landed)
    return Scope("nothing", f"{why}; `--force` runs the whole suite on it") if why else scope
