"""B2fdc79eed6: an approved skip shows its approval and the failure counts."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.core.handlers.asks import asks_of
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import approval as AP


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


@pytest.mark.parametrize(
    ("baseline", "known_red"),
    [
        (
            {
                "red": True,
                "still_failing": ["tests/a.py::test_a", "tests/b.py::test_b"],
            },
            "2 known red",
        ),
        (
            {"red": False, "ids": ["old-a", "old-b", "old-c"], "still_failing": []},
            "0 known red",
        ),
    ],
    ids=["two_known_red", "zero_known_red"],
)
def test_b2fdc79eed6_show_and_gate_status_name_the_approval_and_counts(repo, baseline, known_red):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--globs", "t.py")
    EventLog(repo, "probe").append(
        "gate.failed",
        "T1",
        {
            "gate": "critic",
            "by": "model",
            "reason": "baseline-red failures",
            "evidence": {
                "failed_tests": ["tests/a.py::test_a", "tests/b.py::test_b"],
                "failed_tests_more": 1,
                "baseline": baseline,
            },
        },
    )

    skip = ("gate", "skip", "T1", "critic", "--reason", "known baseline failures")
    refused = run_cli(repo, *skip, agent="bot")
    assert refused[0] == 3, refused
    found = re.search(r"approval (Q[0-9a-f]+)", refused[2])
    assert found, refused[2]
    approval = found.group(1)
    state = fold(EventLog(repo, "probe").read_all(), strict=False)
    digest = asks_of(state)[approval]["digest"]
    assert run_cli(repo, "approvals", "approve", approval, "--digest", digest[:12])[0] == 0
    assert run_cli(repo, *skip, "--approval", approval, agent="bot")[0] == 0

    for args in (("show", "T1"), ("gate", "status", "T1")):
        code, out, err = run_cli(repo, *args)
        text = out + err
        assert code == 0, text
        assert f"skipped under approval {approval} (3 failed, {known_red})" in text, text
