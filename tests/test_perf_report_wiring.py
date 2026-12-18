"""Regression tests for B9ef28b308d: perf analyzers and [perf_metrics] knobs wired into production."""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lanes_fixture import T0, Log
from metrics_fixture import finished, frozen

from ddflow.config import Config
from ddflow.services.metrics.facts import collect
from ddflow.services.metrics.providers import Context
from ddflow.services.perf import render_text, report, store, wiring

ALWAYS = True  # scans the source as text: no import closure reaches it (Bc2e84ec92f)


def _ctx(log: Log, cfg: Config | None = None) -> Context:
    state, default_cfg, now = frozen(log)
    use_cfg = cfg or default_cfg
    facts = collect(list(log.events), state, now=now, cfg=use_cfg)
    return Context(facts=facts, cfg=use_cfg, now=now, phase="", since=None)


def test_perf_analyzer_modules_have_production_callers():
    """B9ef28b308d: none of the 7 perf analyzer modules may be dead code under ddflow/."""
    pkg = Path(__file__).resolve().parents[1] / "ddflow"
    targets = {
        "perfdetect",
        "prop_flow",
        "prop_tests",
        "budgets",
        "flakyrate",
        "retention",
        "path_effect",
    }
    found: set[str] = set()
    for path in pkg.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    for t in targets:
                        if t in alias.name:
                            found.add(t)
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                names = [n.name for n in node.names]
                for t in targets:
                    if t in mod or any(t == n for n in names):
                        found.add(t)
    assert found == targets, f"missing production callers for: {sorted(targets - found)}"


def test_budget_breach_and_block_severity_produce_finding_and_refusal():
    """budget_gate_p90_s and budget_severity=block must surface a finding and refusal."""
    log = Log()
    for i in range(4):
        item = f"T{i}"
        finished(log, item, T0 + i * 100, 1)
        log.add("gate.started", item, "a1", T0 + i * 100 + 10, gate="ci")
        log.add(
            "gate.passed",
            item,
            "a1",
            T0 + i * 100 + 20,
            gate="ci",
            by="a1",
            evidence={"elapsed_s": 250.0},
        )
    cfg = Config()
    cfg.perf_metrics.budget_gate_p90_s = 100.0
    cfg.perf_metrics.budget_breach_min_samples = 3
    cfg.perf_metrics.budget_severity = "block"

    rep = report.build(_ctx(log, cfg), minimum=1)
    budget_findings = [f for f in rep.findings if f.get("kind") == "budget"]
    assert budget_findings, "expected budget breach finding in report.findings"
    assert any(f.get("blocks") is True and f.get("next_call") for f in budget_findings)
    assert rep.blocked, "expected report.blocked to be non-empty when budget_severity=block"
    rendered = render_text.render(rep)
    assert "BLOCKED" in rendered


def test_perfdetect_slowdown_surfaces_drift_finding():
    """detect_* knobs must drive drift findings in report.build for a slowed gate."""
    log = Log()
    # 6 baseline runs at 10s, then 6 slow runs at 30s (+200%, +20s)
    for i in range(12):
        item = f"D{i}"
        t_start = T0 + i * 100
        finished(log, item, t_start, 1)
        elapsed = 10.0 if i < 6 else 30.0
        log.add("gate.started", item, "a1", t_start + 10, gate="ci")
        log.add(
            "gate.passed",
            item,
            "a1",
            t_start + 10 + elapsed,
            gate="ci",
            by="a1",
            evidence={"elapsed_s": elapsed},
        )
    cfg = Config()
    cfg.perf_metrics.detect_min_samples = 2
    cfg.perf_metrics.detect_persistence_windows = 2
    cfg.perf_metrics.detect_relative_threshold = 0.20
    cfg.perf_metrics.detect_absolute_floor_s = 5.0

    rep = report.build(_ctx(log, cfg), minimum=1)
    drift_findings = [f for f in rep.findings if f.get("kind") == "drift"]
    assert drift_findings, "expected drift finding from perfdetect in report.findings"
    assert drift_findings[0]["series"] == "gate:ci"


