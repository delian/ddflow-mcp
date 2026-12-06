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

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_any2any_acceptance import WORKERS, _clean_env, proj  # noqa: F401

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
