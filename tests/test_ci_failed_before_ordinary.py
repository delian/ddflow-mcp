"""CI-failed-before-for-ordinary-changes: the files nearest by import miss what an ordinary change breaks
far away. Of 36 red mains on record with one known culprit, today's order runs a failing file for 20.
With a fifth of the budget on top, for the files that failed most often before, it is 27. Past the
budget the nearest half stays. A change whose tests all ran still counts as tested."""

from __future__ import annotations

import json
from types import SimpleNamespace as NS

import pytest
from _templates import installed_project
from conftest import run_cli
from helpers import git
from test_ci_hub_deferral import _tests
from test_ci_names_no_related_test import _hub
from test_deferred_gates import _cfg, _write, branch, stubs  # noqa: F401

from ddflow.infra.log import EventLog
from ddflow.services import ci_scope as CS
from ddflow.services.ci import failed_first as FF
from ddflow.services.gates import deferred_outcome as DO
from ddflow.services.testselect import select

OFTEN = [f"often{n}" for n in range(9)]


def _sel(near: list[str], *, budget: int, top=(), neutral=False):
    """A selection that found ``near``, nearest first, of which ``budget`` are within the bound."""
    why = lambda n: "changed" if n in top else "imports ddflow.x"  # noqa: E731
    found = [NS(path=n, reason=why(n), rank=2) for n in near]
    return NS(
        tests=sorted(found[:budget], key=lambda t: t.path),
        cut=found[budget:],
        near=near,
        known=[*near, *OFTEN, "guard", "new"],
        neutral=neutral,
    )


def test_within_the_budget_every_reached_test_stays_and_a_fifth_is_added():
    sel = _sel(["b", "a"], budget=10)
    assert FF.beside(sel, OFTEN, [], 10, FF.Mix(2), (), False) == (["a", "b"], ["often0", "often1"])


def test_over_the_budget_the_nearest_half_stays():
    near = [f"n{9 - n}" for n in range(10)] + ["far"]
    kept, often = FF.beside(_sel(near, budget=10), OFTEN, [], 10, FF.Mix(2), (), True)
    assert kept == ["n5", "n6", "n7", "n8", "n9"], "the nearest, not the first by name"
    assert often == ["often0", "often1"]


def test_a_changed_or_declared_test_is_never_dropped():
    near = [f"n{n}" for n in range(10)] + ["far"]
    kept, _ = FF.beside(_sel(near, budget=10, top=["n9"]), OFTEN, [], 10, FF.Mix(2), (), True)
    assert kept == ["n0", "n1", "n2", "n3", "n4", "n9"]


def test_a_reached_test_that_failed_often_is_taken_for_that():
    near = [f"n{n}" for n in range(10)] + ["far"]
    got = FF.beside(_sel(near, budget=10), ["n0", "far", "n8"], [], 10, FF.Mix(2), (), True)
    assert got == (["n0", "n1", "n2", "n3", "n4"], ["far", "n8"])


def test_a_short_history_gives_up_no_near_test():
    near = [f"n{n}" for n in range(10)] + ["far"]
    sel = _sel(near, budget=10)
    assert FF.beside(sel, ["often1"], [], 10, FF.Mix(2), (), True) == (near[:10], ["often1"])
    assert FF.beside(sel, [], [], 10, FF.Mix(2), (), True) == (near[:10], [])


def test_what_a_guard_runs_and_what_is_gone_takes_no_place():
    failed = ["guard", "deleted", "a", *OFTEN]
    got = FF.beside(_sel(["a"], budget=10), failed, [], 10, FF.Mix(2), {"guard"}, False)
    assert got == (["a"], ["often0", "often1"])


def test_every_fifth_place_is_for_a_test_added_lately():
    _, often = FF.beside(_sel(["a"], budget=25), OFTEN, ["gone", "new"], 25, FF.Mix(5), (), False)
    assert often == [*OFTEN[:4], "new"]


def test_new_tests_alone_are_no_history():
    """A project that never recorded a failure gets the run it always got."""
    sel = _sel([f"n{n}" for n in range(25)] + ["far"], budget=25)
    paths = [t.path for t in sel.tests]
    assert FF.beside(sel, [], ["new"], 25, FF.Mix(5), (), True) == (paths, [])
    assert FF.beside(sel, ["often1"], ["new"], 25, FF.Mix(5), (), True) == (paths, ["often1"])


@pytest.mark.parametrize("places, neutral", [(0, False), (2, True)])
def test_nothing_is_added_when_switched_off_or_for_a_change_of_layout(places, neutral):
    near = [f"n{n}" for n in range(10)] + ["far"]
    sel = _sel(near, budget=10, neutral=neutral)
    assert FF.beside(sel, OFTEN, [], 10, FF.Mix(places), (), True) == (near[:10], [])


