"""The unit_tests gate's scope (D-gate-economy 1, D-test-economy-r2): the whole suite, or
only the tests the change reaches (`testselect`), and why."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path

from ..core.bookkeeping import STATE_EXCLUDE, is_state
from ..infra import git as GIT
from ..infra import worktree as W
from . import covering_run as COV
from . import gates as G
from . import logblobs as LB
from .completion import changed_paths
from .docsonly import diff_is_trivial, tests_reading, trivial_kind, unit_tests_runs
from .gates.deferred_outcome import awaits_deferred_run
from .gates.defs import GateDef
from .gates.suite_shape import _runs_whole_suite
from .pipeline_diff import effective_pipeline
from .testselect import Selected, run_command, select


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


def changed_lines(tree: Path, base: str) -> int | None:
    """Added plus removed lines since ``base``'s merge-base: committed, uncommitted and
    untracked, ddflow's own `.ddflow/` bookkeeping excluded. None when git cannot say."""
    mb = W.git(tree, "merge-base", base, "HEAD")
    if mb.code != 0:
        return None
    num = W.git(tree, "diff", "--numstat", "--no-renames", mb.out, "--", ".", *STATE_EXCLUDE)
    if num.code != 0:
        return None
    n = 0
    for row in num.out.splitlines():
        added, removed = [*row.split("\t", 2), "", ""][:2]
        n += int(added) if added.isdigit() else 0
        n += int(removed) if removed.isdigit() else 0
    for p in GIT.files(tree, "untracked") or ():
        if is_state(p):
            continue
        try:
            n += len((tree / p).read_bytes().splitlines())
        except OSError:
            continue
    return n


def _reads_on(cfg) -> bool:
    """`[gates].unit_tests_reads_index` is on; a config double that predates the knob reads as off."""
    try:
        return cfg.gates.unit_tests_reads_index == "on"
    except AttributeError:
        return False


def limits(cfg) -> dict[str, int | bool]:
    """`select`'s bounds from the project's `[gates]` knobs."""
    return {
        "max_files": cfg.gates.unit_tests_max_files,
        "hub_importers": cfg.gates.unit_tests_hub_importers,
        "max_hops": cfg.gates.unit_tests_max_hops,
        "name_max_tests": cfg.gates.unit_tests_name_max_tests,
        "reads": _reads_on(cfg),
    }


def awaits_run(cfg, it) -> bool:
    """Whether the item's ci is a deferred partial and the deferral is on: its whole suite is
    left to the scheduled run (`services.deferred`)."""
    return awaits_deferred_run(it) and cfg.ci.full_suite_interval_s > 0


def unit_tests_scope(cfg, st, it, command: str, tree: Path) -> Scope:
    """The unit_tests scope of ``it``. A whole suite is started only when the project's
    configuration (`[gates].unit_tests_scope = "full"`, `[ci].full_suite_interval_s = 0`, a phase
    or a promotion) or the caller (``--force``, `api.gates._run`) asks for it. One that is only a
    fallback -- whatever the ci gate said, a FAILED one included -- is left to the scheduled run:
    the tests the change reaches run now and the gate is partial
    (B-unit-tests-gate-defaults-to-whole-suite)."""
    scope = _unit_tests_scope(cfg, st, it, command, tree)
    # reached tests past the budget (a scope double that predates the check holds none)
    over = scope.scope == "selected" and bool(getattr(scope, "cut", None))
    if (
        (scope.scope == "full" or over)
        and cfg.gates.unit_tests_scope == "selected"
        and it.kind != "phase"
        and not it.promote_to
        and awaits_run(cfg, it)
        and _ci_partial_here(it, tree)
    ):
        why = scope.why
        if over:
            n, cut = len(scope.tests), len(scope.cut)
            why = f"{n + cut} test file(s) reached, {n} within the budget, {cut} cut"
        return Scope(
            "deferred",
            f"{why}: the whole suite is left to the scheduled run "
            "([ci].full_suite_interval_s), as the ci gate left it",
            changed_lines=scope.changed_lines,
        )
    if ((scope.scope == "full" and not scope.needs_ci) or over) and _unasked(cfg, it, command):
        return _named_only(cfg, st, it, command, tree, scope)
    return _with_the_cut(scope, command, tree) if over else scope


