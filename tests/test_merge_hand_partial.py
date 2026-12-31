"""D-typed-results-do-not-count (B-hand-partial-lands-over-checks): a ci or unit_tests result an
agent types does not count at `ddflow merge`, and only a new run clears a failed one."""

from __future__ import annotations

import json

import pytest
from conftest import run_cli
from test_merge_unrun_checks import (  # noqa: F401 -- the fixture is autouse, by import
    _approved,
    _landed,
    _merge,
    _record,
    _setup,
    _the_shipped_default,
)

from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog


def _type(repo, gate: str, outcome: str, *more: str) -> None:
    """The agent's own words, through `ddflow gate record`."""
    code, out, err = run_cli(
        repo, "gate", "record", "T1", gate, "--outcome", outcome, "--reason", "host was busy",
        "--evidence", "4290 passed, 1 failed", *more, agent="bot",
    )  # fmt: skip
    assert code == 0, out + err


@pytest.mark.parametrize("gate", ["ci", "unit_tests"])
@pytest.mark.parametrize("more", [(), ("--command", "pytest -q", "--exit-code", "0")])
def test_a_typed_partial_is_no_result(repo, gate, more):
    _setup(repo)
    _record(repo, ci="passed", unit_tests="passed")
    _type(repo, gate, "partial", *more)
    code, said = _merge(repo)
    assert code == 3 and f"{gate} partial, typed by hand" in said, said
    assert f"ddflow gate run T1 {gate}" in said and not _landed(repo), said


def test_a_runs_partial_that_awaits_the_scheduled_suite_still_lands(repo):
    _setup(repo)
    _record(repo, ci="partial", unit_tests="partial")
    code, said = _merge(repo)
    assert code == 0 and _landed(repo), said


def test_an_approval_lands_a_typed_partial_that_hides_no_failure(repo):
    _setup(repo)
    _record(repo, ci="passed")
    _type(repo, "unit_tests", "partial")
    code, said = _merge(repo, "--force", "--approval", _approved(repo))
    assert code == 0 and _landed(repo), said


@pytest.mark.parametrize("typed", [["unavailable"], ["partial"], ["partial", "unavailable"]])
def test_a_typed_result_over_a_failed_ci_opens_no_way_past_it(repo, typed):
    """The operator's rule: nothing overrides a failed ci. Typing `unavailable` over it did."""
    _setup(repo)
    _record(repo, ci="unavailable", unit_tests="passed")
    ask = _approved(repo)
    _record(repo, ci="failed")
    for outcome in typed:
        _type(repo, "ci", outcome)
    for more in ((), ("--force", "--approval", ask), ("--force", "--approval", "request")):
        code, said = _merge(repo, *more)
        assert code == 3 and "ci failed, and was then recorded" in said, said
        assert "no approval lands it" in said, said
    code, out, err = run_cli(repo, "merge", "T1", "--force")  # nor does a person's --force
    assert code == 3 and "no approval lands it" in out + err, out + err
    assert list(asks_of(fold(EventLog(repo).read_all(), strict=False))) == [ask]
    assert not _landed(repo)


@pytest.mark.parametrize("times", [1, 3])
def test_a_run_that_could_not_judge_the_code_clears_no_failure(repo, times):
    """The coordinator, 2026-12-31: a failed ci could be got past by a run that never judged it."""
    _setup(repo)
    _record(repo, ci="unavailable", unit_tests="passed")
    ask = _approved(repo)
    _record(repo, ci="failed")
    for _ in range(times):
        _record(repo, ci="unavailable")
    for more in ((), ("--force", "--approval", ask), ("--force", "--approval", "request")):
        code, said = _merge(repo, *more)
        assert code == 3 and "the run after it could not judge the code" in said, said
        # never a dead end: run it again, and what to do when it cannot run at all
        assert "`ddflow gate run T1 ci` again" in said and "no approval lands it" in said, said
        assert "`ddflow gate status T1` has the reason" in said and "the operator" in said, said
    assert not _landed(repo)


def test_an_unavailable_ci_that_hides_no_failure_keeps_its_approval_route(repo):
    _setup(repo)
    _record(repo, ci="passed", unit_tests="passed")
    _record(repo, ci="unavailable")
    code, said = _merge(repo, "--force", "--approval", _approved(repo))
    assert code == 0 and _landed(repo), said


def test_it_holds_with_the_setting_off(repo):
    """`[merge].checks = []` turns the check for a result off, not the rule about a failed ci."""
    _setup(repo, merge="checks = []")
    _record(repo, ci="failed", unit_tests="passed")
    _type(repo, "ci", "unavailable")
    code, said = _merge(repo)
    assert code == 3 and "ci failed" in said and not _landed(repo), said


@pytest.mark.parametrize("outcome", ["passed", "partial"])
def test_a_new_run_clears_the_failure(repo, outcome):
    _setup(repo)
    _record(repo, ci="failed", unit_tests="passed")
    _type(repo, "ci", "unavailable")
    _record(repo, ci=outcome)
    code, said = _merge(repo)
    assert code == 0 and _landed(repo), said


def test_a_typed_result_over_a_failed_unit_tests_says_what_it_hides(repo):
    _setup(repo)
    _record(repo, ci="passed", unit_tests="failed")
    _type(repo, "unit_tests", "partial")
    code, said = _merge(repo)
    assert code == 3 and "unit_tests failed, and was then recorded partial by hand" in said, said
    code, said = _merge(repo, "--force", "--approval", _approved(repo))
    assert code == 0, said
    (forced,) = [e for e in EventLog(repo).read_all() if e.kind == "merge.forced"]
    assert "unit_tests=failed" in json.dumps(forced.data["unmet_gates"])
