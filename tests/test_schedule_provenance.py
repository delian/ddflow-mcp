"""`schedule show` and `list` say who created a job, who changed it last, and who ran it, when and for
how long (SJ-run-provenance). The log holds all of it; time is a `FakeClock`'s."""

from __future__ import annotations

import json

from conftest import run_cli
from test_schedule_doctor import claim, proj, runs  # noqa: F401 -- fixtures
from test_schedule_first_seen import MINUTE, _file_job
from test_schedule_first_seen import define as define_timed
from test_schedule_tick import define, env_for, now_clock

from ddflow.api import schedule as A
from ddflow.infra.log import EventLog
from ddflow.services import schedule_tick as ST


def _tick(repo, clk, agent):
    env = env_for(repo, clk)
    env.log = EventLog(repo, agent)
    env.force = True
    return ST.run(env, stages=["jobs"])


def _shown(repo, jid, clk):
    return A.schedule_show(repo, jid, now=clk.wall()).data["observed"]


def test_a_log_job_names_its_creator_and_its_last_editor(proj):  # noqa: F811
    A.schedule_define(proj, "audit", {"cadence": {"every_days": 1}}, agent="ann")
    made = _shown(proj, "audit", now_clock())
    assert made["created"]["by"] == "ann" and made["created"]["at"]
    assert made["changed"] == {}, "a job nobody changed names no editor"
    A.schedule_update(proj, "audit", {"title": "other"}, agent="ben")
    o = _shown(proj, "audit", now_clock())
    assert o["created"] == made["created"]
    assert o["changed"]["by"] == "ben" and o["changed"]["fields"] == ["title"]
    A.schedule_define(proj, "audit", {"cadence": {"every_days": 2}}, agent="cyd")
    o = _shown(proj, "audit", now_clock())
    assert o["created"] == made["created"] and o["changed"]["by"] == "cyd"
    assert o["changed"]["fields"] == ["cadence", "title"], "a whole definition replaces all"


def test_a_file_job_names_who_saw_it_first_and_who_saw_its_triggers_change(proj, runs):  # noqa: F811
    clk = now_clock()
    _file_job(proj, "yearly", 'every = "1d"')
    before = _shown(proj, "yearly", clk)
    assert before["created"] == {"how": "not seen by a tick yet"}
    _tick(proj, clk, "lane-a")
    o = _shown(proj, "yearly", clk)
    assert o["created"]["by"] == "lane-a" and o["created"]["how"] == "first seen by a tick"
    assert o["changed"] == {}
    clk.advance(MINUTE)
    _file_job(proj, "yearly", 'every = "2d"')
    _tick(proj, clk, "lane-b")
    o = _shown(proj, "yearly", clk)
    assert o["created"]["by"] == "lane-a"
    assert o["changed"]["by"] == "lane-b" and o["changed"]["fields"] == ["triggers"]
    code, text, err = run_cli(proj, "schedule", "list")
    line = next(ln for ln in text.splitlines() if ln.startswith("yearly"))
    assert code == 0 and "made by" not in line and "  changed by" not in line, (line, err)
    assert "first seen by lane-a" in line and "new triggers first seen by lane-b" in line
    text = run_cli(proj, "schedule", "show", "yearly")[1]
    assert "by lane-b (triggers, these were first seen by a tick)" in text


def test_a_file_job_never_shows_an_older_sighting_as_its_last_change(proj, runs):  # noqa: F811
    """Only the first sighting of each set of triggers is recorded."""
    clk = now_clock()
    for every, agent in (("1d", "lane-a"), ("2d", "lane-b")):
        _file_job(proj, "yearly", f'every = "{every}"')
        _tick(proj, clk, agent)
        clk.advance(MINUTE)
    _file_job(proj, "yearly", 'every = "1d"')  # changed back
    assert _shown(proj, "yearly", clk)["changed"] == {
        "fields": ["triggers"],
        "how": "changed back to earlier triggers; when is not recorded",
    }
    _file_job(proj, "yearly", 'every = "3d"')  # and changed again, no tick yet
    o = _shown(proj, "yearly", clk)
    assert o["changed"] == {"fields": ["triggers"], "how": "not seen by a tick yet"}
    assert o["created"]["by"] == "lane-a"
    text = run_cli(proj, "schedule", "show", "yearly")[1]
    assert "changed   triggers, not seen by a tick yet" in text


def test_every_run_that_ended_says_how_long_it_took(proj):  # noqa: F811
    define(proj, "audit")
    log = EventLog(proj, "lane-a")
    for n, outcome in enumerate(("unavailable", "awaiting_approval", "failed", "interrupted")):
        base = {"job": "audit", "key": f"audit@{n}", "now": 1000.0, "via": "tick"}
        log.append("schedule.fire.claimed", "audit", {**base, "scheduled": "", "ttl_s": 9})
        log.append(
            "schedule.fire.finished", "audit", {**base, "outcome": outcome, "took_s": 7.0 - n}
        )
    history = _shown(proj, "audit", now_clock())["history"]
    assert [bool(h["ended"]) for h in history] == [True, True, True, False]
    assert history[-1]["at"], "when the tick noticed it is still there"
    took = [h.get("took_s") for h in history]
    assert took == [7.0, 6.0, 5.0, None], "when an interrupted run ended, nobody knows"


def test_a_config_pass_says_that_nothing_records_its_creation(proj):  # noqa: F811
    out = A.schedule_list(proj, now=now_clock().wall())
    row = next(r for r in out.data["rows"] if r["source"] == "cadence")
    assert row["observed"]["created"] == {"how": "a setting in [cadence]"}


