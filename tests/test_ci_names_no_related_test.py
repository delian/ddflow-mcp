"""B-partial-hides-that-no-related-test-ran: a change to a hub module merged on a ci that had run the
guards alone. It read as any partial, "the tests it could name" passed, and the record said reached 0
and cut 0, while the change reached 620 test files. Main went red on 36 tests."""

from __future__ import annotations

import pytest
from test_deferred_gates import _cfg, _plan, _write, branch, stubs  # noqa: F401

from ddflow.services import ci_scope as CS
from ddflow.services.ci import failed_first as FF
from ddflow.services.gates import deferred_outcome as DO


def _hub(repo, monkeypatch):
    """pkg/mod.py is a hub (one importer is enough here); two tests import it, and none is a guard."""
    limits = CS.limits
    monkeypatch.setattr(CS, "limits", lambda cfg: {**limits(cfg), "hub_importers": 1})
    test = "from pkg import mod\n\ndef test_b():\n    assert mod.A\n"
    _write(repo, {"tests/test_b.py": test, "tests/test_guard.py": "def test_g():\n    pass\n"})
    _write(repo, {"pkg/mod.py": "A = 2\n"})


@pytest.fixture(autouse=True)
def _nothing_can_be_chosen(monkeypatch):
    """What a run says then; which tests it does choose is `test_ci_hub_deferral.py`."""
    monkeypatch.setattr(FF, "choose", lambda *_a: [])


def _said(plan) -> str:
    outcome, reason = DO.settle_deferred("passed", plan.evidence())
    assert outcome == "partial"
    return reason


@pytest.mark.parametrize("guards", [("tests/test_guard.py",), ("tests/test_mod.py",)])
def test_a_hub_change_says_that_no_test_was_chosen_for_it(branch, monkeypatch, guards):  # noqa: F811
    _hub(branch, monkeypatch)
    plan = _plan(branch, _cfg(branch, guards=guards))
    assert plan.deferred and not plan.tests, plan.why
    ev = plan.evidence()
    left = {"tests/test_b.py", "tests/test_mod.py"} - set(guards)
    assert left <= set(ev["cut_tests"]), ev
    assert ev["cut"] == ev["reached"] - 1, "the guard is one of the files it reaches"
    assert "a hub module changed" in ev["unchosen"]
    reason = _said(plan)
    head = reason[:200]  # what the report keeps
    assert head.startswith("NO TEST WAS CHOSEN FOR THIS CHANGE")
    assert f"of {ev['reached']} test file(s) it reaches, {ev['cut']} did not run and 1 ran" in head
    assert "tests it could name" not in reason and "at the budget" not in reason, reason
    assert DO.GO_ON in reason  # nobody is sent to start the whole suite


def test_so_does_a_change_of_test_infrastructure(branch):  # noqa: F811
    _write(branch, {"tests/conftest.py": "X = 1\n", "tests/test_guard.py": "def test_g(): pass\n"})
    plan = _plan(branch, _cfg(branch, guards=("tests/test_guard.py",)))
    ev = plan.evidence()
    assert ev["reached"] >= 1 and "tests/test_mod.py" in ev["cut_tests"], ev
    assert _said(plan).startswith("NO TEST WAS CHOSEN FOR THIS CHANGE")


def test_guards_that_are_all_the_change_reaches_leave_nothing_out(branch, monkeypatch):  # noqa: F811
    _hub(branch, monkeypatch)
    every = ("tests/test_b.py", "tests/test_guard.py", "tests/test_mod.py")
    plan = _plan(branch, _cfg(branch, guards=every))
    assert plan.deferred and plan.evidence()["cut"] == 0, plan.why
    assert "of 3 test file(s) it reaches, 0 did not run and 3 ran with the checks" in _said(plan)


def test_a_run_that_chose_related_tests_says_no_such_thing(branch):  # noqa: F811
    _write(branch, {"pkg/mod.py": "A = 2\n"})
    plan = _plan(branch, _cfg(branch, guards=()))
    assert plan.tests == ["tests/test_mod.py"] and "unchosen" not in plan.evidence(), plan.why


def test_an_old_record_and_a_cut_at_the_budget_keep_their_words():
    assert DO.settle_deferred("passed", {"deferred": True}) == ("partial", DO.REASON)
    cut = {"deferred": True, "reached": 5, "cut": 2}
    assert "2 cut at the budget" in DO.settle_deferred("passed", cut)[1]
