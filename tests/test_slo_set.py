"""The SLO table discriminates a good week from a bad week (OBS-slo-set falsifier).

The SLIs are derived from the existing metrics fold; the falsifier is that they would NOT
tell a good week from a bad one on the real log. These tests build both weeks event by
event, fold them, and check the table flags the bad week and leaves the good week alone --
and that the review-failure rate stays a SIGNAL (never a breach) and a thin week is
`n/a`, never a fabricated zero.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from lanes_fixture import T0, Log

from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.services.metrics.facts import collect
from ddflow.services.metrics.providers import Context
from ddflow.services.metrics.slo import assess
from ddflow.services.metrics.summary import outcome_table

H = 3600.0


def _ctx(log: Log, now: float, cfg: Config | None = None) -> Context:
    cfg = cfg or Config()
    events = list(log.events)
    state = fold(events, strict=False)
    return Context(collect(events, state, now, cfg), cfg, now, None, "")


def _gated(log: Log, tid: str, start: float, gate_secs: float, *, fail: bool = False) -> None:
    """One ci verdict with a known duration, so the fixed fold has a known p90."""
    log.add("gate.started", tid, "a1", start, gate="ci")
    log.add(
        "gate.failed" if fail else "gate.passed",
        tid,
        "a1",
        start + gate_secs,
        gate="ci",
        by="a1",
        evidence={"elapsed_s": gate_secs},
    )


def _good_week() -> Log:
    log = Log()
    t = T0
    for n in range(12):
        tid = f"G{n:02d}"
        log.add("task.added", tid, "lead", t - 10, title=f"g{n}", body="x", globs=[f"g{n}.py"])
        log.claim("a1", tid, t, f"g{n}.py")  # ~10s in the queue
        _gated(log, tid, t + 20, 50.0)
        log.complete("a1", tid, t + 600)
        log.release("a1", tid, t + 601)
        log.add(
            "worktree.merged",
            tid,
            "a1",
            t + 602,
            landed_before="b",
            landed_after="a",
            branch_head="h",
        )
        t += H
    return log


def _bad_week() -> Log:
    log = Log()
    t = T0
    for n in range(12):
        tid = f"B{n:02d}"
        log.add("task.added", tid, "lead", t - 2000, title=f"b{n}", body="x", globs=[f"b{n}.py"])
        log.claim("a1", tid, t, f"b{n}.py")  # ~2000s in the queue
        _gated(log, tid, t + 20, 700.0)  # gate p90 far over the 300s target
        log.complete("a1", tid, t + 3000)
        log.add(
            "worktree.merged",
            tid,
            "a1",
            t + 3002,
            landed_before="b",
            landed_after="a",
            branch_head="h",
        )
        t += H
    for tid in ("B00", "B01", "B02"):
        # a red-main bug within a day of the merge: CI false-red
        log.add("bug.found", tid, "a1", T0 + 3021, item=tid)
    began = T0 + 40 * H - Config().lanes.idle_s
    for n in range(3):  # three live, quiet holders exceed the stuck-lane target
        log.add("task.added", f"ST{n}", "lead", began - 5, title="s", body="x", globs=[])
        log.claim(f"stuck{n}", f"ST{n}", began, f"st{n}.py")
    return log


def test_the_slis_discriminate_a_good_week_from_a_bad_week():
    good = assess(_ctx(_good_week(), T0 + 13 * H))
    bad = assess(_ctx(_bad_week(), T0 + 40 * H))

    gate_p90_target = Config().slo.target_gate_p90_s

    good_gate = next(r for r in good["sli"] if r["name"] == "gate_p90")
    assert good_gate["value"] is not None and good_gate["value"] < gate_p90_target
    assert not good["breached"], good["breached"]

    bad_gate = next(r for r in bad["sli"] if r["name"] == "gate_p90")
    assert bad_gate["value"] is not None and bad_gate["value"] > gate_p90_target
    bad_queue = next(r for r in bad["sli"] if r["name"] == "queue_age")
    assert bad_queue["breached"] is True  # ~2000s in queue over the 600s target
    assert "gate_p90" in bad["breached"]
    assert "stuck_lanes" in bad["breached"]


def test_only_queue_age_and_ci_false_red_get_a_burn_rate_view():
    data = assess(_ctx(_bad_week(), T0 + 40 * H))
    burning = {r["name"] for r in data["sli"] if r["burn"]}
    assert burning == {"queue_age", "ci_false_red_rate"}


def test_the_review_failure_rate_is_a_signal_never_a_breach():
    log = Log()
    t = T0
    for n in range(12):
        tid = f"R{n:02d}"
        log.add("task.added", tid, "lead", t - 5, title="r", body="x", globs=[])
        log.claim("a1", tid, t, "")
        for gate in ("critic", "rubber_duck"):
            log.add(
                "gate.failed", tid, "r1", t + 100, gate=gate, by="r1", evidence={"model": "m-other"}
            )
        log.complete("a1", tid, t + 300)
        log.release("a1", tid, t + 301)
        t += H
    row = next(r for r in assess(_ctx(log, t))["sli"] if r["name"] == "review_finding_rate")
    assert row["value"] is not None  # it is computed
    assert row["breached"] is None  # ... but never a breach
    assert "review_finding_rate" not in assess(_ctx(log, t))["breached"]


def test_a_figure_below_the_floor_is_none_not_a_zero():
    log = Log()
    t = T0
    for n in range(3):  # far fewer than [metrics].min_samples
        tid = f"T{n:02d}"
        log.add("task.added", tid, "lead", t - 5, title="t", body="x", globs=[])
        log.claim("a1", tid, t, "")
        _gated(log, tid, t + 20, 50.0)
        log.complete("a1", tid, t + 300)
        log.release("a1", tid, t + 301)
        t += H
    gate = next(r for r in assess(_ctx(log, t))["sli"] if r["name"] == "gate_p90")
    assert gate["value"] is None  # n<10, so unavailable, never 0


def test_the_targets_read_the_slo_knobs():
    cfg = Config()
    data = assess(_ctx(_bad_week(), T0 + 40 * H))
    by_name = {r["name"]: r["target"] for r in data["sli"]}
    assert by_name["gate_p90"] == cfg.slo.target_gate_p90_s
    assert by_name["queue_age"] == cfg.slo.target_queue_age_s
    assert by_name["ci_false_red_rate"] == cfg.slo.target_ci_false_red_rate


def test_stuck_lanes_counts_only_quiet_holders_of_live_leases():
    cfg = Config()
    cfg.lanes.idle_s = 300
    now = T0 + 2400
    log = Log()
    for item, holder, age in (
        ("idle", "quiet", 300),
        ("also-idle", "quiet", 400),
        ("fresh", "new", 299),
        ("renewed", "heartbeat", 500),
        ("writing", "active", 500),
        ("expired", "expired", 2400),
        ("released", "released", 500),
    ):
        log.task(item)
        log.claim(holder, item, now - age)
    log.beat("heartbeat", "renewed", now - 1)
    log.add("gate.started", "writing", "active", now - 1, gate="ci")
    log.release("released", "released", now - 480)
    ctx = _ctx(log, now, cfg)

    row = next(row for row in assess(ctx)["sli"] if row["name"] == "stuck_lanes")
    assert row["value"] == 1

    cfg.lanes.idle_s = 0  # documented as "flags none": no data for the SLI, never a false zero
    row = next(row for row in assess(ctx)["sli"] if row["name"] == "stuck_lanes")
    assert row["value"] is None
    assert row["breached"] is False


def test_command_latency_note_does_not_name_done_pm_sampler():
    data = assess(_ctx(_good_week(), T0 + 13 * H))
    row = next(r for r in data["sli"] if r["name"] == "command_latency_p95")
    assert row["note"] == "per-command wall samples not in event fold (PM-report-wire)"
    assert "PM-sampler" not in row["note"]
    assert "not collected yet" not in row["note"]


def test_worst_unavailable_ignores_non_pipeline_gate_ids():
    """Ba5153af4e1: gate ids outside any pipeline (like 'triage') must not drive
    gate_unavailable_rate."""
    log = _good_week()
    for n in range(12):
        tid = f"TR{n:02d}"
        log.add("task.added", tid, "lead", T0 + n * H - 5, title="tr", body="x", globs=[])
        log.add(
            "gate.unavailable",
            tid,
            "a1",
            T0 + n * H + 10,
            gate="triage",
            by="a1",
            reason="no triage",
        )
    data = assess(_ctx(log, T0 + 13 * H))
    row = next(r for r in data["sli"] if r["name"] == "gate_unavailable_rate")
    assert row["value"] == pytest.approx(0.0)
    assert row["breached"] is False


def test_unavailable_rate_excludes_skipped_verdicts_from_denominator():
    """Ba5153af4e1: unavailable_rate is unavailable / RAN (skips excluded from both the
    denominator and the min_samples floor)."""
    log = Log()
    t = T0
    verdicts = ["passed"] * 7 + ["unavailable"] * 3 + ["skipped"] * 10
    for n, kind in enumerate(verdicts):
        tid = f"U{n:02d}"
        log.add("task.added", tid, "lead", t - 5, title="u", body="x", globs=[])
        log.claim("a1", tid, t, "")
        log.add(f"gate.{kind}", tid, "a1", t + 10, gate="ci", by="a1", reason="r")
        log.complete("a1", tid, t + 20)
        log.release("a1", tid, t + 21)
        t += H
    ctx = _ctx(log, t)
    ci_row = next(r for r in outcome_table(ctx, "gate") if r["group"] == "ci")
    assert ci_row["unavailable_rate"] == pytest.approx(3 / 10)

    sli_row = next(r for r in assess(ctx)["sli"] if r["name"] == "gate_unavailable_rate")
    assert sli_row["value"] == pytest.approx(3 / 10)
    assert sli_row["breached"] is True

    # Below the RAN floor (5 passed + 10 skipped => 5 RAN < 10 min_samples): None, not 0.0
    thin = Log()
    t2 = T0
    for n, kind in enumerate(["passed"] * 5 + ["skipped"] * 10):
        tid = f"S{n:02d}"
        thin.add("task.added", tid, "lead", t2 - 5, title="s", body="x", globs=[])
        thin.add(f"gate.{kind}", tid, "a1", t2 + 10, gate="ci", by="a1", reason="r")
        t2 += H
    thin_ci = next(r for r in outcome_table(_ctx(thin, t2), "gate") if r["group"] == "ci")
    assert thin_ci["unavailable_rate"] is None


def test_stuck_lanes_uses_the_latest_event_time_whatever_the_order():
    cfg = Config()
    cfg.lanes.idle_s = 300
    now = T0 + 2400
    log = Log()
    log.task("busy")
    log.claim("busy-holder", "busy", now - 500)
    log.add("gate.started", "busy", "busy-holder", now - 1, gate="ci")
    ctx = _ctx(log, now, cfg)
    ctx.facts.agents["busy-holder"] = [now - 1, now - 400]  # the newest event logged first

    row = next(row for row in assess(ctx)["sli"] if row["name"] == "stuck_lanes")
    assert row["value"] == 0


def test_a_live_holder_with_no_agent_events_is_measured_from_its_lease():
    cfg = Config()
    cfg.lanes.idle_s = 300
    now = T0 + 2400
    log = Log()
    log.task("lonely")
    log.claim("lonely-holder", "lonely", now - 500)
    ctx = _ctx(log, now, cfg)
    ctx.facts.agents.pop("lonely-holder", None)

    row = next(row for row in assess(ctx)["sli"] if row["name"] == "stuck_lanes")
    assert row["value"] == 1
