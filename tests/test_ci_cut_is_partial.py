"""B8f8795491f: a selected run that cut reached tests at the budget is never `passed`.

A ci run reached 650 test files, ran the nearest 100 (`[gates].unit_tests_max_files`), cut 550 and
was recorded `passed`; unit_tests was then recorded passed as "covered: every test this change
reaches ran in the ci gate". Five of the cut tests failed on that change and main went red.

What holds now:

* ci: a pass of a run that cut reached tests is `partial`, awaiting the scheduled whole-suite run
  (the deferral of D-deferred-full-suite-2026-12-01), and says how many test files were reached,
  run and cut. With the deferral off there is no later run to owe them to: the whole suite runs.
* unit_tests: `covered` only when every reached test ran. After a ci that passed over a cut it
  runs the cut tests; its own selection over the budget is left to the scheduled run when ci left
  it there, and otherwise runs the tests past the budget too.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from conftest import run_cli
from helpers import git as _git
from test_ci_selected_scope import _branch, _calls, _write, project, stubs  # noqa: F401 - fixtures

from ddflow.api import cirun as A
from ddflow.config import Config
from ddflow.services import ci as CI
from ddflow.services import testscope as TSC
from ddflow.services.gates import deferred_outcome as DO
from ddflow.services.testselect import Selected, Selection

BOTH = {"pkg/mod.py": "A = 2\n", "pkg/other.py": "B = 2\n"}  # reaches two test files


def _config(repo: Path, text: str) -> None:
    if "[gate.unit_tests]" not in text:  # what the scheduled run runs: else nothing is left to it
        text += '\n[gate.unit_tests]\ncommand = "pytest -q tests"\n'
    (repo / ".ddflow" / "config.toml").write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "cfg")


# ---- the ci run ---------------------------------------------------------------------------------


def test_a_ci_run_that_cut_reached_tests_is_a_deferred_partial_never_passed(project, stubs):  # noqa: F811
    _config(project, "[gates]\nunit_tests_max_files = 1\n")
    _branch(project, BOTH)
    res = CI.run(project, Config.load(project), base="main", for_item=True)
    assert res.ok, res.reason  # the tests it ran did pass
    scope = res.scope
    assert (scope["reached"], scope["selected"], scope["cut"]) == (2, 1, 1)
    assert scope["deferred"] is True and len(scope["cut_tests"]) == 1
    outcome, reason = DO.settle_deferred("passed", scope)
    assert outcome == "partial"
    assert "2 test file(s) reached, 1 run, 1 cut" in reason and "unit_tests_max_files" in reason


@pytest.mark.parametrize("knob", ["always_tests", "tree_guards", "both"])
def test_a_test_over_the_budget_that_another_stage_runs_anyway_is_not_cut(project, stubs, knob):  # noqa: F811
    files = '["tests/test_mod.py", "tests/test_other.py"]'
    knobs = ["always_tests", "tree_guards"] if knob == "both" else [knob]
    guards = "[ci]\n" + "".join(f"{k} = {files}\n" for k in knobs)
    for off in ("", "full_suite_interval_s = 0\n"):  # with and without a scheduled run
        _config(project, "[gates]\nunit_tests_max_files = 1\n\n" + guards + off)
        if not off:
            _branch(project, BOTH)
        res = CI.run(project, Config.load(project), base="main", for_item=True)
        scope = res.scope
        assert scope["scope"] == "selected" and "deferred" not in scope, scope
        assert (scope["reached"], scope["selected"], scope["cut"]) == (2, 1, 0)
        # which stage took the one over the budget: unit_tests reads both lists as run
        took = scope["always_tests"] if knob == "always_tests" else scope["guarded_tests"]
        assert took == ["tests/test_other.py"], scope  # in both: the stage that keeps it
        assert DO.settle_deferred("passed", scope) == ("passed", "")
    ran = " ".join(_calls(stubs, "pytest"))
    assert "tests/test_mod.py" in ran and "tests/test_other.py" in ran  # both stages ran


def test_a_failed_cut_run_stays_failed_and_a_run_without_a_cut_stays_passed(project, stubs):  # noqa: F811
    _config(project, "[gates]\nunit_tests_max_files = 1\n")
    _branch(project, {"pkg/mod.py": "A = 2\n"})  # one test reached: within the budget
    scope = CI.run(project, Config.load(project), base="main", for_item=True).scope
    assert (scope["reached"], scope["selected"], scope["cut"]) == (1, 1, 0)
    assert "deferred" not in scope and DO.settle_deferred("passed", scope) == ("passed", "")
    cut = {**scope, "cut": 1, "deferred": True}
    assert DO.settle_deferred("failed", cut)[0] == "failed"
    assert DO.settle_deferred("unavailable", cut)[0] == "unavailable"


def test_with_no_scheduled_run_to_owe_them_to_a_cut_selection_runs_the_whole_suite(project, stubs):  # noqa: F811
    _config(project, "[gates]\nunit_tests_max_files = 1\n\n[ci]\nfull_suite_interval_s = 0\n")
    _branch(project, BOTH)
    res = CI.run(project, Config.load(project), base="main", for_item=True)
    assert res.scope["scope"] == "full", res.scope
    assert "1 of 2" in res.scope["why"] and "unit_tests_max_files" in res.scope["why"]


def test_the_gate_records_partial_and_gate_status_says_reached_run_and_cut(project, stubs):  # noqa: F811
    _config(
        project,
        '[gates]\ntask_pipeline = ["implement", "ci", "merge"]\nunit_tests_max_files = 1\n',
    )
    run_cli(project, "phase", "add", "P1", "--title", "P1 fixture", "--globs", "pkg/**")
    run_cli(project, "task", "add", "T1", "--title", "T1 fixture", "--phase", "P1",
            "--globs", "pkg/**")  # fmt: skip
    assert run_cli(project, "claim", "T1")[0] == 0
    _, out, _ = run_cli(project, "--json", "show", "T1")
    tree = Path(json.loads(out)["worktree"])
    tree = tree if tree.is_absolute() else project / tree
    _write(tree, BOTH)
    A.run(project, ref="T1")
    _, out, _ = run_cli(project, "--json", "show", "T1")
    ci = json.loads(out)["gates"]["ci"]
    assert ci["outcome"] == "partial", ci
    ev = ci["evidence"]["ci_scope"]
    assert (ev["reached"], ev["selected"], ev["cut"]) == (2, 1, 1)
    _, status, _ = run_cli(project, "gate", "status", "T1")
    assert "2 test file(s) reached, 1 run, 1 cut" in status, status


# ---- the unit_tests gate ------------------------------------------------------------------------


def _sel(tests, cut):
    return NS(
        full="", neutral=False, cut_at=[],
        tests=[Selected(t, "") for t in tests], cut=[Selected(t, "") for t in cut],
    )  # fmt: skip


def _after(monkeypatch, sel, ran):
    monkeypatch.setattr(TSC, "select", lambda *a, **k: sel)
    monkeypatch.setattr(TSC, "limits", lambda cfg: {})
    monkeypatch.setattr(TSC, "run_command", lambda cmd, paths, root: "pytest " + " ".join(paths))
    cfg = NS(gates=NS(unit_tests_max_files=1))
    return TSC._after_ci(cfg, NS(bugs={}), NS(fixes=[]), "pytest -q", Path("."), "main", 3, ran)


def test_unit_tests_is_not_covered_while_a_reached_test_is_over_the_budget_it_runs_it(monkeypatch):
    """The selection rebuilt here cuts a test the ci run did not take (it compared only the tests
    within the budget, and read `covered`)."""
    ran = {"scope": "selected", "sha": "abcdef0123456789", "selected": 1, "cut": 0,
           "tests": ["tests/a.py"]}  # fmt: skip
    sc = _after(monkeypatch, _sel(["tests/a.py"], ["tests/far.py"]), ran)
    assert sc.scope == "selected", sc
    assert sc.command == "pytest tests/far.py" and not sc.cut


def test_unit_tests_is_covered_only_when_every_reached_test_ran(monkeypatch):
    ran = {"scope": "selected", "sha": "abcdef0123456789", "selected": 2, "cut": 0,
           "tests": ["tests/a.py", "tests/far.py"]}  # fmt: skip
    sc = _after(monkeypatch, _sel(["tests/a.py", "tests/far.py"], []), ran)
    assert sc.scope == "covered" and "every test this change reaches ran" in sc.why


def test_a_test_a_whole_tree_check_of_the_ci_run_took_is_not_run_again(monkeypatch):
    ran = {"scope": "selected", "sha": "abcdef0123456789", "selected": 1, "cut": 0,
           "tests": ["tests/a.py"], "guarded_tests": ["tests/far.py"]}  # fmt: skip
    sc = _after(monkeypatch, _sel(["tests/a.py"], ["tests/far.py"]), ran)
    assert sc.scope == "covered", sc
    sc = _after(monkeypatch, _sel(["tests/a.py"], ["tests/far.py", "tests/new.py"]), ran)
    assert sc.command == "pytest tests/new.py"  # one the run did not name still runs


def test_a_regression_node_beside_its_cut_file_runs_once_after_ci(monkeypatch):
    monkeypatch.setattr(
        TSC, "_regression", lambda st, it: {"tests/far.py::test_f", "tests/z.py::t"}
    )
    ran = {"scope": "selected", "sha": "abcdef0123456789", "selected": 1, "cut": 0,
           "tests": ["tests/a.py"]}  # fmt: skip
    sc = _after(monkeypatch, _sel(["tests/a.py"], ["tests/far.py"]), ran)
    assert sc.command == "pytest tests/far.py tests/z.py::t"  # the file whole, not its node too


@pytest.mark.parametrize("cut", [3, 0])
def test_a_passed_ci_record_that_cut_tests_is_no_evidence_for_unit_tests(monkeypatch, cut):
    """A record from before the fix: passed, selected, cut > 0. Which tests it left out cannot be
    rebuilt for sure (a knob may have changed since), so the gate makes its own selection."""
    ran = {"scope": "selected", "sha": "abcdef0123456789", "selected": 1, "cut": cut,
           "tests": ["tests/a.py"]}  # fmt: skip
    after = TSC.Scope("covered", "from the ci record")
    monkeypatch.setattr(TSC.COV, "covering_run", lambda *a: None)
    monkeypatch.setattr(TSC, "_ci_failed_selected", lambda it: False)
    monkeypatch.setattr(TSC, "_ci_baseline_red", lambda it, tree: False)
    monkeypatch.setattr(TSC, "_ci_partial_here", lambda it, tree: False)
    monkeypatch.setattr(TSC, "_ci_excused", lambda *a: ("", False))
    monkeypatch.setattr(TSC, "changed_lines", lambda tree, base: 3)
    monkeypatch.setattr(TSC.LB, "full", lambda ev: ev)
    monkeypatch.setattr(TSC, "_after_ci", lambda *a: after)
    monkeypatch.setattr(TSC, "_trivial_kind", lambda *a: "")
    monkeypatch.setattr(TSC, "_is_trivial", lambda *a: False)
    monkeypatch.setattr(TSC, "_selectable", lambda *a, **k: "not a small task")
    cfg = NS(gates=NS(unit_tests_scope="selected"))
    it = NS(kind="task", promote_to="", base="main", gates={"ci": NS(evidence={"ci_scope": ran})})
    sc = TSC._unit_tests_scope(cfg, None, it, "pytest -q", Path("."))
    assert (sc is after) is (cut == 0), sc  # a run that cut nothing is the evidence, as before
    assert cut == 0 or sc.scope == "full"


def _over_budget(monkeypatch, *, awaiting: bool):
    inner = TSC.Scope(
        "selected", "a bug fix: 1 test(s) its change reaches (1 more cut at the 1-file budget)",
        command="pytest tests/a.py", tests=[Selected("tests/a.py", "")],
        cut=[Selected("tests/far.py", "")], max_files=1, changed_lines=3,
    )  # fmt: skip
    monkeypatch.setattr(TSC, "_unit_tests_scope", lambda *a: inner)
    monkeypatch.setattr(TSC, "awaits_run", lambda cfg, it: awaiting)
    monkeypatch.setattr(TSC, "_ci_partial_here", lambda it, tree: awaiting)
    monkeypatch.setattr(TSC, "run_command", lambda cmd, paths, root: "pytest " + " ".join(paths))
    cfg = NS(gates=NS(unit_tests_scope="selected", unit_tests_max_files=1))
    it = NS(kind="task", promote_to="")
    return TSC.unit_tests_scope(cfg, NS(), it, "pytest -q", Path("."))


def test_a_unit_tests_selection_over_the_budget_is_left_to_the_run_ci_left_it_to(monkeypatch):
    sc = _over_budget(monkeypatch, awaiting=True)
    assert sc.scope == "deferred", sc
    assert "2 test file(s) reached, 1 within the budget, 1 cut" in sc.why


def test_with_no_run_owed_a_unit_tests_selection_runs_the_tests_past_the_budget_too(monkeypatch):
    sc = _over_budget(monkeypatch, awaiting=False)
    assert sc.scope == "selected" and not sc.cut, sc
    assert sc.command == "pytest tests/a.py tests/far.py"
    assert [t.path for t in sc.tests] == ["tests/a.py", "tests/far.py"]


def _selection(monkeypatch, cut, regression):
    """`_selected` for a bug fix whose selection is tests/a.py with ``cut`` over the budget."""
    sel = Selection("main", tests=[Selected("tests/a.py", "")], cut=[Selected(c, "") for c in cut])
    monkeypatch.setattr(TSC, "select", lambda *a, **k: sel)
    monkeypatch.setattr(TSC, "limits", lambda cfg: {})
    monkeypatch.setattr(TSC, "run_command", lambda cmd, paths, root: "pytest " + " ".join(paths))
    st = NS(bugs={"B1": NS(regression_tests=regression)})
    cfg = NS(gates=NS(unit_tests_max_files=1))
    return TSC._selected(cfg, st, NS(fixes=["B1"]), "pytest -q", Path("."), "main", "a bug fix", 3)


def test_a_regression_test_that_is_itself_over_the_budget_is_counted_and_run_once(monkeypatch):
    """The bug's regression test runs although the budget cut it: it is not among the cut, in the
    list, the count or the wording (it was counted and run twice)."""
    sc = _selection(monkeypatch, ["tests/far.py", "tests/more.py"], ["tests/far.py"])
    assert [t.path for t in sc.tests] == ["tests/a.py", "tests/far.py"]
    assert [t.path for t in sc.cut] == ["tests/more.py"]
    assert "2 test(s) its change reaches (1 more cut at the 1-file budget)" in sc.why
    monkeypatch.setattr(TSC, "_unit_tests_scope", lambda *a: sc)
    monkeypatch.setattr(TSC, "awaits_run", lambda cfg, it: False)
    cfg = NS(gates=NS(unit_tests_scope="selected"), ci=NS(full_suite_interval_s=0))
    ran = TSC.unit_tests_scope(cfg, None, NS(kind="task", promote_to=""), "pytest -q", Path("."))
    assert ran.command == "pytest tests/a.py tests/far.py tests/more.py" and not ran.cut
    assert "(1 more cut at the 1-file budget); the 1 past the budget run too" in ran.why


@pytest.mark.parametrize("regression", ["tests/far.py", "tests/far.py::test_f"])
def test_a_cut_that_holds_only_the_regression_test_is_no_cut(monkeypatch, regression):
    """A node id in a cut file runs the whole file: its other tests are reached as well."""
    sc = _selection(monkeypatch, ["tests/far.py"], [regression, "tests/near.py::test_n"])
    assert not sc.cut and "cut" not in sc.why
    # the cut file whole, once; a node id of a file that was not cut stays a node id
    assert sc.command == "pytest tests/a.py tests/far.py tests/near.py::test_n"


@pytest.mark.parametrize("regression", ["tests/far.py", "tests/far.py::test_f"])
def test_a_docs_only_change_takes_its_regression_test_out_of_the_cut_too(monkeypatch, regression):
    readers = (
        {"tests/a.py": "reads it"},
        {"tests/far.py": "reads it", "tests/more.py": "reads it"},
    )
    monkeypatch.setattr(TSC.W, "repo_root", lambda tree: tree)
    monkeypatch.setattr(TSC, "changed_paths", lambda repo, it: ["README.md"])
    monkeypatch.setattr(TSC, "tests_reading", lambda cfg, tree, paths: readers)
    monkeypatch.setattr(TSC, "unit_tests_runs", lambda *a: True)
    monkeypatch.setattr(TSC, "run_command", lambda cmd, paths, root: "pytest " + " ".join(paths))
    st = NS(bugs={"B1": NS(regression_tests=[regression])})
    cfg = NS(gates=NS(unit_tests_max_files=1))
    sc = TSC._inert(cfg, st, NS(fixes=["B1"]), "pytest -q", Path("."), 3)
    assert sc.command == "pytest tests/a.py tests/far.py"  # the cut file whole, once
    assert [t.path for t in sc.cut] == ["tests/more.py"]


@pytest.mark.parametrize("budget", [0, 5])
def test_a_selection_within_the_budget_is_untouched(monkeypatch, budget):
    inner = TSC.Scope("selected", "x", command="pytest tests/a.py",
                      tests=[Selected("tests/a.py", "")], max_files=budget)  # fmt: skip
    monkeypatch.setattr(TSC, "_unit_tests_scope", lambda *a: inner)
    cfg = NS(gates=NS(unit_tests_scope="selected", unit_tests_max_files=budget))
    got = TSC.unit_tests_scope(cfg, NS(), NS(kind="task", promote_to=""), "pytest -q", Path("."))
    assert got is inner


def test_the_stub_ran_only_the_tests_within_the_budget(project, stubs):  # noqa: F811
    _config(project, "[gates]\nunit_tests_max_files = 1\n")
    _branch(project, BOTH)
    CI.run(project, Config.load(project), base="main", for_item=True)
    ran = " ".join(_calls(stubs, "pytest"))
    assert ("tests/test_mod.py" in ran) != ("tests/test_other.py" in ran)  # one ran, one was cut


def test_end_to_end_unit_tests_awaits_the_same_run(project, stubs):  # noqa: F811
    _config(
        project,
        '[gates]\ntask_pipeline = ["implement", "ci", "unit_tests", "merge"]\n'
        'unit_tests_max_files = 1\n\n[gate.unit_tests]\ncommand = "pytest -q tests"\n',
    )
    run_cli(project, "phase", "add", "P1", "--title", "P1 fixture", "--globs", "pkg/**")
    run_cli(project, "task", "add", "T1", "--title", "T1 fixture", "--phase", "P1",
            "--globs", "pkg/**")  # fmt: skip
    assert run_cli(project, "claim", "T1")[0] == 0
    _, out, _ = run_cli(project, "--json", "show", "T1")
    tree = Path(json.loads(out)["worktree"])
    tree = tree if tree.is_absolute() else project / tree
    _write(tree, BOTH)
    A.run(project, ref="T1")
    before = len(_calls(stubs, "pytest"))
    run_cli(project, "gate", "run", "T1", "unit_tests")
    _, out, _ = run_cli(project, "--json", "show", "T1")
    gates = json.loads(out)["gates"]
    assert gates["ci"]["outcome"] == "partial"
    ut = gates["unit_tests"]
    assert ut["outcome"] == "partial" and ut["evidence"]["scope"] == "deferred", ut
    assert "2 test file(s) reached, 1 within the budget, 1 cut" in ut["reason"]
    assert len(_calls(stubs, "pytest")) == before  # nothing is run twice
