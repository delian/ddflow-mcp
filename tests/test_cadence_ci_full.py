"""Regression tests for B597b6f5481: `ci run --full` must record the done-task
baseline on `cadence.ran` `integration_tests`, not `"0"`, so `ddflow cadence` does
not keep `integration_tests` due forever."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pytest
from conftest import run_cli

from ddflow.api import cirun, operations
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services.schedule import count_at_last_run


@pytest.fixture(autouse=True)
def outside_a_gate(monkeypatch):
    """This suite may itself run inside the ci gate, where a run leaves the record to that gate."""
    monkeypatch.delenv(cirun.IN_GATE_ENV, raising=False)


def _complete_tasks(log: EventLog, count: int, *, start: int = 0) -> None:
    for i in range(start, start + count):
        tid = f"T{i}"
        log.append("task.added", tid, {"title": tid, "kind": "task"})
        log.append("item.completed", tid, {})


def test_ci_run_full_records_done_task_baseline_so_integration_tests_clears(repo):
    """B597b6f5481: a passing `ci run --full` must record the current done-task count
    so `integration_tests` is no longer due until another `every_tasks` tasks finish."""
    assert run_cli(repo, "init")[0] == 0
    log = EventLog(repo, "agent-test")
    _complete_tasks(log, 6)

    before = {d["cadence"]: d for d in operations.cadence(repo).data.get("due", [])}
    assert "integration_tests" in before

    out = cirun.run(repo, full=True, command="sh -c true")
    assert out.exit == 0, out.reason

    st = fold(log.read_all(), strict=False)
    last = st.cadences["integration_tests"][-1]
    assert last["evidence"].get("baseline") == 6, last
    assert count_at_last_run(st, "integration_tests", 6) == 6

    after = {d["cadence"]: d for d in operations.cadence(repo).data.get("due", [])}
    assert "integration_tests" not in after, after

    _complete_tasks(log, 4, start=6)  # 10 total: 4 since last run (< 5)
    still_clear = {d["cadence"]: d for d in operations.cadence(repo).data.get("due", [])}
    assert "integration_tests" not in still_clear, still_clear

    _complete_tasks(log, 1, start=10)  # 11 total: 5 since last run (>= 5)
    due_again = {d["cadence"]: d for d in operations.cadence(repo).data.get("due", [])}
    assert due_again["integration_tests"]["since"] == 5


def test_cadence_ran_records_baseline_in_evidence(repo):
    """`ddflow cadence --ran <count-pass>` records `evidence.baseline` beside `result`."""
    assert run_cli(repo, "init")[0] == 0
    log = EventLog(repo, "agent-test")
    _complete_tasks(log, 3)

    out = operations.cadence(repo, ran="integration_tests", note="manual run")
    assert out.exit == 0, out.reason

    st = fold(log.read_all(), strict=False)
    last = st.cadences["integration_tests"][-1]
    assert last["evidence"].get("baseline") == 3
    assert count_at_last_run(st, "integration_tests", 3) == 3


def test_count_at_last_run_reads_evidence_baseline_and_falls_back_to_result():
    st = NS(
        cadences={
            "integration_tests": [{"result": "passed", "evidence": {"baseline": 10}}],
            "dedupe_sweep": [{"result": "7", "evidence": {"note": "legacy"}}],
            "bad_baseline": [{"result": "7", "evidence": {"baseline": "bad"}}],
            "bool_baseline": [{"result": "7", "evidence": {"baseline": True}}],
            "above_current": [{"result": "15", "evidence": {"baseline": 15}}],
        }
    )
    assert count_at_last_run(st, "integration_tests", 12) == 10
    assert count_at_last_run(st, "dedupe_sweep", 12) == 7
    assert count_at_last_run(st, "bad_baseline", 12) == 0
    assert count_at_last_run(st, "bool_baseline", 12) == 0
    assert count_at_last_run(st, "above_current", 10) == 0


def test_phase_suite_run_and_stands_record_done_task_baseline(repo, monkeypatch):
    """Phase-close full-suite run and delta revalidation record the done-task baseline."""
    from ddflow.api.lifecycle.complete import checks
    from ddflow.config import Config
    from ddflow.infra import worktree as W

    assert run_cli(repo, "init")[0] == 0
    log = EventLog(repo, "agent-test")
    log.append("phase.added", "P0", {"title": "P0"})
    _complete_tasks(log, 6)
    log.append("task.added", "P0.T1", {"title": "P0.T1", "kind": "task", "parent": "P0"})
    log.append("worktree.merged", "P0.T1", {"sha": "abc", "kind": "task"})
    log.append("item.completed", "P0.T1", {})
    st = fold(log.read_all(), strict=False)
    cfg = Config.load(repo)
    cfg.schedule.phase_full_suite = "run"

    monkeypatch.setattr(checks.CI, "run", lambda *a, **kw: NS(ok=True, reason=""))
    assert checks._phase_suite(repo, cfg, log, st, st.items["P0"], "agent-test") == ""
    after_phase = {d["cadence"]: d for d in operations.cadence(repo).data.get("due", [])}
    assert "integration_tests" not in after_phase, after_phase
    st_phase = fold(log.read_all(), strict=False)
    assert st_phase.cadences["integration_tests"][-1]["evidence"]["baseline"] == 7

    # Revalidation (_stands) also records the updated done-task baseline (8).
    _complete_tasks(log, 1, start=6)
    head = W.rev(repo, "HEAD")
    monkeypatch.setattr(checks.RV, "assess", lambda *a, **kw: NS(kind=checks.RV.STANDS, note="ok"))
    assert checks._stands(repo, cfg, log)(head) == "ok"
    st2 = fold(log.read_all(), strict=False)
    assert st2.cadences["integration_tests"][-1]["evidence"]["baseline"] == 8
    assert count_at_last_run(st2, "integration_tests", 8) == 8
