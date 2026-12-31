"""B-partial-after-failure-skips-failed-tests: a rerun after a failed ci put the failed tests first
only among the tests it had selected. One that was cut at the budget, or not selected, did not run,
and the partial cleared the failure. A rerun now takes them all, before any cut; a run that cannot
take one says so, and does not clear the failure."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from conftest import run_cli
from helpers import git as _git
from test_ci_selected_scope import _branch, _calls, _write, project, stubs  # noqa: F401

from ddflow.api import cirun as A
from ddflow.config import Config
from ddflow.infra.log import EventLog
from ddflow.services import ci as CI
from ddflow.services import ci_scope as CS
from ddflow.services.ci import failed_first as FF
from ddflow.services.ci import tree_guards as TG
from ddflow.services.gates import failed_gate as FG

OTHER = "tests/test_other.py"


def _run(repo, *owed: str):
    with FF.session(FF.Plan(owed=owed)):
        return CI.run(repo, Config.load(repo), base="main", for_item=True)


def _budget(repo, files: int = 1) -> None:
    """At most ``files`` selected test files; the rest awaits a scheduled whole-suite run."""
    (repo / ".ddflow" / "gates.toml").write_text("[gate.unit_tests]\ncommand = 'pytest -q'\n")
    (repo / ".ddflow" / "config.toml").write_text(
        f'[gates]\nunit_tests_max_files = {files}\ntask_pipeline = ["implement", "ci", "merge"]\n'
        "[merge]\nchecks = []\n"
    )
    tests = {f"tests/test_mod{n}.py": f"from pkg import mod\n\ndef test_{n}():\n    assert mod.A\n"
             for n in range(4)}  # fmt: skip
    _write(repo, tests)


# -- the run -----------------------------------------------------------------------------------


def test_a_failed_test_the_change_does_not_reach_runs_again(project, stubs):  # noqa: F811
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    res = _run(project, OTHER)
    (call,) = _calls(stubs, "pytest")
    assert OTHER in call and "tests/test_mod.py" in call
    assert res.scope["after_failure"] == {"files": 1, "gone": [], "left_out": []}


def test_a_failed_test_over_the_budget_is_not_cut(project, stubs):  # noqa: F811
    _budget(project)
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    plain = _run(project)
    cut = plain.scope["cut_tests"]
    assert len(cut) >= 3 and "after_failure" not in plain.scope
    res = _run(project, *cut[:2])
    call = _calls(stubs, "pytest")[-1]
    assert all(f in call for f in cut[:2]) and not set(cut[:2]) & set(res.scope["cut_tests"])
    assert res.scope["cut"] == len(cut) - 2 and res.scope["deferred"], "the others still wait"
    assert res.scope["after_failure"]["left_out"] == []


def test_a_change_no_test_reaches_still_runs_the_failed_one(project, stubs):  # noqa: F811
    """The suite's own configuration changed: the whole suite is left to the scheduled run."""
    _budget(project)
    _write(project, {"tests/test_guard.py": "ALWAYS = True\n\ndef test_g(): pass\n"})
    _branch(project, {"tests/conftest.py": "# more\n"})
    res = _run(project, OTHER)
    assert res.scope["scope"] == "selected" and res.scope["deferred"], res.scope
    assert any(OTHER in call for call in _calls(stubs, "pytest"))


@pytest.mark.parametrize("renamed", [False, True])
def test_a_failed_test_that_is_gone_holds_nobody(project, stubs, renamed):  # noqa: F811
    _budget(project)
    _git(project, "switch", "-q", "-c", "work")
    if renamed:
        _git(project, "mv", OTHER, "tests/test_renamed.py")
    else:
        _git(project, "rm", "-q", OTHER)
    _write(project, {"pkg/mod.py": "A = 2\n"})
    res = _run(project, OTHER)
    assert res.ok, res.reason
    assert res.scope["after_failure"] == {"files": 1, "gone": [OTHER], "left_out": []}
    ran = " ".join(_calls(stubs, "pytest"))
    assert OTHER not in ran and ("tests/test_renamed.py" in ran) is renamed


def _planned(repo, checks=()):
    with FF.session(FF.Plan(owed=(OTHER,))):
        return CS.plan(Config.load(repo), repo, "main", requested="selected", tree_checks=checks)


@pytest.mark.parametrize("problem", ["", "cannot be built"])
def test_one_that_a_whole_tree_check_runs_is_taken_there(project, problem):  # noqa: F811
    """Not twice; but a check that cannot run takes nothing."""
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    check = TG.Check("tree-tests", "guards", f"pytest {OTHER}", (OTHER,), problem)
    got = _planned(project, [check])
    assert (OTHER in got.tests) is bool(problem) and got.owed["left_out"] == []


def test_one_that_cannot_be_taken_is_named(project, monkeypatch):  # noqa: F811
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    real = CS.run_command
    monkeypatch.setattr(CS, "run_command", lambda e, t, r: "" if OTHER in t else real(e, t, r))
    got = _planned(project)
    assert got.owed["left_out"] == [OTHER] and got.tests == ["tests/test_mod.py"]


# -- what is owed ------------------------------------------------------------------------------


def _item(*runs, gate: str = "ci"):
    made = [NS(gate=gate, outcome=o, evidence=ev) for o, ev in runs]
    return NS(runs_of=lambda g: [r for r in made if r.gate == g])


def _failed(*ids: str):
    return "failed", {"ran_in": {}, "failed_tests": list(ids)}


def _ran(outcome: str, *left: str):
    return outcome, {"ran_in": {}, "ci_scope": {"after_failure": {"left_out": list(left)}}}


TYPED = {"note": "host was busy"}


