"""B143e8471a4: disabling automatic baseline-red acceptance supersedes older evidence."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from approvals_policy_support import _only_unavailable_repo, _state
from conftest import run_cli

from ddflow.config import Config
from ddflow.infra.log import EventLog
from ddflow.services import gate_accept as GA


def _auto_accepted_partial(repo) -> None:
    _only_unavailable_repo(repo, "partial")
    EventLog(repo, "ddflow-gate-run").append(
        "gate.partial",
        "T1",
        {
            "gate": "unit_tests",
            "by": "ddflow",
            "reason": "baseline-red: tests/t.py::test_x, bug B1",
            "evidence": {
                "baseline": {
                    "red": True,
                    "base": "main",
                    "ids": ["tests/t.py::test_x"],
                    "auto": {
                        "accepted": True,
                        "ids": ["tests/t.py::test_x"],
                        "why": "all failures were measured on the base",
                    },
                }
            },
        },
    )


def test_b143e8471a4_turning_auto_off_invalidates_an_older_auto_acceptance(repo):
    _auto_accepted_partial(repo)
    state = _state(repo)
    assert GA.accepted(state, state.items["T1"], "unit_tests", Config.load(repo)).ok

    run_cli(repo, "config", "gates.baseline_red_auto", "off")
    code, out, err = run_cli(
        repo, "complete", "T1", "--model", "moonshotai/Kimi-K3.1-Pro", agent="bot"
    )

    assert code == 3, (out, err)
    assert "ddflow approve" in out + err
    assert "baseline_red_auto is off" in out + err
    assert "Do NOT request an approval" not in out + err
    assert "ddflow approvals request approve.partial --item T1 --target unit_tests" in out + err
    assert _state(repo).items["T1"].state != "done"


def test_b143e8471a4_current_auto_acceptance_still_settles_while_enabled(repo):
    _auto_accepted_partial(repo)

    code, out, err = run_cli(
        repo, "complete", "T1", "--model", "moonshotai/Kimi-K3.1-Pro", agent="bot"
    )

    assert code == 0, (out, err)
    assert _state(repo).items["T1"].state == "done"


def test_b143e8471a4_no_prior_acceptance_is_not_described_as_superseded():
    from types import SimpleNamespace

    from ddflow.services import merge_force as MF

    it = SimpleNamespace(
        gates={
            "unit_tests": SimpleNamespace(
                evidence={"baseline": {"red": True, "ids": ["tests/t.py::test_x"]}}
            )
        }
    )
    cfg = SimpleNamespace(gates=SimpleNamespace(baseline_red_auto="off"))

    assert MF.why_not_accepted(it, ["unit_tests"], cfg)["unit_tests"] == MF.NO_REASON
