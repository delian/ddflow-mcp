"""P-agent-parity.suite: the scenario, every launchable agent x every playable step, FAKE agents only.

The suite fails when a step's outcome is ``failed`` (the event log disagreed). A step the fake cannot
play for an agent is ``not-run`` with its reason: never a pass. When DDFLOW_PARITY_RUNS_OUT names a
file, the outcomes are written there for ``scripts/ci/agent-parity --runs``.
FALSIFIER: a step that asserts nothing (play returns fake-run for a lane that never started)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import _wait
from test_any2any_acceptance import WORKERS, Proj, _clean_env, proj  # noqa: F401

from agent_parity import scenario as S
from ddflow.views import parity as P

OUT = "DDFLOW_PARITY_RUNS_OUT"


def test_every_played_step_is_a_step_of_the_report():
    assert set(S.PLAYED) <= set(P.step_ids())


@pytest.mark.parametrize("step", S.PLAYED)
@pytest.mark.parametrize("worker", WORKERS)
def test_the_step_is_played_through_the_launcher(proj, worker, step):  # noqa: F811
    state, note = S.play(proj, worker, step)
    out = os.environ.get(OUT)
    if out:  # written before the assertions: a failed cell is reported, not dropped
        with open(out, "a") as f:
            f.write(
                json.dumps({"agent": worker, "step": step, "state": state, "note": note}) + "\n"
            )
    assert state != P.FAILED, note
    assert state in (P.FAKE_RUN, P.NOT_RUN), state
    if state == P.NOT_RUN:
        assert note, "a not-run step names why"


def test_a_failed_assertion_is_a_failed_cell_not_a_pass(proj):  # noqa: F811
    S._STEPS["__never__"] = lambda p, w: (_ for _ in ()).throw(AssertionError("log disagrees"))
    try:
        assert S.play(proj, "claude", "__never__")[0] == P.FAILED
    finally:
        del S._STEPS["__never__"]


# --- the quota step waits for what the stream says, never for a time (Bae094e6ff3) ----------------


class LateLane(Proj):
    """A lane on a loaded host, with no process: the clock is virtual, one status call costs 4 s,
    ``events`` are what one status call shows after another (the last one stays), and the budget
    stop lands at ``ends_at``."""

    def __init__(self, tmp_path, monkeypatch, events, ends_at=float("inf")):
        super().__init__(tmp_path, tmp_path)
        self.clock, self.events, self.ends_at, self.resumed = 0.0, events, ends_at, 0
        monkeypatch.setattr(
            _wait, "time", SimpleNamespace(monotonic=lambda: self.clock, sleep=self._pass)
        )
        monkeypatch.setattr(_wait, "slow_factor", lambda: 1.0)

    def _pass(self, seconds):
        self.clock += seconds

    def templates(self, *pairs):
        pass

    def start(self, worker, master_agent="", item="X-1"):
        return "lane-1"

    def spawn(self, *argv, agent=""):
        if argv[0] == "resume":
            self.resumed += 1
        return 0, {}, ""

    def status(self, lane):
        self._pass(4.0)
        state = "ended" if self.clock >= self.ends_at else "running"
        shown = self.events.pop(0) if len(self.events) > 1 else self.events[0]
        return {"state": state, "events": shown, "resumes": self.resumed}

    def ended(self, lane):
        return [{"class": "budget_stopped"}] if self.clock >= self.ends_at else []


def _event(name, **fields):
    return {"event": name, "fields": fields}


def test_a_budget_stop_that_lands_late_is_still_played(tmp_path, monkeypatch):
    late = LateLane(tmp_path, monkeypatch, [[_event("usage", tokens=7, cost=5.0)]], ends_at=100.0)
    assert S.play(late, "kilo", "quota-pause-resume") == (P.FAKE_RUN, "")
    assert late.resumed == 1


def test_prose_seen_before_the_usage_is_not_a_token_only_stream(tmp_path, monkeypatch):
    prose = _event("settled", text="working")
    seen = [[prose], [prose, _event("usage", tokens=7, cost=5.0)]]
    late = LateLane(tmp_path, monkeypatch, seen, ends_at=30.0)
    assert S.play(late, "kilo", "quota-pause-resume") == (P.FAKE_RUN, "")


@pytest.mark.parametrize("name", ["usage", "settled"])
def test_a_token_only_stream_is_not_run_as_soon_as_it_says_so(tmp_path, monkeypatch, name):
    lane = LateLane(tmp_path, monkeypatch, [[_event(name, tokens=50_000_000)]])
    assert S.play(lane, "hermes", "quota-pause-resume")[0] == P.NOT_RUN
    assert lane.clock < 16, "waited for a time although the stream had already answered"


def test_a_budget_stop_that_never_comes_is_a_failed_cell(tmp_path, monkeypatch):
    lane = LateLane(tmp_path, monkeypatch, [[_event("usage", tokens=7, cost=5.0)]])
    state, note = S.play(lane, "kilo", "quota-pause-resume")
    assert state == P.FAILED and "budget stop" in note, note