@pytest.mark.parametrize(
    ("runs", "want"),
    [
        ([_failed("a.py::x", "b.py::y")], ["a.py::x", "b.py::y"]),
        ([_failed("a.py::x"), _ran("passed")], []),
        ([_failed("a.py::x"), _ran("partial")], []),
        ([_failed("a.py::x", "b.py::y"), _ran("partial", "b.py")], ["b.py::y"]),
        # nothing that did not judge the code answers for a test
        ([_failed("a.py::x"), _ran("unavailable")], ["a.py::x"]),
        ([_failed("a.py::x"), ("partial", TYPED), ("unavailable", TYPED)], ["a.py::x"]),
        ([_failed("a.py::x"), ("skipped", {})], ["a.py::x"]),
        ([_failed("a.py::x"), ("passed", TYPED)], ["a.py::x"]),
        ([_failed("a.py::x"), ("passed", TYPED), _ran("partial")], []),
        # a second failure may have stopped before the first one's tests
        ([_failed("a.py::x"), _failed("b.py::y")], ["a.py::x", "b.py::y"]),
        ([_failed("a.py::x"), _failed("a.py::x")], ["a.py::x"]),
        ([_failed("a.py::x"), _ran("passed"), _failed("b.py::y")], ["b.py::y"]),
        ([("failed", {"errored_tests": ["a.py::x [setup]"]})], ["a.py::x [setup]"]),
        ([], []),
    ],
)
def test_the_failed_tests_nobody_has_judged(runs, want):
    assert FG.unanswered_tests(_item(*runs)) == want
    assert FG.unanswered_tests(_item(*runs, gate="unit_tests")) == want


@pytest.mark.parametrize(
    ("test_id", "file"),
    [
        ("tests/x.py::test_a", "tests/x.py"),
        ("tests/x.py::test_a[a b::c] [setup]", "tests/x.py"),
        ("tests/a b/x.py::test_a", "tests/a b/x.py"),
        ("tests/a b/x.py [collection]", "tests/a b/x.py"),
    ],
)
def test_the_file_of_a_test_id(test_id, file):
    assert FG.file_of_test(test_id) == file
    left = _item(_failed(test_id), _ran("partial", file))
    assert FG.unanswered_tests(left) == [test_id] and FG.unanswered_failure(left, "ci")


def test_the_whole_list_comes_from_the_kept_blob(tmp_path):
    from ddflow.services.gates import baseline as BL

    stub = BL.write_full(tmp_path, "abc123", [f"t.py::t{i}" for i in range(80)])
    it = _item(("failed", {"failed_tests": ["t.py::t0"], "failing_ids": stub}))
    got = FG.unanswered_tests(it, lambda s: BL.read_full(tmp_path, s))
    assert got == [f"t.py::t{i}" for i in range(80)]


@pytest.mark.parametrize("on", [True, False])
def test_the_ordering_is_capped_and_can_be_off_but_nothing_owed_is_dropped(on):
    suites = NS(failed_first=on, failed_first_max_ids=2)
    got = FF.plan_of(["a.py::x", "a.py::y [setup]", "b.py::z"], lambda: ["c.py"], suites)
    assert got.owed == ("a.py", "b.py")
    assert got.ids == (("a.py::x", "a.py::y [setup]") if on else ())
    assert FG.unanswered_tests(None) == []


# -- the merge ---------------------------------------------------------------------------------


def test_a_partial_that_left_a_failed_test_out_clears_no_failure():
    it = _item(_failed("a.py::x"), _ran("partial", "a.py"))
    assert "left out a.py" in FG.unanswered_failure(it, "ci")
    assert "--full" in FG.unanswered_failure(it, "ci"), "and what does run it"
    for answered in (_ran("partial"), _ran("passed"), ("passed", {"ran_in": {}})):
        assert FG.unanswered_failure(_item(_failed("a.py::x"), answered), "ci") == ""
        assert not FG.unanswered_failure(_item(_failed("x"), _ran("partial", "x"), answered), "ci")


def test_an_older_record_that_says_nothing_of_it_still_clears():
    """Records made before this rule: nobody is held by what they could not know."""
    old = ("partial", {"ran_in": {}, "ci_scope": {"scope": "selected", "deferred": True}})
    assert FG.unanswered_failure(_item(_failed("a.py::x"), old), "ci") == ""


def test_an_item_is_not_locked_in_by_a_cut_test(project, stubs):  # noqa: F811
    """From the failure to the merge: the rerun takes the test that failed, and the item lands."""
    _budget(project)
    run_cli(project, "task", "add", "T1", "--title", "T1 fixture", "--globs", "pkg/mod.py")
    assert run_cli(project, "claim", "T1")[0] == 0
    tree = Path(json.loads(run_cli(project, "--json", "show", "T1")[1])["worktree"])
    _write(tree if tree.is_absolute() else project / tree, {"pkg/mod.py": "A = 3\n"})
    A.run(project, ref="T1")

    def scope():
        out = run_cli(project, "--json", "show", "T1")[1]
        return json.loads(out)["gates"]["ci"]["evidence"]["ci_scope"]

    was_cut = scope()["cut_tests"][0]
    evidence = {"ran_in": {"head": ""}, "failed_tests": [f"{was_cut}::test_a"]}
    EventLog(project, "ddflow-gate-run").append(
        "gate.failed", "T1", {"gate": "ci", "by": "ddflow", "reason": "red", "evidence": evidence}
    )
    code, out, err = run_cli(project, "merge", "T1")
    assert code == 3 and "ci failed" in out + err, out + err
    A.run(project, ref="T1")
    assert was_cut in scope()["tests"] and was_cut not in scope()["cut_tests"]
    assert scope()["after_failure"]["left_out"] == []
    code, out, err = run_cli(project, "merge", "T1")
    assert code == 0, out + err