def _unasked(cfg, it, command: str) -> bool:
    """Whether nobody asked for the whole suite ``command`` starts, and a scheduled run is there
    to owe it to. A command that starts no suite (`true`, one that names its test files, a
    `ddflow ci run`, which has a scope of its own) has nothing to leave."""
    try:
        scheduled = cfg.ci.full_suite_interval_s > 0
    except AttributeError:  # a config double with no `[ci]`
        return False
    return (
        scheduled
        and cfg.gates.unit_tests_scope == "selected"
        and it.kind != "phase"
        and not it.promote_to
        and _runs_whole_suite(GateDef(id="unit_tests", command=command))
    )


def _named_only(cfg, st, it, command: str, tree: Path, scope: Scope) -> Scope:
    """``scope``'s whole suite replaced by the tests ddflow can name: what the change reaches
    within the budget and the item's regression tests. ``deferred``: a pass of them is partial. With
    none to name, or a command that cannot be narrowed to them, nothing runs."""
    left = (
        "the whole suite is left to the scheduled run ([ci].full_suite_interval_s); to run it "
        'here, ask for it: [gates].unit_tests_scope = "full"'
    )
    if scope.scope == "selected":  # a selection over the budget: its cut tests await the run
        return replace(scope, why=f"{scope.why}; {left}", deferred=True)
    try:
        base = it.base or cfg.worktree.base_ref or W.default_branch(W.repo_root(tree))
        sel = select(tree, base, **limits(cfg))
    except W.GitError:  # no base to compare with: only the regression tests can be named
        sel = None
    near, over = (sel.tests, sel.cut) if sel is not None else ([], [])
    extra, wanted = _regression_beside(st, it, {t.path for t in near}, {t.path for t in over})
    tests = [*near, *(Selected(t, "a regression test of the bug it fixes") for t in extra)]
    cmd = run_command(command, [t.path for t in tests], tree) if tests else ""
    if not cmd:
        none = "no test to run in its place" if not tests else "the command cannot be narrowed"
        return Scope("deferred", f"{scope.why}; {none}: {left}", changed_lines=scope.changed_lines)
    return Scope(
        "selected",
        f"{scope.why}; {len(tests)} test(s) its change reaches run now, {left}",
        command=cmd,
        tests=tests,
        changed_lines=scope.changed_lines,
        cut=[t for t in over if t.path not in wanted],
        cut_at=sel.cut_at if sel is not None else [],
        max_files=cfg.gates.unit_tests_max_files,
        deferred=True,
    )


def _with_the_cut(scope: Scope, command: str, tree: Path) -> Scope:
    """A selection over the budget with no later run owed its cut tests runs them too: a pass
    that left reached tests out would say more than was run (B8f8795491f)."""
    tests = [*scope.tests, *scope.cut]
    cmd = run_command(command, [t.path for t in tests], tree)
    if not cmd:
        return Scope(
            "full", "the unit_tests command cannot narrow its tests safely",
            changed_lines=scope.changed_lines,
        )  # fmt: skip
    return replace(
        scope,
        why=f"{scope.why}; the {len(scope.cut)} past the budget run too (no later run is owed them)",
        command=cmd, tests=tests, cut=[],
    )  # fmt: skip