def test_flaky_rate_and_quarantine_proposal_wired_when_repo_given(tmp_path):
    """flaky_* knobs must surface flaky_rate and quarantine proposals when repo is passed."""
    log = Log()
    finished(log, "F1", T0, 1)
    ctx = _ctx(log)
    flake_path = tmp_path / ".ddflow" / "local" / "flakes.jsonl"
    flake_path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {"test": "tests/test_x.py::test_flaky", "at": "2026-11-30T10:00:00Z", "item": "F1"}
        for _ in range(3)
    ]
    flake_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    # Set ctx.now right after the flake timestamp so it's inside flaky_window_s
    from ddflow.core import clock

    ctx = Context(
        facts=ctx.facts,
        cfg=ctx.cfg,
        now=clock.epoch("2026-11-30T12:00:00Z"),
        phase="",
        since=None,
    )
    rep = report.build(ctx, minimum=1, repo=tmp_path)
    assert rep.flaky_rate and rep.flaky_rate["flakes"] == 3
    assert any(f.get("kind") == "quarantine" for f in rep.findings)


def test_store_maintain_wires_retention_redaction(tmp_path):
    """retention must be wired through wiring.maintain_rings so non-allowlist fields are redacted."""
    ring = store.ring_path(tmp_path, "gate_ci")
    ring.parent.mkdir(parents=True, exist_ok=True)
    ring.write_text(
        json.dumps({"t": 100.0, "env": "e", "value": 1.0, "secret": "leak"}) + "\n",
        encoding="utf-8",
    )
    notes = wiring.maintain_rings(tmp_path, now=200.0)
    assert any("secret" in n for n in notes)
    data = json.loads(ring.read_text(encoding="utf-8").strip())
    assert "secret" not in data


def test_prop_flow_prop_tests_and_path_effect_are_wired():
    """prop_flow, prop_tests, and path_effect must populate report findings and path_effect."""
    log = Log()
    log.add("task.added", "P1", "a1", T0)
    log.add("lease.waiting", "P1", "a2", T0 + 10, reason="lease held")
    log.add("lease.acquired", "P1", "a2", T0 + 210, holder="a2")
    log.add("item.completed", "P1", "a2", T0 + 300)
    cfg = Config()
    cfg.perf_metrics.budget_stage_lease_wait_s = 50.0
    cfg.perf_metrics.prop_shard_skew = 0.8

    rollup = {
        "critical_path_floor_s": 100.0,
        "workers": 4,
        "per_file": {"tests/test_slow.py": 95.0, "tests/test_fast.py": 5.0},
    }
    rep = report.build(
        _ctx(log, cfg),
        minimum=1,
        test_rollup=rollup,
        lease_globs={"ddflow/big.py": 200.0},
    )
    proposals = [f for f in rep.findings if f.get("kind") == "proposal"]
    proposal_kinds = {f.get("proposal_kind") for f in proposals}
    assert "narrow_globs" in proposal_kinds
    assert "shard" in proposal_kinds
    shard = next(f for f in proposals if f.get("proposal_kind") == "shard")
    assert shard["expected_saving_s_run"] is not None
    assert shard["risk"]
    assert rep.path_effect and "metrics" in rep.path_effect
    assert "workflow-path effect" in render_text.render(rep)


def test_quiet_log_produces_no_findings():
    """A quiet log within budgets and without drift produces no findings or blocks."""
    log = Log()
    for i in range(3):
        item = f"Q{i}"
        t0 = T0 + i * 100
        log.add("task.added", item, "a1", t0)
        log.add("lease.acquired", item, "a1", t0 + 1, holder="a1")
        log.add("gate.started", item, "a1", t0 + 10, gate="ci")
        log.add(
            "gate.passed",
            item,
            "a1",
            t0 + 20,
            gate="ci",
            by="a1",
            evidence={"elapsed_s": 10.0},
        )
        log.add("item.completed", item, "a1", t0 + 30)
    rep = report.build(_ctx(log), minimum=1)
    assert rep.findings == []
    assert rep.blocked == []
