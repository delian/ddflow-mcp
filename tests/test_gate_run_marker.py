"""B-gate-run-marker-omits-suite-wait: `ddflow gate run`'s started-marker covers the wait for
the host suite slot, so a lane whose gate is still queued is not stopped as idle."""

from __future__ import annotations

import time

import pytest
from conftest import run_cli
from helpers import git as _git
from whole_suite_asked import whole_suite_asked  # noqa: F401 -- autouse, by import

from ddflow.api import gates as A
from ddflow.api.gates import _run as R
from ddflow.services.gates import running as RUN
from ddflow.services.lanes import watchdog as W

SUITE_WAIT_S = 600
TIMEOUT_S = 120


class _Seen(Exception):
    pass


def _marker_during_gate_run(repo, monkeypatch, command: str, timeout_s: int = TIMEOUT_S):
    """``gate run T1 unit_tests`` with ``command``, stopped at the point where the command
    would start (it is never run): the run's started-marker as it stood then."""
    monkeypatch.delenv("DDFLOW_IN_GATE", raising=False)
    run_cli(repo, "init")
    for key, value in (
        ("gate.unit_tests.command", command),
        ("gate.unit_tests.timeout_s", str(timeout_s)),
        ("ci.suite_wait_s", str(SUITE_WAIT_S)),
    ):
        code, out, err = run_cli(repo, "config", "--set", key, value)
        assert code == 0, out + err
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "a.py")
    code, out, err = run_cli(repo, "claim", "T1")
    assert code == 0, out + err
    seen: dict = {}

    def probe(*_a, **_kw):
        (seen["marker"],) = RUN.live_runs(repo, "T1")
        # past the gate's own timeout, still inside the two suite waits
        late = time.time() + timeout_s + 2 * SUITE_WAIT_S - 30
        seen["busy_late"] = W.item_busy(repo, "T1", lambda: late)()
        raise _Seen

    monkeypatch.setattr(R, "_guarded", probe)
    try:
        out = A.run(repo, "T1", "unit_tests", force=True, reason="test fixture")
    except _Seen:
        return seen
    raise AssertionError(f"the run stopped before its command: {out.exit} {out.reason} {out.data}")


@pytest.mark.parametrize("command", ["pytest -q", "ddflow ci run"])
def test_a_queueing_gates_marker_covers_both_suite_waits(repo, monkeypatch, command):
    """The whole suite queues in the gate itself; a nested `ci run` queues inside it."""
    seen = _marker_during_gate_run(repo, monkeypatch, command)
    assert seen["marker"].expected_s == TIMEOUT_S + 2 * SUITE_WAIT_S
    assert seen["busy_late"] is True


def test_a_gate_that_never_queues_keeps_its_own_timeout(repo, monkeypatch):
    seen = _marker_during_gate_run(repo, monkeypatch, "echo lint")
    assert seen["marker"].expected_s == TIMEOUT_S
    assert seen["busy_late"] is False


def test_an_unlimited_queueing_gate_still_covers_the_suite_waits(repo, monkeypatch):
    """The run has no bound, its wait in the queue does."""
    seen = _marker_during_gate_run(repo, monkeypatch, "pytest -q", timeout_s=0)
    assert seen["marker"].expected_s == 2 * SUITE_WAIT_S
    assert seen["busy_late"] is True


def test_an_unlimited_gate_that_never_queues_keeps_an_unknown_duration(repo, monkeypatch):
    seen = _marker_during_gate_run(repo, monkeypatch, "echo lint", timeout_s=0)
    assert seen["marker"].expected_s == 0
