"""One place for each thing the deferred run did twice (B-deferred-run-duplication).

The due decision, the unit_tests command and runner, the suite-idle test and the verdict that
could not tell are each one function the callers share. Nothing here names a language: the suite
is whatever `[test_runner]` reads.
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace as NS

from conftest import run_cli

from ddflow.config import Config
from ddflow.services import deferred as D
from ddflow.services.ci import deferred_run as DR


def test_the_due_decision_is_one_function_both_callers_use(tmp_path):
    store = D.Store(tmp_path / "d.json")
    store.add(D.Request("T1", "a" * 40, 1.0))
    assert DR.due_now(store, now=1000.0, interval_s=60, max_wait_s=0, idle=True) == D.due(
        now=1000.0,
        requests=store.requests(),
        last_start=0.0,
        interval_s=60,
        max_wait_s=0,
        idle=True,
        last_unavailable=0.0,
        last_end=0.0,
    )
    for fn in (DR.tick, DR.start_if_due):
        assert "D.due(" not in inspect.getsource(fn), fn.__name__  # no private copy of the state


def test_the_suite_command_and_runner_are_resolved_once(repo):
    run_cli(repo, "init")
    run_cli(repo, "config", "gate.unit_tests.command", "pytest -q")
    cfg = Config.load(repo)
    suite = DR.suite_of(repo, cfg)
    assert suite.command == "pytest -q" and suite.runner is not None
    run_cli(repo, "config", "gate.unit_tests.command", "make nothing-reads-this")
    assert DR.suite_of(repo, Config.load(repo)).runner is None  # a suite nothing reads


def test_the_suite_is_idle_when_nothing_runs_or_waits(monkeypatch):
    monkeypatch.setattr(DR.SL, "running", lambda cfg: ([], []))
    assert DR.suite_idle(NS()) is True
    monkeypatch.setattr(DR.SL, "running", lambda cfg: ([1], []))
    assert DR.suite_idle(NS()) is False
    monkeypatch.setattr(DR.SL, "running", lambda cfg: ([], [1]))
    assert DR.suite_idle(NS()) is False


def test_every_verdict_that_could_not_tell_is_built_one_way():
    items = {"T1": D.AWAITING}
    got = D._unavailable(items, "why", suspects=("T1",), evidence={"e": 1})
    assert got == D.Verdict(D.UNAVAILABLE, items, why="why", suspects=("T1",), evidence={"e": 1})
    assert "UNAVAILABLE, items" not in inspect.getsource(D.run_full)