def _unit_tests_scope(cfg, st, it, command: str, tree: Path) -> Scope:
    """Whether the unit_tests gate runs the selection or the whole suite for item ``it``.

    The selection (D-gate-economy 1) is for a BUG FIX (the task fixes a bug) or a SMALL
    task (fewer changed lines than `[gates].unit_tests_small_lines`), and only once the
    whole suite has PASSED on this very tree: the item's `ci` gate is recorded `passed`
    on the clean commit this tree holds now (ci runs the whole suite on the committed HEAD
    merged with the base). A ci recorded over uncommitted edits, skipped, unavailable,
    failed, run on another commit, or with no tree measured proves nothing about this tree, so the gate runs the whole suite (roborev on
    7da06042: a selection resting on a ci that never passed let a fix merge with the whole
    suite never run). Everything else -- a phase, a promotion, a larger task, a project
    with `[gates].unit_tests_scope = "full"` -- runs the whole suite, and so does a
    selection that cannot be made: no base, git cannot say what changed, no test reaches
    the change (running nothing would pass vacuously), or the command does not run
    pytest -- except that after a ci gate whose SELECTED run passed on this tree, a cut test list
    or a selector that wants the whole suite is covered by that run (B9ec96cb844). Each answer says why. The base is the item's, else the configured base ref,
    else the default branch."""
    if cover := COV.covering_run(cfg, st, it, command, tree):  # a merged item (B9e3ecdb39e)
        return Scope("covered", cover.why(), covered_by=cover.covered_by(), via=cover.evidence())
    if cfg.gates.unit_tests_scope != "selected":
        return Scope("full", f'[gates].unit_tests_scope = "{cfg.gates.unit_tests_scope}"')
    if it.kind == "phase" or it.promote_to:
        what = "phase" if it.kind == "phase" else "promotion"
        return Scope("full", f"a {what} runs the whole suite")
    failed_sel = _ci_failed_selected(it)
    # measured baseline-red, or a partial whole-suite ci that ran on this very tree (a red
    # main): the gate runs its own selection, it does not wait for a ci that cannot pass
    red = _ci_baseline_red(it, tree) or _ci_partial_here(it, tree)
    why, excused = _ci_excused(cfg, it, tree, failed_sel, red)
    if why:
        return Scope("full", why, needs_ci="ci" in _pipeline(cfg, it, tree))
    try:
        base = it.base or cfg.worktree.base_ref or W.default_branch(W.repo_root(tree))
    except W.GitError:
        return Scope("full", "no base to compare the change with")
    lines = changed_lines(tree, base)
    ci = it.gates.get("ci")
    if (
        not failed_sel
        and not red
        and (ran := LB.full((ci.evidence or {}) if ci else {}).get("ci_scope"))
        and not _passed_over_a_cut(ran)
    ):
        return _after_ci(cfg, st, it, command, tree, base, lines, ran)
    if _trivial_kind(cfg, it, tree) in ("docs", "comment"):
        return _inert(cfg, st, it, command, tree, lines)
    trivial = excused or _is_trivial(cfg, it, tree)
    kind = _selectable(cfg, it, lines, trivial=trivial)
    if kind.startswith("not "):
        return Scope("full", kind, changed_lines=lines)
    return _selected(
        cfg,
        st,
        it,
        command,
        tree,
        base,
        kind,
        lines,
        ci_note=_ci_note(failed_sel, red, excused),
    )


def _ci_excused(cfg, it, tree: Path, failed_sel: bool, red: bool) -> tuple[str, bool]:
    """("", excused) when no whole-suite obligation blocks the checks below — ``excused``
    True when a therefore-skipped ci is why (a trivial change excuses ci), else the
    whole-suite reason ``why`` ("" = the item's ci gate passed on this tree). A
    baseline-red or selected-failed ci keeps this gate's own selection, never a
    whole-suite obligation, so it returns ("", False).

    A trivial change excuses the whole-suite ci gate (TRIVIAL_EXCUSED_GATES): it has no
    ci outcome to require, and its pipeline holds no ci gate, which `_ci_not_passed_here`
    reads as "the whole suite has not passed on this tree" and runs the whole suite. That
    short-circuit must NOT fire for a trivial change (Bfcb327570c): it owes the SCOPED
    tests, and the ci note says excused, not "passed" or "failed"."""
    if failed_sel or red:
        return "", False
    why = _ci_not_passed_here(cfg, it, tree)
    if not why:
        return "", False
    trivial = _is_trivial(cfg, it, tree)
    return ("", trivial) if trivial else (why, False)


