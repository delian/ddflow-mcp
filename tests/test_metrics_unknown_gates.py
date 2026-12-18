"""B6c0b4f077e: historical non-gate ids do not masquerade as configured gates."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lanes_fixture import T0, Log
from metrics_fixture import frozen

from ddflow.services import metrics as M


def run(log: Log, configure=None):
    state, cfg, now = frozen(log)
    cfg.metrics.min_samples = 1
    if configure:
        configure(cfg)
    return M.run(log.events, state, cfg, now)


def outcome(log: Log, gate: str, at: float, elapsed_s: float | None = None) -> None:
    log.add(
        "gate.passed",
        "T1",
        "a1",
        at,
        gate=gate,
        by="a1",
        evidence={} if elapsed_s is None else {"elapsed_s": elapsed_s},
    )


def log_with(*gates: tuple[str, float | None]) -> Log:
    log = Log()
    log.task("T1", "a.py")
    log.claim("a1", "T1", T0, "a.py")
    for n, (gate, elapsed_s) in enumerate(gates, start=1):
        outcome(log, gate, T0 + n * 10, elapsed_s)
    return log


def test_an_undefined_gate_is_under_other_in_both_summary_tables():
    ans = run(log_with(("research", 10.0), ("not-a-configured-gate", 20.0)))

    outcomes = {r["group"]: r for r in ans.metrics["outcomes"]}
    assert set(outcomes) == {"research", "other (1 name)"}
    assert outcomes["other (1 name)"]["n"] == 1

    gate_time = {r["gate"]: r for r in ans.metrics["gate_time"]}
    assert set(gate_time) == {"research", "other (1 name)"}
    assert gate_time["other (1 name)"]["p50_s"] == 20
    assert "not-a-configured-gate" not in ans.text
    assert "other (1 name)" in ans.text


def test_unknown_names_share_one_row_without_losing_time_or_wait_samples():
    log = log_with(
        ("research", 10.0),
        ("misspelled-gate", 10.0),
        ("old-cli-fragment", None),
    )
    log.add(
        "gate.failed",
        "T1",
        "a1",
        T0 + 40,
        gate="old-cli-fragment",
        by="a1",
        evidence={"elapsed_s": 30, "waited_s": 4},
    )
    ans = run(log)

    other_outcome = next(r for r in ans.metrics["outcomes"] if r["group"] == "other (2 names)")
    assert other_outcome["n"] == 3
    assert other_outcome["passed"] == 2 and other_outcome["failed"] == 1

    other_time = next(r for r in ans.metrics["gate_time"] if r["gate"] == "other (2 names)")
    assert other_time["n"] == 2 and other_time["p50_s"] == 20
    assert other_time["untimed"] == 1
    assert other_time["wait_n"] == 1 and other_time["wait_p50_s"] == 4
    assert "misspelled-gate" not in ans.text and "old-cli-fragment" not in ans.text


def test_a_gate_added_to_a_configured_pipeline_stays_named():
    def configure(cfg):
        cfg.gates.task_pipeline = [*cfg.gates.task_pipeline, "project_audit"]

    ans = run(log_with(("project_audit", 10.0)), configure)

    assert [r["group"] for r in ans.metrics["outcomes"]] == ["project_audit"]
    assert [r["gate"] for r in ans.metrics["gate_time"]] == ["project_audit"]


@pytest.mark.parametrize("gate", ["verify", "--agent lane-close-guidance", "rubber_duck,critic"])
def test_reported_legacy_ids_are_not_presented_as_gates(gate):
    ans = run(log_with((gate, 10.0)))

    assert [r["group"] for r in ans.metrics["outcomes"]] == ["other (1 name)"]
    assert gate not in ans.text
