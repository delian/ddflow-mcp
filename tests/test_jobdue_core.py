"""Due evaluation for scheduled jobs (B-sched-due, D-schedule-semantics-2026-11-23).

`ddflow.core.jobdue` is pure: it is handed the facts (now, the runs, the completion counts) and reads
no clock, so every case below runs at a chosen instant. What it must do: the existing
`every_days` / `every_tasks` / `every_phases` kinds through the evaluator's KIND SEAM (the closed
time grammar of SJ-time-spec plugs more kinds into the same seam); needs (Makefile semantics);
missed policy (skip drops a late occurrence, once runs it, both coalesce to ONE run); jitter (a
deterministic spread); run keys (job + scheduled instant) so one occurrence runs once."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC

import pytest

from ddflow.core import clock
from ddflow.core import jobdue as JD

DAY = 86400.0
T0 = 1_800_000_000.0  # an arbitrary epoch instant: nothing here reads the wall clock


def job(jid="j", **kw):
    kw.setdefault("cadence", {"every_days": 7})
    return JD.JobSpec(id=jid, **kw)


def facts(now, runs=None, *, tasks=0, phases=0, counted=None, defined=None):
    return JD.Facts(
        now=now,
        runs={k: tuple(v) for k, v in (runs or {}).items()},
        tasks_done=tasks,
        phases_done=phases,
        counted_at=counted or {},
        defined_at=defined or {},
    )


def ran(at, **kw):
    return JD.Run(at=at, **kw)


# -- calendar ---------------------------------------------------------------------------------


def test_a_job_that_never_ran_is_due_now():
    v = JD.evaluate(job(), facts(T0))
    assert v.due and v.state == "due" and v.since is None
    assert v.run_key.startswith("j@")


def test_a_weekly_job_is_due_exactly_when_the_period_has_elapsed():
    last = T0 - 7 * DAY
    assert JD.evaluate(job(), facts(T0, {"j": [ran(last)]})).due
    v = JD.evaluate(job(), facts(T0 - 1, {"j": [ran(last)]}))
    assert not v.due and v.state == "not-due" and v.next_at == T0


def test_the_run_key_is_the_job_and_the_scheduled_instant_not_the_time_of_the_tick():
    last = T0 - 7 * DAY
    early = JD.evaluate(job(), facts(T0 + 5, {"j": [ran(last)]}))
    late = JD.evaluate(job(), facts(T0 + 600, {"j": [ran(last)]}))
    assert early.run_key == late.run_key == f"j@{clock.iso_at(T0)}"


def test_an_occurrence_that_already_ran_is_not_due_again():
    last = T0 - 7 * DAY
    key = JD.evaluate(job(), facts(T0, {"j": [ran(last)]})).run_key
    # a run recorded under that key (not yet newer than the schedule's anchor, as with a fixed-anchor kind)
    again = JD.evaluate(job(), facts(T0, {"j": [ran(last), ran(last - 1, key=key)]}))
    assert not again.due and again.state == "already-ran"


def test_a_disabled_job_is_never_due():
    v = JD.evaluate(job(enabled=False), facts(T0))
    assert not v.due and v.state == "disabled"


# -- counters -----------------------------------------------------------------------------------


def test_a_task_counted_job_is_due_after_that_many_completions_since_its_last_run():
    j = job(cadence={"every_tasks": 5})
    assert not JD.evaluate(j, facts(T0, tasks=4)).due
    v = JD.evaluate(j, facts(T0, tasks=5))
    assert v.due and (v.since, v.every, v.unit) == (5, 5, "tasks") and v.run_key == "j#5"
    # completions before the recorded baseline do not count
    assert not JD.evaluate(j, facts(T0, {"j": [ran(T0 - DAY)]}, tasks=12, counted={"j": 10})).due
    again = JD.evaluate(j, facts(T0, {"j": [ran(T0 - DAY)]}, tasks=15, counted={"j": 10}))
    assert again.due and again.run_key == "j#15"


def test_a_phase_counted_job_counts_phases():
    j = job(cadence={"every_phases": 2})
    assert not JD.evaluate(j, facts(T0, phases=1)).due
    assert JD.evaluate(j, facts(T0, phases=2)).due


# -- needs ------------------------------------------------------------------------------------------


def test_needs_means_the_upstream_latest_run_succeeded_since_this_jobs_last_run():
    down = job("down", needs=("up",), missed="once")
    # upstream never ran: down waits
    v = JD.evaluate(down, facts(T0))
    assert not v.due and v.state == "waiting" and v.waiting_on == ("up",)
    # upstream ran and succeeded: down (never run) is due
    assert JD.evaluate(down, facts(T0, {"up": [ran(T0 - 60)]})).due
    # upstream's latest run FAILED: wait
    assert not JD.evaluate(down, facts(T0, {"up": [ran(T0 - 60, ok=False)]})).due
    # down already ran after upstream's last success and its own period has not elapsed again
    last = T0 - 8 * DAY
    stale = facts(T0, {"up": [ran(last - DAY)], "down": [ran(last)]})
    v = JD.evaluate(down, stale)
    assert not v.due and v.waiting_on == ("up",), "upstream has not run since down's last run"
    fresh = facts(T0, {"up": [ran(last + DAY)], "down": [ran(last)]})
    assert JD.evaluate(down, fresh).due


# -- missed policy ------------------------------------------------------------------------------------


def test_skip_drops_a_late_occurrence_and_waits_for_the_next():
    last = T0 - 7 * DAY
    late = T0 + 3 * DAY  # three days past the due instant of a 7 day job
    v = JD.evaluate(job(missed="skip"), facts(late, {"j": [ran(last)]}))
    assert not v.due and v.state == "skipped" and v.next_at == T0 + 7 * DAY
    assert "missed" in v.reason and v.late_s == pytest.approx(3 * DAY)


def test_skip_still_runs_an_occurrence_that_is_only_a_little_late():
    last = T0 - 7 * DAY
    v = JD.evaluate(job(missed="skip"), facts(T0 + 600, {"j": [ran(last)]}))
    assert v.due


def test_once_runs_the_newest_missed_occurrence_once_not_every_period():
    last = T0 - 7 * DAY
    now = T0 + 3 * 7 * DAY + 5  # three more whole periods slipped by
    v = JD.evaluate(job(missed="once"), facts(now, {"j": [ran(last)]}))
    assert v.due and v.run_key == f"j@{clock.iso_at(last + 4 * 7 * DAY)}", "ONE run, the newest"


def test_the_grace_is_the_jobs_own_grace_s():
    last = T0 - 7 * DAY
    strict = job(missed="skip", grace_s=60.0)
    assert JD.evaluate(strict, facts(T0 + 30, {"j": [ran(last)]})).due
    assert JD.evaluate(strict, facts(T0 + 120, {"j": [ran(last)]})).state == "skipped"
    wide = job(missed="skip", grace_s=2 * DAY)
    assert JD.evaluate(wide, facts(T0 + DAY, {"j": [ran(last)]})).due


def test_a_job_past_expires_at_or_its_max_runs_is_not_due():
    gone = job(expires_at=T0 - 1)
    v = JD.evaluate(gone, facts(T0))
    assert not v.due and v.state == "expired"
    capped = job(max_runs=2, cadence={"every_days": 1})
    two = {"j": [ran(T0 - 3 * DAY), ran(T0 - 2 * DAY)]}
    assert JD.evaluate(capped, facts(T0, two)).state == "expired"
    assert JD.evaluate(capped, facts(T0, {"j": [ran(T0 - 3 * DAY)]})).due


def test_a_never_run_job_is_not_a_missed_occurrence():
    assert JD.evaluate(job(missed="skip"), facts(T0, defined={"j": T0 - 30 * DAY})).due


# -- jitter -----------------------------------------------------------------------------------------------


def test_jitter_spreads_jobs_due_together_and_is_deterministic():
    last = T0 - 7 * DAY
    f = lambda now, jid: facts(now, {jid: [ran(last)]})  # noqa: E731
    offsets = {
        jid: JD.evaluate(job(jid, jitter=30, missed="once"), f(T0, jid)).runs_at - T0
        for jid in ("a", "b", "c", "d", "e", "f")
    }
    assert all(0 <= o < 30 * 60 for o in offsets.values())
    assert len(set(offsets.values())) > 1, "six jobs due together all got one offset"
    again = JD.evaluate(job("a", jitter=30, missed="once"), f(T0, "a")).runs_at - T0
    assert again == offsets["a"]


def test_a_jittered_job_is_not_due_before_its_offset_and_is_after_it():
    last = T0 - 7 * DAY
    j = job("a", jitter=30, missed="once")
    off = JD.evaluate(j, facts(T0, {"a": [ran(last)]})).runs_at - T0
    assert off > 0
    before = JD.evaluate(j, facts(T0 + off - 1, {"a": [ran(last)]}))
    assert not before.due and before.next_at == T0 + off
    assert JD.evaluate(j, facts(T0 + off, {"a": [ran(last)]})).due


# -- the seam ----------------------------------------------------------------------------------------------


def test_a_registered_kind_plugs_into_the_same_evaluator():
    """What SJ-time-spec did for `at`, `in`, `every`, `cron` and `calendar`: a new cadence kind is a function from (value, job, facts) to a
    reading; policy, needs, jitter and run keys then apply to it unchanged."""

    def at(value, spec, f):
        when = clock.epoch(value)
        if f.now < when:
            return JD.Reading(due=False, next_at=when, every=0, unit="instant")
        return JD.Reading(due=True, scheduled=when, ordinal=1, every=0, unit="instant")

    JD.KINDS.register(at, "instant")
    try:
        one = job("once", cadence={"instant": clock.iso_at(T0)}, missed="once")
        assert not JD.evaluate(one, facts(T0 - 1)).due
        v = JD.evaluate(one, facts(T0 + 5))
        assert v.due and v.run_key == f"once@{clock.iso_at(T0)}"
        done = facts(T0 + 5, {"once": [ran(T0 + 1, key=v.run_key)]})
        assert JD.evaluate(one, done).state == "already-ran"
        with pytest.raises(ValueError):
            JD.KINDS.register(at, "instant")
    finally:
        JD.KINDS.unregister("instant")


def test_an_unknown_kind_is_reported_not_raised():
    v = JD.evaluate(job(cadence={"nope": 1}), facts(T0))
    assert not v.due and v.state == "unknown-kind"


def test_the_core_reads_no_clock():
    import inspect

    src = inspect.getsource(JD)
    for banned in ("time.time(", "time.monotonic(", "datetime.now(", "utcnow(", "CLOCK"):
        assert banned not in src, banned


def test_a_row_keeps_the_shape_ddflow_cadence_prints():
    row = JD.evaluate(job(), facts(T0)).row()
    assert {"cadence", "since", "every", "unit"} <= set(row)
    assert row["cadence"] == "j" and row["since"] == "never"


# -- the time grammar through the evaluator (SJ-time-spec) ---------------------------------------------------


def _zones():
    zoneinfo = pytest.importorskip("zoneinfo")
    try:
        return {
            "": zoneinfo.ZoneInfo("Europe/Sofia"),
            "Europe/Sofia": zoneinfo.ZoneInfo("Europe/Sofia"),
        }
    except zoneinfo.ZoneInfoNotFoundError:
        pytest.skip("no tz database on this host")


def _at(y, mo, d, h=0, mi=0, s=0):
    from datetime import UTC, datetime

    return datetime(y, mo, d, h, mi, s, tzinfo=UTC).timestamp()


def tjob(jid="t", *triggers, **kw):
    kw.setdefault("cadence", {})
    return JD.JobSpec(id=jid, triggers=tuple(triggers), **kw)


def tfacts(now, runs=None, *, created=None, zones=None, jid="t"):
    return JD.Facts(
        now=now,
        runs={k: tuple(v) for k, v in (runs or {}).items()},
        defined_at={jid: created} if created else {},
        zones=_zones() if zones is None else zones,
    )


def test_a_sofia_one_shot_is_due_once_then_done():
    job1 = tjob("t", ("at", "2026-12-01T09:00 Europe/Sofia"), missed="once")
    when = _at(2026, 12, 1, 7, 0)
    assert JD.evaluate(job1, tfacts(when - 1)).state == "not-due"
    v = JD.evaluate(job1, tfacts(when + 5))
    assert v.due and v.run_key == f"t@{clock.iso_at(when)}"
    done = tfacts(when + 60, {"t": [ran(when + 6)]})
    assert JD.evaluate(job1, done).state == "done"
    assert JD.evaluate(job1, tfacts(when + 10 * DAY, {"t": [ran(when + 6)]})).state == "done"


def test_a_missed_one_shot_runs_once_and_a_late_prompt_skips():
    when = _at(2026, 12, 1, 7, 0)
    once = tjob("t", ("at", "2026-12-01T09:00 Europe/Sofia"), missed="once")
    assert JD.evaluate(once, tfacts(when + 3 * 3600)).due, "a one-shot runs when late"
    late_prompt = tjob("t", ("at", "2026-12-01T09:00 Europe/Sofia"), missed="skip", grace_s=900.0)
    v = JD.evaluate(late_prompt, tfacts(when + 3 * 3600))
    assert v.state == "skipped" and v.next_at is None


T1, T2 = _at(2026, 12, 1, 7, 0), _at(2026, 12, 1, 8, 0)
ONE = ("at", "2026-12-01T07:00:00Z")
TWO = ("at", "2026-12-01T08:00:00Z")


def _state(job1, now, *runs):
    v = JD.evaluate(job1, tfacts(now, {"t": list(runs)}))
    return v.state, v.run_key


def test_a_manual_run_answers_no_occurrence_of_a_one_shot():
    """Bdc924ba3c6 (a): `schedule run` before the instant leaves the instant due."""
    job1 = tjob("t", ONE, missed="once")
    manual = ran(T1 - 1800, key=f"t@manual-{clock.iso_at(T1 - 1800)}")
    assert _state(job1, T1 - 60, manual)[0] == "not-due"
    assert _state(job1, T1 + 5, manual) == ("due", f"t@{clock.iso_at(T1)}")
    late = ran(T1 + 60, key=f"t@manual-{clock.iso_at(T1 + 60)}")
    assert _state(job1, T1 + 90, late)[0] == "due"


def test_each_instant_of_a_one_shot_with_two_is_run():
    """Bdc924ba3c6 (b), also when the first run ends after the second instant."""
    job1 = tjob("t", ONE, TWO, missed="once")
    first = ran(T1 + 5, key=f"t@{clock.iso_at(T1)}")
    assert _state(job1, T1 + 60, first)[0] == "not-due"
    assert _state(job1, T2 + 5, first) == ("due", f"t@{clock.iso_at(T2)}")
    slow = ran(T2 + 600, key=f"t@{clock.iso_at(T1)}")
    assert _state(job1, T2 + 700, slow) == ("due", f"t@{clock.iso_at(T2)}")
    second = ran(T2 + 5, key=f"t@{clock.iso_at(T2)}")
    assert _state(job1, T2 + 60, first, second)[0] == "done"


def test_two_missed_instants_are_one_run_the_newest():
    job1 = tjob("t", ONE, TWO, missed="once")
    v = JD.evaluate(job1, tfacts(T2 + 3600))
    assert v.run_key == f"t@{clock.iso_at(T2)}"
    assert _state(job1, T2 + 3700, ran(T2 + 3601, key=v.run_key))[0] == "done"


def test_a_new_instant_after_the_run_is_due_again():
    """Bdc924ba3c6 (c): the job is given a later time after it ran."""
    job1 = tjob("t", TWO, missed="once")
    assert _state(job1, T1 + 60, ran(T1 + 5, key=f"t@{clock.iso_at(T1)}"))[0] == "not-due"
    assert _state(job1, T2 + 5, ran(T1 + 5, key=f"t@{clock.iso_at(T1)}"))[0] == "due"


def test_a_run_recorded_without_a_key_answers_the_instants_before_it():
    """`cadence --ran` by hand, and the runs of logs from before run keys."""
    job1 = tjob("t", ONE, TWO, missed="once")
    assert _state(job1, T2 + 60, ran(T2 + 5))[0] == "done"
    assert _state(job1, T2 + 60, ran(T1 + 5)) == ("due", f"t@{clock.iso_at(T2)}")


def test_the_key_of_a_time_with_fractions_of_a_second_answers_it():
    job1 = tjob("t", ("in", "1h"), missed="once")
    created = T1 + 0.123456789
    v = JD.evaluate(job1, tfacts(created + 3700, created=created))
    again = tfacts(created + 9000, {"t": [ran(created + 3700, key=v.run_key)]}, created=created)
    assert v.due and JD.evaluate(job1, again).state == "done"


def test_two_times_less_than_a_millisecond_apart_are_two_times():
    near = ("at", "2026-12-01T07:00:00.000500Z")
    job1 = tjob("t", ONE, near, missed="once")
    first = ran(T1 + 0.0002, key=f"t@{clock.iso_at(T1)}")
    assert _state(job1, T1 + 1, first) == ("due", "t@2026-12-01T07:00:00.000500Z")


def test_a_cron_job_fires_each_occurrence_once_across_many_ticks():
    job1 = tjob("t", ("cron", "30 2 * * *"), missed="once")
    created = _at(2026, 3, 27, 12, 0)
    now, runs, fired = created, [], []
    end = _at(2026, 4, 3, 12, 0)
    while now < end:  # a lazy tick every 20 minutes over the 2026 spring-forward week
        v = JD.evaluate(job1, tfacts(now, {"t": runs}, created=created))
        if v.due:
            fired.append(v.run_key)
            runs.append(ran(now, key=v.run_key))
        now += 1200
    assert len(fired) == len(set(fired)) == 7, fired


def test_yearly_01_01_fires_once_a_year_on_a_fake_clock():
    job1 = tjob("t", ("calendar", "yearly 01-01"), missed="once")
    created = _at(2026, 6, 1)
    now, runs, fired = created, [], []
    while now < _at(2029, 6, 1):
        v = JD.evaluate(job1, tfacts(now, {"t": runs}, created=created))
        if v.due:
            fired.append(clock.iso_at(v.scheduled)[:10])
            runs.append(ran(now, key=v.run_key))
        now += 6 * 3600
    assert fired == ["2026-12-31", "2027-12-31", "2028-12-31"], (
        "Sofia midnight is the evening before in UTC"
    )


def test_a_clock_jump_back_does_not_fire_an_occurrence_twice():
    job1 = tjob("t", ("cron", "0 10 * * *"), missed="once")
    created = _at(2026, 6, 1)
    occurrence = _at(2026, 6, 2, 7, 0)  # 10:00 Sofia
    first = JD.evaluate(job1, tfacts(occurrence + 5, created=created))
    assert first.due
    recorded = {"t": [ran(occurrence + 5, key=first.run_key)]}
    for now in (occurrence + 6, occurrence - 600, occurrence + 1, occurrence + 3600):
        assert not JD.evaluate(job1, tfacts(now, recorded, created=created)).due, now


def test_an_in_trigger_counts_from_creation_and_says_so_without_one():
    job1 = tjob("t", ("in", "15m"), missed="once")
    created = _at(2026, 6, 1, 10, 0)
    assert not JD.evaluate(job1, tfacts(created + 600, created=created)).due
    assert JD.evaluate(job1, tfacts(created + 901, created=created)).due
    v = JD.evaluate(job1, tfacts(created + 901))
    assert v.state == "unavailable" and "creation" in v.reason


def test_a_zone_the_host_cannot_supply_makes_the_trigger_unavailable_never_utc():
    job1 = tjob("t", ("cron", "0 9 * * *"), tz="Europe/Sofia", missed="once")
    v = JD.evaluate(job1, tfacts(_at(2026, 6, 1), zones={}))
    assert v.state == "unavailable" and "zone" in v.reason and not v.due
    absolute = tjob("t", ("at", "2026-06-01T00:00:00Z"), missed="once")
    assert JD.evaluate(absolute, tfacts(_at(2026, 6, 1, 1, 0), zones={})).due, (
        "an instant needs no zone"
    )
    elapsed = tjob("t", ("every", "15m from 2026-06-01T00:00:00Z"), missed="once")
    assert JD.evaluate(elapsed, tfacts(_at(2026, 6, 1, 1, 0), zones={})).due


def test_several_triggers_are_one_run_and_text_outside_the_grammar_is_unavailable():
    both = tjob("t", ("at", "2026-06-01T00:00:00Z"), ("cron", "0 0 * * *"), missed="once")
    created = _at(2026, 5, 31)
    v = JD.evaluate(both, tfacts(_at(2026, 6, 1, 0, 5), created=created))
    assert v.due, "two triggers that fire together are ONE occurrence"
    bad = tjob("t", ("cron", "not a cron"), missed="once")
    assert JD.evaluate(bad, tfacts(_at(2026, 6, 1))).state == "unavailable"


def test_a_job_with_a_cadence_and_a_trigger_is_due_for_either():
    mixed = JD.JobSpec(
        id="t", cadence={"every_days": 7}, triggers=(("at", "2026-06-01T00:00:00Z"),), missed="once"
    )
    assert JD.evaluate(mixed, tfacts(_at(2026, 6, 1, 1, 0), zones={})).due


# -- a run answers its own occurrence, not every one before its record (B7fde6b92db) -------------

_NINE = 1_800_000_000.0 - 1_800_000_000.0 % DAY + 9 * 3600  # some day, 09:00 UTC


def _daily(now: float, *runs: JD.Run) -> JD.Verdict:
    job1 = tjob("daily", ("cron", "0 9 * * *"), missed="once", tz="UTC")
    zones = {**_zones(), "UTC": UTC}
    return JD.evaluate(
        job1, tfacts(now, {"daily": runs}, created=_NINE - 30 * DAY, zones=zones, jid="daily")
    )


def _key(at: float) -> str:
    return f"daily@{clock.iso_at(at)}"


def test_an_occurrence_that_fell_due_during_a_late_run_is_still_due():
    """08:59 starts yesterday's missed run, recorded at 09:01: today's 09:00 is not behind it."""
    late = JD.Run(at=_NINE + 60, key=_key(_NINE - DAY))
    v = _daily(_NINE + 300, late)
    assert v.due and v.run_key == _key(_NINE), v


def test_a_run_by_hand_answers_no_occurrence():
    by_hand = JD.Run(at=_NINE + 120, key=f"daily@manual-{clock.iso_at(_NINE + 120)}")
    yesterday = JD.Run(at=_NINE - 86000, key=_key(_NINE - DAY))
    assert _daily(_NINE + 300, yesterday, by_hand).run_key == _key(_NINE)


@pytest.mark.parametrize("key", [_key(_NINE), ""])
def test_the_occurrence_a_run_answered_is_not_due_again(key):
    """By the instant in its key; a run without a key answers what lay before its record."""
    v = _daily(_NINE + 300, JD.Run(at=_NINE + 60, key=key))
    assert not v.due and v.next_at == _NINE + DAY


def test_a_run_of_an_older_occurrence_recorded_last_does_not_open_a_newer_one():
    """Two clones merged: the record of the older occurrence came later."""
    today, yesterday = JD.Run(_NINE + 30, _key(_NINE)), JD.Run(_NINE + 90, _key(_NINE - DAY))
    assert not _daily(_NINE + 300, today, yesterday).due


def test_an_instant_finer_than_its_key_is_answered_by_it():
    """The key holds the instant rounded to the microsecond, and a job in a file counts from the
    tick's clock, which is finer: in about every third case the instant is later than its key. It
    never ran twice, since its key is known, but the verdict lost the time of the next run."""
    job1 = tjob("t", ("every", "1h"), missed="once")
    finer = 0
    for n in range(60):
        start = T0 + n * 0.0137137137
        due = JD.evaluate(job1, tfacts(start + 3700, created=start))
        assert due.due and due.scheduled is not None
        finer += due.scheduled > clock.epoch(due.run_key.partition("@")[2])
        runs = {"t": [ran(start + 3700, key=due.run_key)]}
        done = JD.evaluate(job1, tfacts(start + 3800, runs, created=start))
        assert not done.due and done.next_at == pytest.approx(start + 7200, abs=0.001), done
        assert JD.evaluate(job1, tfacts(start + 7300, runs, created=start)).due, start
    assert finer, "no case of the kind this test is about"


def test_the_start_of_the_clock_is_no_occurrence_however_it_is_rounded():
    """A new `every 1h` first runs an hour later, also when its start rounds up in a run key."""
    job1 = tjob("t", ("every", "1h"), missed="once")
    up = 0
    for n in range(60):
        start = T0 + n * 0.0137137137
        up += clock.epoch(clock.iso_at(start)) > start
        v = JD.evaluate(job1, tfacts(start + 10, created=start))
        assert not v.due and v.next_at == pytest.approx(start + 3600, abs=0.001), (start, v)
    assert up, "no case of the kind this test is about"


def test_an_occurrence_right_after_the_first_sighting_is_not_rounded_away():
    """Seen a tenth of a microsecond before 09:00: that occurrence is still ahead of it."""
    f = tfacts(_NINE + 1, zones={**_zones(), "UTC": UTC}, jid="daily")
    seen = _NINE - 2.4e-7
    assert seen < _NINE and clock.iso_at(seen) == clock.iso_at(_NINE)
    job1 = tjob("daily", ("cron", "0 9 * * *"), missed="once", tz="UTC")
    v = JD.evaluate(job1, replace(f, first_seen={"daily": seen}, counts_from={"daily": seen}))
    assert v.due and v.run_key == _key(_NINE), v