def _pipeline(cfg, it, tree: Path) -> list[str]:
    """The item's pipeline by its ACTUAL diff (B4da2fc502b); the declared one when the
    primary checkout cannot be found."""
    try:
        return effective_pipeline(W.repo_root(tree), cfg, it)
    except W.GitError:
        return G.pipeline_for(it, cfg)


def _ci_baseline_red(it, tree: Path | None = None) -> bool:
    """Whether the item's ci gate is PARTIAL because its failing tests were measured failing on
    the base too (D-baseline-red-auto-accept): that is no reason to refuse to start this gate."""
    ci = it.gates.get("ci")
    base = LB.full(ci.evidence or {}).get("baseline") if ci is not None else None
    if not (
        ci is not None
        and ci.outcome == "partial"
        and isinstance(base, dict)
        and base.get("red") is True
    ):
        return False
    # measured on THIS tree: a baseline-red ci of another commit proves nothing about this one
    ran = G.normal_fingerprint((ci.evidence or {}).get("tree_sha", ""))
    return tree is None or (bool(ran) and ran == G.normal_fingerprint(G.tree_identity(tree)))


def _ci_partial_here(it, tree: Path | None) -> bool:
    """Whether the item's ci gate ended PARTIAL on exactly the commit ``tree`` holds now, clean
    (B-unit-tests-refuses-on-partial-ci-red-main): the whole suite already ran here and a red
    main keeps it from passing, so rerunning ci proves nothing new. The gate runs its own
    selection; ci stays partial and still decides whether the item may complete."""
    ci = it.gates.get("ci")
    if tree is None or ci is None or ci.outcome != "partial":
        return False
    ran = G.normal_fingerprint((ci.evidence or {}).get("tree_sha", ""))
    return (
        bool(ran) and ran.endswith("+clean") and ran == G.normal_fingerprint(G.tree_identity(tree))
    )


def _ci_failed_selected(it) -> bool:
    """Whether the item's ci gate FAILED on a selected run: the failure is a verdict on the
    tests its change reaches, so this gate runs its own selection and does not widen it to the
    whole suite behind the failure (a second full run for a red selected one). The item still
    cannot complete: its ci gate stays failed."""
    ci = it.gates.get("ci")
    if ci is None or ci.outcome != "failed":
        return False
    return (LB.full(ci.evidence or {}).get("ci_scope") or {}).get("scope") == "selected"


def _ci_not_passed_here(cfg, it, tree: Path) -> str:
    """ "" when the item's ci gate PASSED on exactly the commit ``tree`` holds now, clean;
    else why not. `ddflow ci run` tests the committed HEAD merged with the base, never
    uncommitted edits, so a pass counts only when the tree was clean when ci ran and is
    the same clean commit now (roborev on 5ddf11f7: comparing the dirty source let a pass
    on an older commit vouch for edits it never ran)."""
    ci = it.gates.get("ci")
    if ci is None or ci.outcome != "passed":
        state = "has no outcome" if ci is None else f"is {ci.outcome}"
        if "ci" not in _pipeline(cfg, it, tree):
            return "no ci gate in this item's pipeline runs the whole suite, so this gate runs it"
        return (
            f"the ci gate {state}: the whole suite has not passed on this tree, so this gate will "
            f"not start it (rerun ci with `ddflow gate run {it.id} ci`, which measures whether red "
            "tests fail on the base too -- `ddflow ci run` does not, and neither does while a "
            "lint/build check fails, so fix that first; a baseline-red ci is then partial and a "
            "bug fix or small task runs the selection)"
        )
    ran = G.normal_fingerprint((ci.evidence or {}).get("tree_sha", ""))
    if not ran:
        return (
            "the ci gate's pass carries no measured tree, so which tree it passed on cannot "
            "be told: rerun ci"
        )
    if not ran.endswith("+clean"):
        return (
            "the ci gate passed on a tree with uncommitted changes, and ci tests only the "
            "committed HEAD: commit, then rerun ci"
        )
    if ran != G.normal_fingerprint(G.tree_identity(tree)):
        return "the tree changed since the ci gate passed (another commit, or uncommitted edits): rerun ci"
    return ""