def test_without_a_bound_all_that_is_reached_runs_and_these_files_too(branch):  # noqa: F811
    _tests(branch, "often")
    git(branch, "branch", "-f", "main")
    _write(branch, {"pkg/mod.py": "A = 3\n"})
    plan = _planned(branch, "tests/test_often.py", most=0)
    assert plan.tests == ["tests/test_mod.py", "tests/test_often.py"] and not plan.cut
    assert plan.evidence()["failed_before"] == {"files": 1, "over_budget": 0}


def test_a_small_bound_still_holds_for_the_reached_tests():
    """The selection comes cut to the bound; what is past it is in ``cut`` and never comes back."""
    sel = _sel([f"n{n}" for n in range(10)], budget=4)
    assert FF.beside(sel, [], [], 4, FF.Mix(2), (), True) == (["n0", "n1", "n2", "n3"], [])
    assert FF.beside(sel, OFTEN, [], 4, FF.Mix(2), (), True) == (["n0", "n1"], ["often0", "often1"])


def _planned(repo, *before: str, most: int = 5, places: int = 1, new: int = 5):
    cfg = _cfg(repo, guards=("tests/test_guard.py",))
    cfg.gates.unit_tests_max_files = most
    cfg.ci.failed_before, cfg.ci.failed_before_new = places, new
    with FF.session(FF.Plan(before=lambda: list(before))):
        return CS.plan(cfg, repo, "main", requested="selected")


def test_a_change_whose_tests_all_ran_is_still_a_whole_pass(branch):  # noqa: F811
    _tests(branch, "often", "never", "guard")
    git(branch, "branch", "-f", "main")
    _write(branch, {"pkg/mod.py": "A = 3\n"})
    plan = _planned(branch, "tests/test_guard.py", "tests/test_often.py", "tests/test_never.py")
    assert "tests/test_mod.py" in plan.tests and plan.tests[-1] == "tests/test_often.py", plan.why
    assert "tests/test_often.py" in plan.command and "tests/test_never.py" not in plan.tests
    assert "1 test file(s) that failed most often before" in plan.why
    ev = plan.evidence()
    assert ev["cut"] == 0 and ev["reached"] == ev["selected"] - 1, "what it adds was not reached"
    assert ev["failed_before"] == {"files": 1, "over_budget": 0} and "above" not in plan.why
    assert DO.settle_deferred("passed", ev) == ("passed", "")


def test_the_record_says_how_many_files_are_above_the_bound_and_why(branch):  # noqa: F811
    _tests(branch, "often", "again", "guard")
    git(branch, "branch", "-f", "main")
    _write(branch, {"pkg/mod.py": "A = 3\n"})
    before = ("tests/test_often.py", "tests/test_again.py")
    plan = _planned(branch, *before, most=1, places=2)
    assert plan.evidence()["failed_before"] == {"files": 2, "over_budget": 2}, plan.why
    said = "2 test file(s) that failed most often before ([ci].failed_before = 2), 2 file(s) above "
    assert said + "[gates].unit_tests_max_files = 1" in plan.why
    assert "failed_before" not in _planned(branch, *before, places=0).evidence()


def test_over_the_budget_the_record_counts_what_it_reached_and_left(branch):  # noqa: F811
    names = [f"user{n}" for n in range(8)]
    _tests(branch, "often")
    use = "from pkg import mod\ndef test_x():\n    assert mod.A\n"
    _write(branch, {f"tests/test_{n}.py": use for n in names})
    git(branch, "branch", "-f", "main")
    _write(branch, {"pkg/mod.py": "A = 3\n"})
    plan = _planned(branch, "tests/test_often.py")
    ev = plan.evidence()
    assert plan.tests[-1] == "tests/test_often.py" and ev["selected"] == 4, plan.why
    assert ev["reached"] - ev["cut"] == 3 and plan.deferred
    assert not set(plan.tests) & set(ev["cut_tests"])
    outcome, reason = DO.settle_deferred("passed", ev)
    assert outcome == "partial" and f"{ev['reached']} test file(s) reached, 3 run" in reason


def test_the_selection_says_which_test_is_nearest(branch):  # noqa: F811
    _write(branch, {"pkg/mod.py": "A = 3\n", "tests/test_zz.py": "def test_z():\n    pass\n"})
    sel = select(branch, "main", max_files=1)
    assert sel.near[0] == "tests/test_zz.py", "a changed test comes before one that imports"
    assert set(sel.near) == {t.path for t in (*sel.tests, *sel.cut)}


def test_a_reached_test_taken_for_its_failures_is_not_counted_as_cut(branch):  # noqa: F811
    use = "from pkg import mod\ndef test_x():\n    assert mod.A\n"
    _write(branch, {f"tests/test_user{n}.py": use for n in range(8)})
    git(branch, "branch", "-f", "main")
    _write(branch, {"pkg/mod.py": "A = 3\n"})
    far = _planned(branch).cut[-1]
    ev = _planned(branch, far).evidence()
    assert far in ev["tests"] and far not in ev["cut_tests"]
    assert ev["reached"] - ev["cut"] == ev["selected"] == 4


