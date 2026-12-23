"""B311d5dcb32: a `ddflow ci run` is registered as work in flight, as `gate run` and a review
are, so the lane supervisor does not stop a headless lane waiting on it as idle."""

from __future__ import annotations

import time

from conftest import run_cli
from helpers import git as _git
from test_ci_gate import _item_with_ci

from ddflow.api import cirun as A
from ddflow.services.gates import running as RUN
from ddflow.services.lanes import watchdog as W


def _during(repo, monkeypatch, **kwargs):
    """``ci run`` with ``kwargs``; what the lane supervisor and the marker registry saw while
    the command was running."""
    seen: dict = {}
    real = A.CI.run

    def probe(*a, **kw):
        seen["busy"] = W.item_busy(repo, "T1", time.time)()
        seen["runs"] = RUN.live_runs(repo, "T1")
        return real(*a, **kw)

    monkeypatch.setattr(A.CI, "run", probe)
    out = A.run(repo, **kwargs)
    assert out.exit == 0, (out.reason, out.data)
    return seen


def test_an_items_ci_run_keeps_its_lane_busy_while_it_runs(repo, monkeypatch):
    _item_with_ci(repo, monkeypatch)
    seen = _during(repo, monkeypatch, ref="T1")
    assert seen["busy"] is True
    assert [m.gate for m in seen["runs"]] == ["ci"]
    assert RUN.live_runs(repo, "T1") == [], "the marker ends with the run"


def test_the_expected_duration_covers_both_suite_waits_and_the_run(repo, monkeypatch):
    """`suitelock.hold` waits `suite_wait_s` in line and, at the head, `suite_wait_s` afresh."""
    _item_with_ci(repo, monkeypatch)
    cfg = A.status.__globals__["_load"](repo, "")[1]
    (marker,) = _during(repo, monkeypatch, ref="T1", timeout_s=120)["runs"]
    assert marker.expected_s == 120 + 2 * cfg.ci.suite_wait_s


def test_a_negative_suite_wait_does_not_shorten_the_run(tmp_path):
    from types import SimpleNamespace as NS

    from ddflow.api import cirun_marker as M

    cfg = NS(ci=NS(timeout_s=120, suite_wait_s=-500, full_suite_max_wait_s=0))
    with M.in_flight(tmp_path, cfg, "T1", "", None, None, True, lambda *_: ""):
        (marker,) = RUN.live_runs(tmp_path, "T1")
        assert marker.expected_s == 120


def test_a_run_that_records_no_gate_is_busy_but_not_the_ci_gates_run(repo, monkeypatch):
    """A killed run's marker is swept into `unavailable` for the gate it names: a `--command`
    run records none, so it must not name `ci`."""
    _item_with_ci(repo, monkeypatch)
    seen = _during(repo, monkeypatch, ref="T1", command="true")
    assert seen["busy"] is True
    assert [m.gate for m in seen["runs"]] == ["ci-run-unrecorded"]


def test_a_run_of_a_commit_that_is_no_item_keeps_the_holders_item_busy(repo, monkeypatch):
    _item_with_ci(repo, monkeypatch, agent="worker")
    head = _git(repo, "rev-parse", "HEAD").strip()
    seen = _during(repo, monkeypatch, ref=head, agent="worker")
    assert seen["busy"] is True
    assert [m.gate for m in seen["runs"]] == ["ci-run-unrecorded"]


def test_a_run_nested_in_a_gate_command_registers_nothing(repo, monkeypatch):
    _item_with_ci(repo, monkeypatch)
    monkeypatch.setenv(A.IN_GATE_ENV, "ci")
    assert _during(repo, monkeypatch, ref="T1")["runs"] == []


def test_the_marker_ends_with_a_run_that_raises(repo, monkeypatch):
    _item_with_ci(repo, monkeypatch)

    def boom(*a, **kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(A.CI, "run", boom)
    try:
        A.run(repo, ref="T1")
    except RuntimeError:
        pass
    assert RUN.live_runs(repo, "T1") == []


def test_a_live_ci_run_does_not_refuse_gate_run_ci(repo, monkeypatch):
    """The `ci run` marker is a liveness mark, not the twin lock of `gate run`."""
    _item_with_ci(repo, monkeypatch)
    seen: dict = {}
    real = A.CI.run

    def probe(*a, **kw):
        seen["gate"] = run_cli(repo, "gate", "run", "T1", "ci")
        return real(*a, **kw)

    monkeypatch.setattr(A.CI, "run", probe)
    A.run(repo, ref="T1", command="true")
    assert "already running" not in "".join(map(str, seen["gate"]))