def _trivial_kind(cfg, it, tree: Path) -> str:
    """`docsonly.trivial_kind` of ``it``'s actual diff ("" when it may change behavior)."""
    try:
        repo = W.repo_root(tree)
        paths = changed_paths(repo, it)
    except W.GitError:
        return ""
    if not diff_is_trivial(it, cfg, repo, paths):  # also fails closed on uncommitted work
        return ""
    return trivial_kind(it, cfg, repo, paths)


def _inert(cfg, st, it, command: str, tree: Path, lines: int | None) -> Scope:
    """The scope of a change that alters no behavior (documents, comments, formatting): only the
    tests that READ a changed file, the test files it edits and the item's regression tests run.
    With none, nothing runs and the gate is covered by the no-behavior-change check, never the
    whole suite (DX-docs-comment-only-skip-by-default)."""
    kind = "a no-behavior-change edit (documents, comments or formatting)"
    repo = W.repo_root(tree)
    picked, cut = tests_reading(cfg, tree, changed_paths(repo, it) or [])
    tests = [Selected(t, why) for t, why in sorted(picked.items())]
    seen = {t.path for t in tests}
    extra, wanted = _regression_beside(st, it, seen, set(cut))
    tests += [Selected(t, "a regression test of the bug it fixes") for t in extra]
    cut = {t: why for t, why in cut.items() if t not in wanted}  # those run: not left out
    if not tests and not cut:
        return Scope(
            "covered",
            f"{kind}: no test reads a changed file, so no test runs",
            changed_lines=lines,
            covered_by="the no-behavior-change check (the diff alters no code)",
        )
    if cut and not picked:  # readers exist, but every one was cut at the fan-out budget
        return Scope(
            "full",
            f"{kind}, but all {len(cut)} test(s) that read it are over the "
            f"{cfg.gates.unit_tests_max_files}-file budget",
            changed_lines=lines,
        )
    if not all(unit_tests_runs(cfg, tree, t.path, command) for t in tests):
        return Scope(
            "full",
            f"{kind}, but the unit_tests command cannot be narrowed to a test to run (no pytest "
            "test file, or another runner), so the project's own run covers it",
            changed_lines=lines,
        )
    cmd = run_command(command, [t.path for t in tests], tree)
    if not cmd:
        return Scope(
            "full", f"{kind}, but the unit_tests command does not run pytest", changed_lines=lines
        )
    return Scope(
        "selected",
        f"{kind}: {len(tests)} test(s) that read the changed files or guard the item's bug",
        command=cmd,
        tests=tests,
        changed_lines=lines,
        cut=[Selected(t, w) for t, w in sorted(cut.items())],
        max_files=cfg.gates.unit_tests_max_files,
    )


def _is_trivial(cfg, it, tree: Path) -> bool:
    """Whether ``it``'s actual diff is trivial (format-only/docs/comment; Bbd88c54354): such
    a change runs the SCOPED tests, never the whole suite, because it changes no behavior.
    ``diff_is_trivial`` fails closed on untracked files and dirty tracked files the committed
    path list cannot name (rubber_duck)."""
    try:
        repo = W.repo_root(tree)
    except W.GitError:
        return False
    return diff_is_trivial(it, cfg, repo, changed_paths(repo, it))


def _selectable(cfg, it, lines: int | None, *, trivial: bool = False) -> str:
    """Why ``it`` may run the selection ("a bug fix (...)", "a small task (...)", "a trivial
    change (...)"), or, starting "not ", why it may not."""
    small = cfg.gates.unit_tests_small_lines
    if it.fixes:
        return f"a bug fix ({', '.join(it.fixes)})"
    if trivial:
        return "a trivial change (format-only/docs/comment; no behavior change)"
    if lines is not None and small > 0 and lines < small:
        return f"a small task ({lines} changed lines < [gates].unit_tests_small_lines = {small})"
    size = "its size is unknown" if lines is None else f"{lines} changed lines"
    return f"not a bug fix, and {size} (small is under {small})"


