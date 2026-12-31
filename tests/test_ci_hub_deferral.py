"""B-hub-change-runs-no-related-test: a change to a hub module, or to test infrastructure, merged on the
guards alone, since only the whole suite says enough about it and that is left to the scheduled run.
Main went red twice in a day. Such a run now takes the tests the change touches and those that failed
most often before, and says that they are a part."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from _templates import installed_project
from conftest import run_cli
from helpers import git as _git
from test_ci_names_no_related_test import _hub
from test_deferred_gates import _cfg, _write, branch, stubs  # noqa: F401

from ddflow.api import cirun as A
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import ci_scope as CS
from ddflow.services.ci import failed_first as FF
from ddflow.services.gates import deferred_outcome as DO

CASES = Path(__file__).parent / "fixtures" / "ci" / "two_red_mains.json"


def _item(name: str, *runs: tuple[str, list[str]]):
    return NS(id=name, gate_history=[NS(at=at, evidence={"failed_tests": t}) for at, t in runs])


def _reach(changed=(), governs=(), imports=(), known=()):
    pick = lambda names, why, rank: [NS(path=n, reason=why, rank=rank) for n in names]  # noqa: E731
    return NS(
        tests=[*pick(governs, "governs ddflow/x.py", 1), *pick(changed, "changed", 0)],
        cut=pick(imports, "imports ddflow.x", 2),
        known=[*changed, *governs, *imports, *known],
    )


def test_a_file_counts_once_for_each_item_it_failed_for():
    """A flaky test, or one item that ran its gates again and again, must not fill the list."""
    again = _item("A", *((f"2026-01-0{n}", ["t/test_flaky.py::x"]) for n in range(1, 9)))
    two = [_item(i, ("2026-01-01", ["t/test_two.py::a", "t/test_two.py::b"])) for i in "BC"]
    late = _item("D", ("2026-02-01", ["t/test_late.py::a"]))
    none = NS(id="E", gate_history=[NS(at="2026-01-01", evidence=None), NS(at="", evidence={})])
    got = FF.failed_most([again, *two, late, none])
    assert got == ["t/test_two.py", "t/test_late.py", "t/test_flaky.py"]


def test_changed_and_declared_tests_come_first_and_are_never_cut():
    sel = _reach(changed=["c1", "c2"], governs=["g"], imports=["near"], known=["f1", "f2"])
    assert FF.choose(sel, ["f1", "f2"], [], 4, ()) == ["g", "c1", "c2", "f1"]
    assert FF.choose(sel, ["f1"], [], 1, ()) == ["g", "c1", "c2"]
    assert FF.choose(sel, ["f1"], [], 5, ()) == ["g", "c1", "c2", "f1", "near"]


def test_every_fifth_place_is_for_a_test_added_lately():
    failed, added = [f"f{n}" for n in range(9)], ["new1", "new2", "f1"]
    sel = _reach(known=[*failed, "new1", "new2"])
    got = FF.choose(sel, failed, added, 0, ())
    assert got[:10] == ["f0", "f1", "f2", "f3", "new1", "f4", "f5", "f6", "f7", "new2"]
    assert sorted(got) == sorted([*failed, "new1", "new2"]), "each once, none lost"


def test_what_may_not_be_chosen_uses_up_no_place():
    """git names every file added beside the tests; only four in five places are for old failures."""
    failed, added = [f"f{n}" for n in range(9)], ["data.json", "notes.toml", "f0", "guard", "new"]
    sel = _reach(known=[*failed, "guard", "new"])
    got = FF.choose(sel, ["gone", "guard", *failed], added, 6, {"guard"})
    assert got == ["f0", "f1", "f2", "f3", "new", "f4"]


def test_what_the_guards_run_and_what_is_gone_takes_no_place():
    sel = _reach(changed=["guard"], known=["f1", "f2"])
    assert FF.choose(sel, ["guard", "deleted", "f1", "f2"], ["gone"], 1, {"guard"}) == ["f1"]


@pytest.mark.parametrize("merge", ["6d37ab0529", "111e7b07b7"])
def test_the_two_red_mains_would_have_been_seen(merge):
    """What was known right before each of the two merges, and the test files that then failed."""
    case = json.loads(CASES.read_text(encoding="utf-8"))[merge]
    sel = _reach(changed=case["changed"], known=[*case["failed"], *case["added"], *case["red"]])
    budget = Config().gates.unit_tests_max_files
    got = FF.choose(sel, case["failed"], case["added"], budget, set(case["guards"]))
    assert len(got) == budget and set(got) & set(case["red"]), got
    assert not set(got) & set(case["guards"])


def _planned(repo, *before: str, most: int = 2):
    cfg = _cfg(repo, guards=("tests/test_guard.py",))
    cfg.gates.unit_tests_max_files = most
    with FF.session(FF.Plan(before=lambda: list(before))):
        return CS.plan(cfg, repo, "main", requested="selected")


def _tests(repo, *names: str) -> None:
    _write(repo, {f"tests/test_{n}.py": "def test_x():\n    pass\n" for n in names})


def test_a_hub_change_runs_what_failed_before_and_says_that_it_is_a_part(branch, monkeypatch):  # noqa: F811
    _tests(branch, "often", "never")
    _git(branch, "branch", "-f", "main")
    _hub(branch, monkeypatch)
    plan = _planned(branch, "tests/test_gone.py", "tests/test_guard.py", "tests/test_often.py")
    assert plan.deferred and "tests/test_often.py" in plan.command, plan.why
    assert plan.tests == ["tests/test_b.py", "tests/test_often.py"], "the changed one first"
    ev = plan.evidence()
    assert ev["selected"] == 2 and "unchosen" not in ev and "hub module" in ev["narrowed"], ev
    assert ev["cut_tests"] == ["tests/test_mod.py"], "reached, and named as not run"
    outcome, reason = DO.settle_deferred("passed", ev)
    assert outcome == "partial" and DO.GO_ON in reason
    head = "ONLY PART OF WHAT THIS CHANGE CAN BREAK WAS RUN: 2 test file(s) chosen, 1 of the 3 it"
    assert reason.startswith(head), reason
    assert DO.settle_deferred("failed", ev) == ("failed", ""), "a failure stays one"


def test_test_infrastructure_is_judged_the_same_way(branch):  # noqa: F811
    _tests(branch, "often", "guard")
    _git(branch, "branch", "-f", "main")
    _write(branch, {"tests/conftest.py": "X = 1\n"})
    plan = _planned(branch, "tests/test_often.py", most=1)
    assert plan.tests == ["tests/test_often.py"] and "conftest.py" in plan.narrowed, plan.why


def test_without_a_history_the_nearest_fill_the_budget(branch, monkeypatch):  # noqa: F811
    _hub(branch, monkeypatch)
    assert _planned(branch, most=9).tests == ["tests/test_b.py", "tests/test_mod.py"]


def test_a_run_reads_the_history_from_the_gates_on_record(repo):
    installed_project(repo)
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "a.py")
    EventLog(repo, "x").append(
        "gate.failed", "T1", {"gate": "ci", "evidence": {"failed_tests": ["tests/test_a.py::t"]}}
    )
    state = fold(EventLog(repo).read_all(), strict=False)
    plan = A._failed_first_plan(repo, Config.load(repo), state, "T1", "HEAD", "")
    assert plan.before() == ["tests/test_a.py"]


def test_tests_added_lately_are_read_from_git_newest_first(branch):  # noqa: F811
    _tests(branch, "one")
    _tests(branch, "two")
    _write(branch, {"pkg/new.py": "", "tests/test_one.py": "# changed, not added\n"})
    assert FF.added_lately(branch, 2) == ["tests/test_two.py", "tests/test_one.py"]
    assert FF.added_lately(branch / "nowhere", 2) == []


def test_the_record_names_every_guard_that_ran():
    """B-ci-evidence-guard-list-cut-at-120: unit_tests reads from it what ran already, so the guards
    past the 120th were taken as not run."""
    guards = [f"tests/test_g{n}.py" for n in range(CS.EVIDENCE_PATHS + 33)]
    ev = CS.Plan("selected", "why", always=guards, cut=guards).evidence()
    assert ev["always_tests"] == guards and ev["always"] == len(guards)
    assert len(ev["cut_tests"]) == CS.EVIDENCE_PATHS and ev["cut"] == len(guards)
