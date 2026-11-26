"""SJ-pause-until: `ddflow schedule pause JOB --until <instant|duration>`.

The pause is a `schedule.updated` event carrying `paused_until` (a UTC instant), who set it and why; the
job stays ENABLED. The tick records each occurrence before the instant `skipped(paused until X)` and never
runs it; at the instant the tick records ONE resume event and the job fires again from its next occurrence.
list, show, doctor and the pause echo say "paused until". An agent may pause, never end or shorten a
person's pause; `schedule enable` (a person's act) ends a pause early. Every instant is the Clock port's."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.adapters.fakes.clock import FakeClock
from ddflow.api import schedule as A
from ddflow.api import schedule_author as SA
from ddflow.config import Config
from ddflow.core import clock
from ddflow.core import schedule_fire as SF
from ddflow.core.events import Event
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import schedule_doctor as SD
from ddflow.services import schedule_tick as ST
from ddflow.surfaces.commands import schedule_args as SX

HOUR, DAY = 3600.0, 86400.0
NOTE = {"kind": "note", "text": "audit the queue"}


@pytest.fixture
def proj(repo: Path) -> Path:
    assert run_cli(repo, "init")[0] == 0
    return repo


@pytest.fixture
def runs():
    seen: list[str] = []

    def runner(ctx: ST.FireCtx) -> ST.FireResult:
        seen.append(ctx.key)
        return ST.FireResult(SF.RAN, "did it")

    ST.RUNNERS.register(runner, "note")
    yield seen
    ST.RUNNERS.unregister("note")


def define(repo: Path, jid: str = "audit", **extra) -> None:
    out = A.schedule_define(
        repo, jid, {"cadence": {"every_days": 1}, "action": NOTE, "misfire": "run_once", **extra}
    )
    assert out.exit == 0, out.reason


def state(repo: Path):
    return fold(EventLog(repo, "r").read_all(), strict=False)


def tick(repo: Path, at: float) -> ST.TickReport:
    return ST.run(ST.TickEnv(repo, Config.load(repo), EventLog(repo, "s1"), FakeClock(wall=at)))


def resumes(repo: Path, jid: str = "audit") -> list[Event]:
    return [
        e
        for e in EventLog(repo, "r").read_all()
        if e.kind == "schedule.updated" and e.subject == jid and e.data.get("resumed")
    ]


# -- the verb --------------------------------------------------------------------------------------------


def test_pause_until_a_duration_keeps_the_job_enabled_and_records_who_and_why(proj):
    define(proj, triggers=[{"kind": "time", "cron": "0 9 * * *"}], tz="UTC")
    now = time.time()
    out = SA.pause(proj, "audit", until="2h", reason="release week", now=now)
    assert out.exit == 0, out.reason
    job = state(proj).schedules["audit"]
    assert job.enabled is True
    assert job.paused_until == clock.iso_at(now + 2 * HOUR, timespec="seconds")
    assert job.paused_by == "person" and out.data["paused_until"] == job.paused_until
    # the echo shows the fire times from the end of the pause on, never inside it
    assert out.data["next_fires"] and all(
        clock.epoch(r["utc"]) >= now + 2 * HOUR for r in out.data["next_fires"]
    )


def test_pause_until_an_instant(proj):
    define(proj)
    now = time.time()
    when = clock.iso_at(now + DAY, timespec="seconds").replace("+00:00", "Z")
    out = SA.pause(proj, "audit", until=when, now=now)
    assert out.exit == 0, out.reason
    assert clock.epoch(state(proj).schedules["audit"].paused_until) == pytest.approx(
        clock.epoch(when), abs=1
    )


@pytest.mark.parametrize("bad", ["soon", "-1h", "0s", "2001-01-01T00:00:00Z", ""])
def test_a_bad_or_past_until_is_refused_and_writes_nothing(proj, bad):
    define(proj)
    before = len(EventLog(proj, "r").read_all())
    out = SA.pause(proj, "audit", until=bad, now=time.time())
    assert out.exit == 1
    assert len(EventLog(proj, "r").read_all()) == before


# -- the tick ----------------------------------------------------------------------------------------------


def test_a_paused_job_does_not_fire_before_the_instant_and_fires_after_it(proj, runs):
    out = A.schedule_define(
        proj,
        "audit",
        {"triggers": [{"kind": "time", "cron": "*/10 * * * *"}], "tz": "UTC", "action": NOTE},
    )
    assert out.exit == 0, out.reason
    t0 = time.time() + 5
    assert SA.pause(proj, "audit", until="2h", now=t0).exit == 0
    for step in (15, 45, 75, 105):  # every occurrence inside the pause is skipped, none runs
        rep = tick(proj, t0 + step * 60)
        assert all(r.state == SF.SKIPPED and "paused until" in r.reason for r in rep.rows)
    assert not runs
    assert any("paused until" in f.get("reason", "") for f in state(proj).schedule_fires["audit"])
    later = t0 + 2 * HOUR + 15 * 60
    tick(proj, later)  # the pause ended: one resume, and the occurrence due now runs
    assert len(resumes(proj)) == 1
    job = state(proj).schedules["audit"]
    assert job.paused_by == "" and not ST.paused_until(job, later)
    assert len(runs) == 1


def _ten_minutely(proj: Path) -> None:
    out = A.schedule_define(
        proj,
        "audit",
        {"triggers": [{"kind": "time", "cron": "*/10 * * * *"}], "tz": "UTC", "action": NOTE},
    )
    assert out.exit == 0, out.reason


def test_an_occurrence_inside_the_pause_judged_after_it_is_skipped_not_run_late(proj, runs):
    _ten_minutely(proj)
    t0 = time.time() + 5
    boundary = (int(t0 + 1800) // 600 + 1) * 600  # a */10 occurrence at least 30 minutes ahead
    until = boundary + 300  # the pause ends 5 minutes after that occurrence
    stamp = clock.iso_at(until, timespec="seconds").replace("+00:00", "Z")
    assert SA.pause(proj, "audit", until=stamp, now=t0).exit == 0
    # no tick during the pause; the first one comes a minute after it: the occurrence at `boundary`
    # (inside the pause, still within its grace) is the due one, and no occurrence lies after `until`
    rep = tick(proj, until + 60)
    assert not runs, [r.data() for r in rep.rows]
    assert any(r.state == SF.SKIPPED and "paused until" in r.reason for r in rep.rows)


def test_a_pause_recorded_after_the_tick_read_the_state_wins_over_its_claim(
    proj, runs, monkeypatch
):
    _ten_minutely(proj)
    t0 = time.time() + 5
    real = ST._claim

    def pause_first(*a, **k):
        assert SA.pause(proj, "audit", until="2h", now=t0).exit == 0
        return real(*a, **k)

    monkeypatch.setattr(ST, "_claim", pause_first)
    rep = tick(proj, t0 + 15 * 60)
    assert not runs
    assert [r.state for r in rep.rows] == [SF.SKIPPED]
    assert "recorded before the claim" in rep.rows[0].reason


def test_resume_is_one_event_not_a_loop(proj, runs):
    define(proj)
    t0 = time.time() + 5
    SA.pause(proj, "audit", until="1h", now=t0)
    for i in range(4):
        tick(proj, t0 + 2 * HOUR + i)
    assert len(resumes(proj)) == 1


def test_a_dry_run_tick_writes_no_resume(proj, runs):
    define(proj)
    t0 = time.time() + 5
    SA.pause(proj, "audit", until="1h", now=t0)
    before = len(EventLog(proj, "r").read_all())
    ST.run(
        ST.TickEnv(
            proj,
            Config.load(proj),
            EventLog(proj, "s1"),
            FakeClock(wall=t0 + 2 * HOUR),
            dry_run=True,
        )
    )
    assert len(EventLog(proj, "r").read_all()) == before


# -- who may end it ------------------------------------------------------------------------------------------


def test_an_agent_may_pause_but_not_end_or_shorten_a_persons_pause(proj):
    define(proj)
    now = time.time()
    assert SA.pause(proj, "audit", until="1d", now=now).exit == 0
    shorter = SA.pause(proj, "audit", until="1h", agent="bot", via_mcp=True, now=now)
    assert shorter.exit == 3 and "person" in shorter.reason
    longer = SA.pause(proj, "audit", until="2d", agent="bot", via_mcp=True, now=now)
    assert longer.exit == 0
    job = state(proj).schedules["audit"]
    assert job.paused_by == "person"  # extending a person's pause keeps it theirs
    between = SA.pause(proj, "audit", until="36h", agent="bot2", via_mcp=True, now=now)
    assert between.exit == 3  # shorter than the person's (extended) pause as the log holds it NOW
    refused = SA.set_enabled(proj, "audit", True, agent="bot", via_mcp=True)
    assert refused.exit == 3


def test_enable_by_a_person_ends_a_pause_early(proj):
    define(proj)
    assert SA.pause(proj, "audit", until="1d", now=time.time()).exit == 0
    out = SA.set_enabled(proj, "audit", True)
    assert out.exit == 0, out.reason
    assert state(proj).schedules["audit"].paused_until == ""


def test_edit_keeps_the_pause_and_remove_still_works(proj):
    define(proj)
    assert SA.pause(proj, "audit", until="1d", now=time.time()).exit == 0
    assert SA.job_edit(proj, "audit", {"title": "renamed"}).exit == 0
    assert state(proj).schedules["audit"].paused_until
    assert SA.job_remove(proj, "audit", reason="done").exit == 0


def test_an_author_cannot_set_the_pause_fields_by_editing(proj):
    define(proj)
    out = SA.job_edit(proj, "audit", {"paused_until": "2099-01-01T00:00:00Z"})
    assert out.exit == 1 and "paused_until" in out.reason


# -- what the surfaces say -------------------------------------------------------------------------------------


def test_list_show_and_doctor_say_paused_until(proj):
    define(proj)
    now = time.time()
    SA.pause(proj, "audit", until="2h", reason="release week", now=now)
    until = state(proj).schedules["audit"].paused_until
    row = A.schedule_show(proj, "audit", now=now).data
    assert row["observed"]["paused_until"] == until
    listed = next(r for r in A.schedule_list(proj, now=now).data["rows"] if r["id"] == "audit")
    assert listed["observed"]["paused_until"] == until
    found = [
        f
        for f in SD.findings(proj, Config.load(proj), state(proj), now)
        if f.code == "paused-until"
    ]
    assert len(found) == 1 and until in found[0].detail
    assert found[0].next_call == "ddflow schedule enable audit"
    assert found[0].key == f"schedule:paused-until:audit:{until}"
    # past the instant nothing says paused, even before the tick has recorded the resume
    later = clock.epoch(until) + 60
    assert not A.schedule_show(proj, "audit", now=later).data["observed"].get("paused_until")
    assert not [
        f
        for f in SD.findings(proj, Config.load(proj), state(proj), later)
        if f.code == "paused-until"
    ]


def test_the_cli_and_the_mcp_action(proj):
    define(proj)
    code, out, err = run_cli(proj, "schedule", "pause", "audit", "--until", "3h", "--reason", "x")
    assert code == 0, err
    assert "paused audit until" in out
    code, out, _ = run_cli(proj, "schedule", "show", "audit")
    assert code == 0 and "paused until" in out.lower()
    code, out, _ = run_cli(proj, "schedule", "list")
    assert "until" in out
    define(proj, "other")
    got = SX.run_args(proj, ["pause", "other", "@until=1h", "@reason=quiet"], agent="a")
    assert got.exit == 0 and got.data["paused_until"]
    empty = run_cli(proj, "schedule", "pause", "other", "--until", "")
    assert empty[0] == 1  # an empty --until is the grammar's refusal, never a silent disable
    assert state(proj).schedules["other"].enabled is True
    for null in ("@until=null", "@until="):
        refused = SX.run_args(proj, ["pause", "other", null], agent="a")
        assert refused.exit == 1, null  # refused by the grammar, never a silent disable
    assert state(proj).schedules["other"].enabled is True
    plain = SX.run_args(proj, ["pause", "other", "@reason=off"], agent="a")
    assert plain.exit == 0  # without --until, pause is still disable-with-a-reason


def test_an_old_log_folds_with_no_pause():
    ev = Event(
        kind="schedule.defined",
        subject="j",
        data={"cadence": {"every_days": 1}, "title": "old"},
        lamport=1,
        agent="a",
        ts="2026-01-01T00:00:00Z",
    )
    job = fold([ev], strict=True).schedules["j"]
    assert job.paused_until == "" and job.paused_by == ""


def test_a_manual_run_of_a_paused_job_runs(proj, runs):
    _ten_minutely(proj)
    assert SA.pause(proj, "audit", until="1d", now=time.time()).exit == 0
    st = state(proj)
    env = ST.TickEnv(proj, Config.load(proj), EventLog(proj, "s1"), FakeClock(wall=time.time() + 5))
    defs = __import__("ddflow.services.schedule", fromlist=["x"]).definitions(proj, env.cfg, st)
    row = ST.fire_now(env, defs.jobs["audit"], st, defs, ST.RUNNERS["note"])
    assert (
        row.state == SF.RAN and len(runs) == 1
    )  # `schedule run` is an explicit act: no pause applies


def test_an_unreadable_log_at_the_locked_decision_is_a_failure_not_a_removal(proj, monkeypatch):
    define(proj)
    monkeypatch.setattr(ST, "read_state", lambda _log: None)
    out = SA.pause(proj, "audit", until="1h", now=time.time())
    assert out.exit == 1 and "cannot read" in out.reason