def _ci_note(ci_failed: bool = False, ci_red: bool = False, ci_excused: bool = False) -> str:
    """The ci gate's suffix on the selection's ``scope_why``, from its measured state: a
    trivial change's ci is excused, a selected-failed ci does not widen this gate to the
    whole suite, a baseline-red one runs its own selection, else the whole suite passed."""
    if ci_excused:
        return "; the ci gate is excused for a trivial change (no whole-suite run)"
    if ci_failed:
        return (
            "; the ci gate failed on its selected scope (it must pass before the item "
            "completes), so this gate does not widen it to the whole suite"
        )
    if ci_red:
        return "; the ci gate is partial, baseline-red only, so this gate runs its own selection"
    return "; the ci gate passed the whole suite on this tree"


def _selected(
    cfg, st, it, command: str, tree: Path, base: str, kind: str, lines: int | None,
    ci_note: str = "",
) -> Scope:  # fmt: skip
    """The selection for a selectable item, or the whole suite when none can be made."""
    sel = select(tree, base, **limits(cfg))
    if sel is None:
        return Scope(
            "full", f"{kind}, but git could not say what changed since {base}", changed_lines=lines
        )
    if sel.full:
        return Scope(
            "full",
            f"{kind}, but {sel.full}: only the whole suite keeps recall",
            changed_lines=lines,
        )
    picked = {s.path for s in sel.tests}
    # Only what pytest runs: a `scripts/check.sh` regression check is run by no command
    # built here, and listing it would claim a test that never ran.
    regression, wanted = _regression_beside(st, it, picked, {t.path for t in sel.cut})
    tests = [
        *sel.tests,
        *(Selected(t, "a regression test of the bug it fixes") for t in regression),
    ]
    if not tests:
        return Scope("full", f"{kind}, but no test reaches its change", changed_lines=lines)
    # a regression test the budget cut runs here all the same: it is not left out
    cut = [t for t in sel.cut if t.path not in wanted]
    cmd = run_command(command, [t.path for t in tests], tree)
    if not cmd:
        return Scope(
            "full",
            f"{kind}, but the unit_tests command cannot narrow its tests safely",
            changed_lines=lines,
        )
    return Scope(
        "selected",
        f"{kind}: {len(tests)} test(s) its change reaches"
        + (
            f" ({len(cut)} more cut at the {cfg.gates.unit_tests_max_files}-file budget)"
            if cut
            else ""
        )
        + ci_note,
        command=cmd,
        tests=tests,
        changed_lines=lines,
        cut=cut,
        cut_at=sel.cut_at,
        max_files=cfg.gates.unit_tests_max_files,
    )


def _passed_over_a_cut(ran: dict) -> bool:
    """A passed selected ci record that says it cut reached tests (one from before B8f8795491f:
    such a pass is partial now) is no evidence for this gate: it makes its own selection, which
    runs or awaits every reached test, rather than guess which of them that run left out."""
    return ran.get("scope") == "selected" and int(ran.get("cut") or 0) > 0


def _pytest_summary(it) -> list[str]:
    """The pytest summary the item's ci gate recorded ([] when no pytest ran, e.g. a "full"
    ci whose pre-commit range held no file the `tests` hook reaches)."""
    gates = getattr(it, "gates", None) or {}
    ci = gates.get("ci") if isinstance(gates, dict) else None
    evidence = getattr(ci, "evidence", None) if ci is not None else None
    return list((evidence or {}).get("summary") or ())


