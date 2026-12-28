"""After a ci that left tests to the scheduled whole-suite run, nothing tells the agent to run ci, or the
whole suite, again (Bccb3adbd24). A lane that saw `next = ci` and the ci instructions, `--full` among
them, then ran `ddflow ci run --full` against its brief."""

from __future__ import annotations

import pytest
from _templates import installed_project
from conftest import run_cli

from ddflow.infra.log import EventLog
from ddflow.services import pytest_guard as PG
from ddflow.services.gates import deferred_outcome as DO

SCOPE = {"scope": "selected", "deferred": True, "reached": 177, "selected": 114, "cut": 63}


@pytest.fixture
def item(repo):
    """T1 with a required ci; its result is recorded as `gate run` records one."""
    installed_project(repo)
    run_cli(repo, "workflow", "pipeline", "task", "implement,ci,unit_tests,merge")
    run_cli(repo, "config", "--set", "gates.required", "ci,unit_tests,merge")
    run_cli(repo, "task", "add", "T1", "--title", "T1", "--globs", "a.py")
    run_cli(repo, "claim", "T1", "--no-worktree")
    run_cli(repo, "gate", "record", "T1", "implement", "--outcome", "passed")

    def ran(gate: str, evidence: dict) -> None:
        EventLog(repo, "ddflow-gate-run").append(
            "gate.partial",
            "T1",
            {"gate": gate, "by": "ddflow", "reason": DO.cut_reason(SCOPE), "evidence": evidence},
        )

    return ran


def _status(repo) -> str:
    code, out, err = run_cli(repo, "gate", "status", "T1")
    assert code == 0, err
    return out


def test_next_is_the_first_gate_still_owed_and_says_nothing_of_ci(repo, item):
    item("ci", {"ci_scope": SCOPE})
    said = _status(repo)
    assert said.startswith("T1: next = unit_tests"), said
    assert "[~] ci" in said, "partial stays partial"
    assert "Run `ddflow ci run`" not in said
    item("unit_tests", {"deferred": True})
    assert _status(repo).startswith("T1: next = merge")


def test_with_nothing_next_only_what_awaits_the_run_is_named(repo, item):
    item("ci", {"ci_scope": SCOPE})
    accepted = {"red": True, "base": "main", "ids": ["t.py::t"], "auto": {"accepted": True}}
    accepted["auto"]["ids"] = accepted["ids"]
    item("unit_tests", {"baseline": accepted})
    # and a gate the item's files do not call for
    run_cli(repo, "workflow", "gate", "smoke", "--command", "true", "--into", "task")
    code, _out, err = run_cli(repo, "config", "--set", "gate.smoke.applies_when", '["docs/**"]')
    assert code == 0, err
    run_cli(repo, "gate", "record", "T1", "merge", "--outcome", "passed")
    first = _status(repo).splitlines()[0]
    assert "not applicable" in _status(repo)
    assert first == "T1: next = — (ci left to the scheduled whole-suite run)"


def test_a_partial_ci_that_awaits_no_run_is_still_owed(repo, item):
    item("ci", {"ci_scope": {**SCOPE, "deferred": False}})
    assert _status(repo).startswith("T1: next = ci")


def test_a_gate_the_scheduled_run_does_not_record_is_still_owed(repo, item):
    """Whatever its evidence says: that run settles ci and unit_tests only."""
    run_cli(repo, "workflow", "gate", "smoke", "--command", "true", "--into", "task", "--required")
    item("ci", {"ci_scope": SCOPE})
    item("unit_tests", {"deferred": True})
    item("smoke", {"deferred": True})
    run_cli(repo, "gate", "record", "T1", "merge", "--outcome", "passed")
    assert _status(repo).startswith("T1: next = smoke")


def test_it_is_owed_again_when_no_run_is_scheduled(repo, item):
    item("ci", {"ci_scope": SCOPE})
    run_cli(repo, "config", "--set", "ci.full_suite_interval_s", "0")
    assert _status(repo).startswith("T1: next = ci")


def test_the_partial_result_says_that_nothing_more_is_to_be_run():
    for said in (DO.cut_reason(SCOPE), DO.REASON):
        assert "go on with the next gate" in said and "--full" not in said, said


def test_the_refusal_of_a_whole_suite_names_no_way_to_start_one():
    assert "ddflow tests --item" in PG.INSTEAD and "ddflow gate run <item> ci" in PG.INSTEAD
    for way in ("ddflow ci run", "run the suite once", "pytest tests/", "deliberate"):
        assert way not in PG.INSTEAD, way