def test_a_run_says_when_it_was_due_started_and_ended_and_who_ran_it(proj):  # noqa: F811
    clk = now_clock()
    ST.RUNNERS.register(lambda ctx: clk.advance(90) or ST.FireResult(), "note")
    try:
        define_timed(proj, "audit", triggers=[{"kind": "time", "every": "1h"}])
        clk.advance(3700)
        began = clk.wall()
        _tick(proj, clk, "lane-a")
    finally:
        ST.RUNNERS.unregister("note")
    o = _shown(proj, "audit", clk)
    (h,) = o["history"]
    assert h["state"] == "ran" and h["by"] == "lane-a" and h["via"] == "tick"
    assert h["took_s"] == 90 and h["running"] is False
    epoch = A.clock.epoch
    assert abs(epoch(h["started"]) - began) < 1 and abs(epoch(h["ended"]) - began - 90) < 1
    assert 0 < began - epoch(h["scheduled"]) < 3700
    assert o["last_fire"] == h, "the list carries the last one"
    listed = A.schedule_list(proj, now=clk.wall()).data["rows"]
    assert next(r for r in listed if r["id"] == "audit")["observed"]["last_fire"] == h


def test_a_claim_still_running_shows_its_age_and_its_limit(proj):  # noqa: F811
    define(proj, "audit")
    clk = now_clock()
    claim(proj, "audit", "audit@x", clk.wall(), ttl=3600, by="lane-c")
    clk.advance(600)
    h = _shown(proj, "audit", clk)["last_fire"]
    assert h["running"] is True and h["age_s"] == 600 and h["limit_s"] == 3600
    assert h["ended"] == "" and h["by"] == "lane-c" and "took_s" not in h
    clk.advance(3600)
    h = _shown(proj, "audit", clk)["last_fire"]
    assert h["running"] is False and h["age_s"] == 4200, "past its limit, no outcome on record"


def test_a_skip_that_never_started_has_no_start_and_no_duration(proj):  # noqa: F811
    define(proj, "audit")
    EventLog(proj, "lane-d").append(
        "schedule.fire.finished",
        "audit",
        {"job": "audit", "key": "audit@y", "outcome": "skipped", "reason": "misfire", "now": 5.0},
    )
    h = _shown(proj, "audit", now_clock())["last_fire"]
    assert h["started"] == h["ended"] == "" and "took_s" not in h and h["by"] == "lane-d"


def test_a_pass_recorded_by_hand_names_who_recorded_it(proj):  # noqa: F811
    define(proj, "audit")
    EventLog(proj, "eve").append("cadence.ran", "audit", {"result": "ok"})
    assert _shown(proj, "audit", now_clock())["last_run_by"] == "eve"


def test_the_terminal_says_it_in_words_and_json_carries_it(proj):  # noqa: F811
    A.schedule_define(proj, "audit", {"cadence": {"every_days": 1}}, agent="ann")
    A.schedule_update(proj, "audit", {"title": "other"}, agent="ben")
    log = EventLog(proj, "lane-a")
    began = now_clock().wall() - 120
    base = {"job": "audit", "key": "audit@z", "via": "tick"}
    due = "2026-12-01T09:00:00Z"
    log.append(
        "schedule.fire.claimed", "audit", {**base, "scheduled": due, "now": began, "ttl_s": 9}
    )
    log.append(
        "schedule.fire.finished",
        "audit",
        {**base, "outcome": "ran", "now": began + 95, "took_s": 95.0},
    )
    code, text, err = run_cli(proj, "schedule", "show", "audit")
    assert code == 0, err
    for words in ("created", "by ann", "changed", "by ben (title)", "due 2026-12-01 09:00"):
        assert words in text, (words, text)
    assert "by lane-a" in text and "took 95s" in text
    code, text, err = run_cli(proj, "schedule", "list")
    line = next(ln for ln in text.splitlines() if ln.startswith("audit"))
    assert "ran by lane-a, took 95s" in line and "made by ann" in line
    assert "changed by ben" in line
    code, text, err = run_cli(proj, "--json", "schedule", "show", "audit")
    assert json.loads(text)["observed"]["history"][0]["by"] == "lane-a"


def test_a_file_job_without_a_time_trigger_promises_no_sighting(proj):  # noqa: F811
    """No tick ever records one: such a job counts from its last run."""
    d = proj / ".ddflow" / "schedules"
    d.mkdir(parents=True, exist_ok=True)
    (d / "sweep.toml").write_text('id = "sweep"\ncadence = { every_tasks = 3 }\n')
    o = _shown(proj, "sweep", now_clock())
    assert o["created"] == {"how": "in a file; nothing records who wrote it"}
    assert o["changed"] == {}


def test_an_outcome_whose_claim_is_not_here_yet_keeps_its_end_and_duration(proj):  # noqa: F811
    """The claim can be in another clone's shard: the run did start."""
    define(proj, "audit")
    EventLog(proj, "lane-a").append(
        "schedule.fire.finished",
        "audit",
        {"job": "audit", "key": "audit@y", "outcome": "ran", "now": 1000.0, "took_s": 7.0},
    )
    h = _shown(proj, "audit", now_clock())["last_fire"]
    assert h["started"] == "" and h["ended"] and h["took_s"] == 7.0


def test_triggers_changed_to_and_fro_claim_no_last_change(proj, runs):  # noqa: F811
    """A, B, A, B: the second B is in no record, so the row speaks of the first sighting only."""
    clk = now_clock()
    for every, agent in (("1d", "a"), ("2d", "b"), ("1d", "c"), ("2d", "d")):
        _file_job(proj, "yearly", f'every = "{every}"')
        _tick(proj, clk, f"lane-{agent}")
        clk.advance(MINUTE)
    changed = _shown(proj, "yearly", clk)["changed"]
    assert changed["by"] == "lane-b" and changed["how"] == "these were first seen by a tick"