def _after_ci(cfg, st, it, command: str, tree: Path, base: str, lines, ran: dict) -> Scope:
    """The scope when the item's ci gate passed HERE and recorded which tests it took
    (D-test-economy-r2): nothing when ci's scope is this gate's or wider, else only the
    difference -- the tests this gate's selection holds that ci did not run."""
    sha = str(ran.get("sha", ""))[:12]
    if ran.get("scope") == "full":
        if not _pytest_summary(it):
            # A "full" ci whose pre-commit range held no file the `tests` hook reaches ran no
            # pytest at all (only the lint/scan hooks), so it covers nothing: the whole suite
            # must run HERE (B847e0494de).
            return Scope(
                "full",
                "the ci gate recorded a full scope but no pytest summary: the test hook never "
                "ran, so no whole-suite run covers this tree",
                changed_lines=lines,
            )
        return Scope(
            "covered", "the ci gate ran the whole suite on this tree", changed_lines=lines,
            covered_by=f"ci full run {sha}",
        )  # fmt: skip
    covered = f"ci selected run {sha}"
    sel = select(tree, base, **limits(cfg))
    done = set(ran.get("tests") or ())  # a cut list (`selected` > len) names fewer than ran
    done |= set(ran.get("always_tests") or ())  # the always-run guards ran as well
    done |= set(ran.get("guarded_tests") or ())  # so did a whole-tree check's, over the budget
    if sel is None or sel.full:
        # ci passed its selected run on this very tree: that run is the evidence, and the
        # whole suite is never started from here (B9ec96cb844, D-agent-test-etiquette). The
        # item's own regression tests are the one thing still checked: they run unless ci took
        # them.
        why = "git could not say what changed" if sel is None else sel.full
        rest = _not_run([], _regression(st, it), done)
        if not rest:
            return Scope(
                "covered", f"{why}; the ci gate's selected run passed on this tree and is the evidence",
                changed_lines=lines, covered_by=covered,
            )  # fmt: skip
    else:
        # A cut test list is no reason to start the whole suite: the tests it does not name
        # run here, which is still the selection. So do the tests ci cut at the budget: covered
        # means every reached test ran (B8f8795491f).
        wanted = _regression_beside(st, it, set(), {t.path for t in sel.cut})[1]
        rest = _not_run([*sel.tests, *sel.cut], wanted, done)
    if not rest:
        return Scope(
            "covered", f"every test this change reaches ran in the ci gate ({len(done)} files)",
            changed_lines=lines, covered_by=covered,
        )  # fmt: skip
    cmd = run_command(command, [t.path for t in rest], tree)
    if not cmd:  # tests ci did not run, and no way to run just them: the gate's own command
        return Scope(
            "full", "the unit_tests command cannot narrow its tests safely", changed_lines=lines
        )
    return Scope(
        "selected", f"{len(rest)} test(s) the ci selected run {sha} did not take",
        command=cmd, tests=rest, changed_lines=lines, cut_at=sel.cut_at if sel else [],
        max_files=cfg.gates.unit_tests_max_files,
    )  # fmt: skip


def _regression_beside(st, it, picked: set[str], cut: set[str]) -> tuple[list[str], set[str]]:
    """The item's regression tests to run beside the ``picked`` ones, and all of them as they
    run. One in a file the budget ``cut`` runs as that whole file: the change reaches the file,
    so a single node of it would leave its other tests neither run nor cut; the caller takes
    what runs out of its cut."""
    wanted = {f if (f := r.split("::")[0]) in cut else r for r in _regression(st, it)}
    return sorted(wanted - picked), wanted


def _regression(st, it) -> set[str]:
    """What pytest runs of the regression tests of the bugs ``it`` fixes."""
    return {
        t
        for b in it.fixes
        if (bug := st.bugs.get(b)) is not None
        for t in bug.regression_tests
        if t.endswith(".py") or "::" in t
    }


def _not_run(tests: list[Selected], regression: set[str], done: set[str]) -> list[Selected]:
    """The selected tests and regression tests that are not in ``done``."""
    rest = [t for t in tests if t.path not in done]
    seen = {t.path for t in rest}
    extra = sorted(regression - done - seen)
    return [*rest, *(Selected(t, "a regression test of the bug it fixes") for t in extra)]
