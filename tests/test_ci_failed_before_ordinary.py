"""CI-failed-before-for-ordinary-changes: the files nearest by import miss what an ordinary change breaks
far away. Of 36 red mains on record with one known culprit, today's order runs a failing file for 20.
With a fifth of the budget on top, for the files that failed most often before, it is 27. Past the
budget the nearest half stays. A change whose tests all ran still counts as tested."""

from __future__ import annotations

from types import SimpleNamespace as NS

import pytest
from helpers import git
from test_ci_hub_deferral import _tests
from test_deferred_gates import _cfg, _write, branch, stubs  # noqa: F401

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
    assert FF.beside(sel, OFTEN, [], 10, (), False) == (["a", "b"], ["often0", "often1"])


def test_over_the_budget_the_nearest_half_stays():
    near = [f"n{9 - n}" for n in range(10)] + ["far"]
    kept, often = FF.beside(_sel(near, budget=10), OFTEN, [], 10, (), True)
    assert kept == ["n5", "n6", "n7", "n8", "n9"], "the nearest, not the first by name"
    assert often == ["often0", "often1"]


def test_a_changed_or_declared_test_is_never_dropped():
    near = [f"n{n}" for n in range(10)] + ["far"]
    kept, _ = FF.beside(_sel(near, budget=10, top=["n9"]), OFTEN, [], 10, (), True)
    assert kept == ["n0", "n1", "n2", "n3", "n4", "n9"]


def test_a_reached_test_that_failed_often_is_taken_for_that():
    near = [f"n{n}" for n in range(10)] + ["far"]
    got = FF.beside(_sel(near, budget=10), ["n0", "far", "n8"], [], 10, (), True)
    assert got == (["n0", "n1", "n2", "n3", "n4"], ["far", "n8"])


def test_a_short_history_gives_up_no_near_test():
    near = [f"n{n}" for n in range(10)] + ["far"]
    sel = _sel(near, budget=10)
    assert FF.beside(sel, ["often1"], [], 10, (), True) == (near[:10], ["often1"])
    assert FF.beside(sel, [], [], 10, (), True) == (near[:10], [])


def test_what_a_guard_runs_and_what_is_gone_takes_no_place():
    got = FF.beside(
        _sel(["a"], budget=10), ["guard", "deleted", "a", *OFTEN], [], 10, {"guard"}, False
    )
    assert got == (["a"], ["often0", "often1"])


def test_every_fifth_place_is_for_a_test_added_lately():
    _, often = FF.beside(_sel(["a"], budget=25), OFTEN, ["gone", "new"], 25, (), False)
    assert often == [*OFTEN[:4], "new"]


def test_new_tests_alone_are_no_history():
    """A project that never recorded a failure gets the run it always got."""
    sel = _sel([f"n{n}" for n in range(25)] + ["far"], budget=25)
    paths = [t.path for t in sel.tests]
    assert FF.beside(sel, [], ["new"], 25, (), True) == (paths, [])
    assert FF.beside(sel, ["often1"], ["new"], 25, (), True) == (paths, ["often1"])


@pytest.mark.parametrize("budget, neutral", [(0, False), (4, False), (10, True)])
def test_nothing_is_added_without_a_bound_or_for_a_change_of_layout(budget, neutral):
    sel = _sel(["a"], budget=budget or 9, neutral=neutral)
    assert FF.beside(sel, OFTEN, [], budget, (), False) == (["a"], [])


def _planned(repo, *before: str, most: int = 5):
    cfg = _cfg(repo, guards=("tests/test_guard.py",))
    cfg.gates.unit_tests_max_files = most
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
    assert DO.settle_deferred("passed", ev) == ("passed", "")


def test_over_the_budget_the_record_counts_what_it_reached_and_left(branch):  # noqa: F811
    names = [f"user{n}" for n in range(8)]
    _tests(branch, "often")
    use = "from pkg import mod\ndef test_x():\n    assert mod.A\n"
    _write(branch, {f"tests/test_{n}.py": use for n in names})
    git(branch, "branch", "-f", "main")
    _write(branch, {"pkg/mod.py": "A = 3\n"})
    plan = _planned(branch, "tests/test_often.py")
    ev = plan.evidence()
    assert plan.tests[-1] == "tests/test_often.py" and ev["selected"] == 3, plan.why
    assert ev["reached"] - ev["cut"] == 2 and plan.deferred
    assert not set(plan.tests) & set(ev["cut_tests"])
    outcome, reason = DO.settle_deferred("passed", ev)
    assert outcome == "partial" and f"{ev['reached']} test file(s) reached, 2 run" in reason


def test_the_selection_says_which_test_is_nearest(branch):  # noqa: F811
    _write(branch, {"pkg/mod.py": "A = 3\n", "tests/test_zz.py": "def test_z():\n    pass\n"})
    sel = select(branch, "main", max_files=1)
    assert sel.near[0] == "tests/test_zz.py", "a changed test comes before one that imports"
    assert set(sel.near) == {t.path for t in (*sel.tests, *sel.cut)}
