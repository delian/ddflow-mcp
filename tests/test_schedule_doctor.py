"""SJ-doctor: the schedule doctor and observability -- stuck and orphan claims, a clock behind the log,
overdue jobs, auto-pause after repeated failures, the one-shot/OS-timer gap, last/next run and history,
alerts through the wake sinks. Findings carry an owner, a next call and a dedupe key; every read writes
nothing. Time is a `FakeClock`'s."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from test_schedule_tick import DAY, define, env_for, events, now_clock, tick

from ddflow.api import schedule as A
from ddflow.config import Config
from ddflow.core import schedule_fire as SF
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import schedule as SV
from ddflow.services import schedule_doctor as SD
from ddflow.services import schedule_tick as ST
from ddflow.services import triggers as TR


@pytest.fixture
def proj(repo: Path) -> Path:
    assert run_cli(repo, "init")[0] == 0
    return repo


@pytest.fixture
def runs():
    """A runner for `note` actions that records each run."""
    seen: list[str] = []
    ST.RUNNERS.register(lambda ctx: seen.append(ctx.key) or ST.FireResult(), "note")
    yield seen
    ST.RUNNERS.unregister("note")


def state(repo):
    return fold(events(repo), strict=False)


def found(repo, now, code="", cfg=None):
    out = SD.findings(repo, cfg or Config.load(repo), state(repo), now)
    return [f for f in out if not code or f.code == code]


def claim(repo, job, key, now, ttl=3600, by="other"):
    EventLog(repo, by).append(
        "schedule.fire.claimed",
        job,
        {"job": job, "key": key, "scheduled": "", "now": now, "ttl_s": ttl, "via": "tick"},
    )


def failing_runner(why="boom"):
    def run(ctx):
        raise RuntimeError(why)

    ST.RUNNERS.register(run, "note")


# -- findings -------------------------------------------------------------------------------------


def test_a_project_with_no_schedule_has_no_findings(proj):
    assert found(proj, time.time()) == []
    assert SD.doctor_findings(proj, Config.load(proj), state(proj), time.time()) == ([], [])


def test_a_claim_past_its_ttl_is_a_stuck_problem_until_the_tick_interrupts_it(proj, runs):
    define(proj)
    clk = now_clock()
    claim(proj, "audit", "audit@x", clk.wall())
    assert found(proj, clk.wall()) == [] or all(f.code != "stuck" for f in found(proj, clk.wall()))
    clk.advance(3601)
    (f,) = found(proj, clk.wall(), "stuck")
    assert f.severity == "problem" and f.owner and f.next_call == "ddflow schedule tick"
    assert f.key == "schedule:stuck:audit@x" and f.key in f.line()
    assert f.key == found(proj, clk.wall(), "stuck")[0].key  # the same fault, the same key
    tick(proj, clk)  # recovery: recorded interrupted
    assert not found(proj, clk.wall(), "stuck")
    interrupted = [e for e in state(proj).schedule_fires["audit"] if e["key"] == "audit@x"]
    assert interrupted[0]["state"] == "interrupted"


def test_a_job_whose_newest_fire_was_interrupted_says_so(proj, runs):
    define(proj, cadence={"every_days": 30})
    clk = now_clock()
    tick(proj, clk)
    claim(proj, "audit", "audit@dead", clk.wall())
    EventLog(proj, "other").append(
        "schedule.fire.finished",
        "audit",
        {
            "job": "audit",
            "key": "audit@dead",
            "outcome": "interrupted",
            "reason": "no outcome",
            "now": clk.wall(),
        },
    )
    (n,) = found(proj, clk.wall(), "interrupted")
    assert n.severity == "note" and n.key == "schedule:interrupted:audit@dead"


def test_a_claim_of_a_job_that_is_not_defined_is_an_orphan(proj):
    claim(proj, "gone", "gone@x", time.time())
    (f,) = found(proj, time.time(), "orphan")
    assert f.severity == "note" and f.job == "gone" and "not defined" in f.detail


def test_a_clock_behind_the_newest_fire_is_a_problem(proj, runs):
    define(proj)
    clk = now_clock()
    tick(proj, clk)
    clk.jump_wall(-3600)
    (f,) = found(proj, clk.wall(), "clock")
    assert f.severity == "problem" and "behind" in f.detail


def test_a_due_occurrence_later_than_its_grace_is_overdue(proj, runs):
    define(proj)
    clk = now_clock()
    tick(proj, clk)
    clk.advance(3.5 * DAY)  # nothing ticked meanwhile
    (f,) = found(proj, clk.wall(), "overdue")
    assert f.severity == "note" and f.next_call == "ddflow schedule tick" and "h late" in f.detail


def test_one_shot_jobs_without_an_os_timer_say_unavailable_never_ok(proj):
    out = A.schedule_define(
        proj,
        "once",
        {"triggers": [{"kind": "time", "in": "5m"}], "action": {"kind": "note", "text": "x"}},
    )
    assert out.exit == 0, out.reason
    (f,) = found(proj, time.time(), "os-timer")
    assert "unavailable" in f.detail and "once" in f.job and f.severity == "note"
    state_, _why = SD.os_timer_state()
    assert state_ == "unavailable"


def test_a_recurring_job_alone_raises_no_timer_finding(proj, runs):
    define(proj)
    assert not found(proj, time.time(), "os-timer")


def test_an_open_trigger_breaker_is_reported(proj, monkeypatch):
    (proj / ".ddflow" / "triggers").mkdir(parents=True, exist_ok=True)
    define(proj, "remediate")
    (proj / ".ddflow" / "triggers" / "t1.toml").write_text(
        'event = "gate.failed"\ncount = 3\nwindow = 60\nkey = "{subject}"\n[action]\njob = "remediate"\n'
    )
    monkeypatch.setattr(TR, "_held", lambda st, trig: 99)
    (f,) = found(proj, time.time(), "breaker")
    assert f.job == "t1" and f.next_call == "ddflow schedule trigger show t1"


# -- auto-pause -----------------------------------------------------------------------------------


def _fail_three_times(proj, clk):
    failing_runner("disk full")
    try:
        for _ in range(3):
            tick(proj, clk)
            clk.advance(DAY + 60)
    finally:
        ST.RUNNERS.unregister("note")


def test_three_failed_fires_in_a_row_pause_the_job_with_the_reason(proj):
    define(proj)
    clk = now_clock()
    _fail_three_times(proj, clk)
    ran = []
    ST.RUNNERS.register(lambda c: ran.append(c.key) or ST.FireResult(), "note")
    try:
        rep = tick(proj, clk)  # the fourth occurrence
    finally:
        ST.RUNNERS.unregister("note")
    assert not ran and [r.state for r in rep.rows] == ["skipped"]
    assert "paused after 3" in rep.rows[0].reason and "disk full" in rep.rows[0].reason
    (f,) = found(proj, clk.wall(), "paused")
    assert (
        f.severity == "problem"
        and "disk full" in f.detail
        and f.key.startswith("schedule:paused:audit:")
    )
    row = SD.observe(
        Config.load(proj),
        state(proj),
        SV.definitions(proj, Config.load(proj), state(proj)),
        clk.wall(),
    )
    assert row["audit"]["paused"] is True and row["audit"]["failures_in_a_row"] == 3


def test_editing_the_job_resumes_it(proj):
    define(proj)
    clk = now_clock()
    _fail_three_times(proj, clk)
    assert A.schedule_update(proj, "audit", {"title": "audit, fixed"}).exit == 0
    assert not found(proj, clk.wall(), "paused")
    ran = []
    ST.RUNNERS.register(lambda c: ran.append(c.key) or ST.FireResult(), "note")
    try:
        tick(proj, clk)
    finally:
        ST.RUNNERS.unregister("note")
    assert len(ran) == 1


def test_a_success_ends_the_streak_and_zero_never_pauses(proj):
    define(proj)
    clk = now_clock()
    cfg = Config.load(proj)
    cfg.scheduler.pause_after_failures = 0
    failing_runner()
    try:
        for _ in range(4):
            ST.run(_env(proj, clk, cfg))
            clk.advance(DAY + 60)
    finally:
        ST.RUNNERS.unregister("note")
    assert len(state(proj).schedule_fires["audit"]) == 4  # never paused: every occurrence fired
    assert (
        SF.failure_streak(
            state(proj).schedule_fires["audit"],
            ST.digest_of(SV.definitions(proj, cfg, state(proj)).jobs["audit"].job),
        )[0]
        == 4
    )
    assert SF.paused([{"state": "failed"}] * 5 + [{"state": "ran"}], "", 3) == (0, "")


def _env(proj, clk, cfg):
    e = env_for(proj, clk)
    e.cfg = cfg
    return e


# -- last run, next run, history ------------------------------------------------------------------


def test_observe_gives_last_run_next_run_late_by_and_bounded_history(proj, runs):
    define(proj)
    clk = now_clock()
    tick(proj, clk)
    cfg, st = Config.load(proj), state(proj)
    defs = SV.definitions(proj, cfg, st)
    row = SD.observe(cfg, st, defs, clk.wall())["audit"]
    assert row["last_run"] and row["next_run"] and row["late_by_s"] == 0.0
    assert [h["state"] for h in row["history"]] == ["ran"]
    clk.advance(3.5 * DAY)
    late = SD.observe(cfg, st, defs, clk.wall())["audit"]
    assert late["state"] == "due" and late["late_by_s"] > 3600
    many = {"audit": [{"key": f"k{i}", "state": "ran"} for i in range(SF.FIRES_KEPT)]}
    st.schedule_fires = many
    assert len(SD.observe(cfg, st, defs, clk.wall())["audit"]["history"]) == SF.FIRES_KEPT


def test_the_doctor_and_observe_append_nothing(proj, runs):
    define(proj)
    claim(proj, "audit", "audit@x", time.time() - 7200)
    before = len(events(proj))
    cfg, st = Config.load(proj), state(proj)
    SD.doctor_findings(proj, cfg, st, time.time())
    SD.observe(cfg, st, SV.definitions(proj, cfg, st), time.time())
    assert len(events(proj)) == before


def test_ddflow_doctor_carries_the_one_section(proj, runs):
    define(proj)
    claim(proj, "audit", "audit@x", time.time() - 7200)
    _code, out, err = run_cli(proj, "doctor")
    assert "schedule audit: stuck" in out + err
    assert "owner" in out + err and "key schedule:stuck:audit@x" in out + err


# -- alerts through the wake sinks ----------------------------------------------------------------


def _alert_env(proj, clk, tmp_path):
    e = env_for(proj, clk)
    e.cfg.wake.sink = "steer"
    e.cfg.wake.steer = str(tmp_path / "steer.txt")
    e.cfg.wake.subscriptions = {"lead": [SD.WAKE_KEY]}
    return e


def test_a_finding_is_delivered_once_to_a_subscribed_agent(proj, runs, tmp_path):
    define(proj)
    clk = now_clock()
    claim(proj, "audit", "audit@x", clk.wall() - 7200)
    ST.run(_alert_env(proj, clk, tmp_path), stages=["alerts"])
    text = (tmp_path / "steer.txt").read_text()
    assert "lead" in text and "stuck" in text and "schedule:stuck:audit@x" in text
    ST.run(_alert_env(proj, clk, tmp_path), stages=["alerts"])
    assert (tmp_path / "steer.txt").read_text() == text  # once per finding key
    assert [e.kind for e in events(proj)].count("wake.sent") >= 1


def test_nobody_subscribed_means_nothing_is_delivered_or_recorded(proj, runs, tmp_path):
    define(proj)
    clk = now_clock()
    claim(proj, "audit", "audit@x", clk.wall() - 7200)
    e = env_for(proj, clk)
    e.cfg.wake.sink = "steer"
    before = len(events(proj))
    ST.run(e, stages=["alerts"])
    assert len(events(proj)) == before


def test_a_dry_run_says_what_it_would_deliver_and_writes_nothing(proj, runs, tmp_path):
    define(proj)
    clk = now_clock()
    claim(proj, "audit", "audit@x", clk.wall() - 7200)
    e = _alert_env(proj, clk, tmp_path)
    e.dry_run = True
    before = len(events(proj))
    rep = ST.run(e, stages=["alerts"])
    assert "to deliver" in rep.stages["alerts"] and len(events(proj)) == before
    assert not (tmp_path / "steer.txt").exists()


# -- the columns of `schedule list|show` (SJ-doctor-list-show) ----------------------------------------


def test_list_and_show_carry_the_observed_columns_and_a_paused_job_says_why(proj):
    define(proj)
    clk = now_clock()
    _fail_three_times(proj, clk)
    out = A.schedule_list(proj, now=clk.wall())
    row = next(r for r in out.data["rows"] if r["id"] == "audit")
    o = row["observed"]
    assert o["paused"] is True and o["failures_in_a_row"] == 3 and "disk full" in o["last_failure"]
    assert o["last_run"] and o["next_run"] is not None
    assert "history" not in o and o["history_count"] == 3, "the list stays compact"
    shown = A.schedule_show(proj, "audit", now=clk.wall()).data["observed"]
    assert shown["paused"] is True and [h["state"] for h in shown["history"]] == ["failed"] * 3
    assert len(shown["history"]) <= SF.FIRES_KEPT, "the history is bounded"
    # a cadence-defined job that never fired has the columns too, calm
    plain = next(r for r in out.data["rows"] if r["id"] == "integration_tests")["observed"]
    assert plain["paused"] is False and plain["failures_in_a_row"] == 0 and plain["last_run"] == ""


def test_list_and_show_append_zero_events(proj, runs):
    define(proj)
    tick(proj, now_clock())
    before = len(events(proj))
    A.schedule_list(proj)
    A.schedule_show(proj, "audit")
    run_cli(proj, "schedule", "list")
    run_cli(proj, "--json", "schedule", "show", "audit")
    assert len(events(proj)) == before


def test_the_cli_prints_last_next_late_by_and_the_pause(proj):
    define(proj)
    clk = now_clock()
    _fail_three_times(proj, clk)
    code, out, err = run_cli(proj, "schedule", "list")
    line = next(x for x in out.splitlines() if x.startswith("audit"))
    assert "PAUSED" in line and "3 failed" in line, line
    code, out, err = run_cli(proj, "schedule", "show", "audit")
    assert code == 0, (out, err)
    for word in ("last run", "next run", "failures in a row  3", "PAUSED", "disk full", "history"):
        assert word in out, (word, out)
    code, out, _ = run_cli(proj, "--json", "schedule", "show", "audit")
    import json

    assert json.loads(out)["observed"]["paused"] is True