def test_ddflow_tests_says_what_ci_takes_beside_them(branch):  # noqa: F811
    _tests(branch, "often", "checked")
    settings = "[gates]\nunit_tests_max_files = 1\n[ci]\nalways_tests = []\n"
    tier = "tree_guards = ['tests/test_checked.py']\n"
    _write(
        branch,
        {".ddflow/config.toml": "[gate.unit_tests]\ncommand = 'pytest -q'\n" + settings + tier},
    )
    git(branch, "branch", "-f", "main")
    _write(branch, {"pkg/mod.py": "A = 2\n"})
    run_cli(branch, "task", "add", "T1", "--title", "t", "--globs", "a.py")
    ids = ["tests/test_checked.py::test_x", "tests/test_often.py::test_x"]
    EventLog(branch, "x").append(
        "gate.failed", "T1", {"gate": "ci", "evidence": {"failed_tests": ids}}
    )
    out = run_cli(branch, "tests", "--base", "main")[1]
    assert "`ddflow ci run` also takes 1 test file(s) that failed most often before" in out, out
    assert "1 file(s) above [gates].unit_tests_max_files = 1" in out, (
        "a whole-tree check runs the other"
    )
    also = json.loads(run_cli(branch, "--json", "tests", "--base", "main")[1])["also_in_ci"]
    assert also["tests"] == ["tests/test_often.py"] and also["kept"] == 1, (
        "the added, not the reached"
    )
    run_cli(branch, "config", "ci.failed_before", "0")
    assert "also takes" not in run_cli(branch, "tests", "--base", "main")[1]


def test_the_two_proportions_are_settings():
    near = [f"n{n}" for n in range(10)] + ["far"]
    sel, new = _sel(near, budget=10), ["new"]
    kept, often = FF.beside(sel, OFTEN, new, 10, FF.Mix(4, 2, 30), (), True)
    assert (kept, often) == (["n0", "n1", "n2"], ["often0", "new", "often1", "often2"])
    kept, often = FF.beside(sel, OFTEN, new, 10, FF.Mix(6, 0, 100), (), True)
    assert kept == near[:10] and often == OFTEN[:6], "no place for a new one, all of the bound kept"


def test_the_settings_reach_the_plan(branch):  # noqa: F811
    use = "from pkg import mod\ndef test_x():\n    assert mod.A\n"
    _write(branch, {f"tests/test_user{n}.py": use for n in range(8)})
    _tests(branch, "often")
    git(branch, "branch", "-f", "main")
    _write(branch, {"pkg/mod.py": "A = 3\n"})
    cfg = _cfg(branch, guards=("tests/test_guard.py",))
    cfg.gates.unit_tests_max_files, cfg.ci.failed_before = 5, 1
    cfg.ci.failed_before_keep = 20
    with FF.session(FF.Plan(before=lambda: ["tests/test_often.py"])):
        assert CS.plan(cfg, branch, "main", requested="selected").evidence()["selected"] == 2


@pytest.mark.parametrize("value, fine", [("0", True), ("2", True), ("1", False)])
def test_one_place_in_one_is_refused(repo, value, fine):
    """It would leave no place for a file that failed."""
    installed_project(repo)
    code, out, err = run_cli(repo, "config", "ci.failed_before_new", value)
    assert (code == 0) is fine and ("or 0 for none" in out + err) is not fine


def test_a_hook_that_cannot_take_test_files_still_means_the_whole_suite(branch, monkeypatch):  # noqa: F811
    use = "from pkg import mod\ndef test_x():\n    assert mod.A\n"
    _write(branch, {f"tests/test_user{n}.py": use for n in range(8)})
    git(branch, "branch", "-f", "main")
    _write(branch, {"pkg/mod.py": "A = 3\n"})
    assert _planned(branch).cut, "more is reached than the bound"
    monkeypatch.setattr(CS, "run_command", lambda *_a: "")
    plan = _planned(branch)
    assert plan.scope == "full" and "cannot narrow its tests safely" in plan.why


def test_a_hub_change_keeps_its_own_order_when_this_is_switched_off(branch, monkeypatch):  # noqa: F811
    """`[ci].failed_before` is for an ordinary change, and its text says so; a hub change fills the
    bound itself with what failed before. ``new`` = 0: the file is not taken for being new."""
    _tests(branch, "often")
    git(branch, "branch", "-f", "main")
    _hub(branch, monkeypatch)
    plan = _planned(branch, "tests/test_often.py", most=2, places=0, new=0)
    assert plan.narrowed and "tests/test_often.py" in plan.tests
    assert "failed_before" not in plan.evidence()
