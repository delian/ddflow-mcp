"""Due evaluation for scheduled jobs (B-sched-due, D-schedule-semantics-2026-11-23).

`ddflow.core.jobdue` is pure: it is handed the facts (now, the runs, the completion counts) and reads
no clock, so every case below runs at a chosen instant. What it must do: the existing
`every_days` / `every_tasks` / `every_phases` kinds through the evaluator's KIND SEAM (the closed
time grammar of SJ-time-spec plugs more kinds into the same seam); needs (Makefile semantics);
missed policy (skip drops a late occurrence, once runs it, both coalesce to ONE run); jitter (a
deterministic spread); run keys (job + scheduled instant) so one occurrence runs once."""

from __future__ import annotations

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
    """What SJ-time-spec does: a new cadence kind is a function from (value, job, facts) to a
    reading; policy, needs, jitter and run keys then apply to it unchanged."""

    def at(value, spec, f):
        when = clock.epoch(value)
        if f.now < when:
            return JD.Reading(due=False, next_at=when, every=0, unit="instant")
        return JD.Reading(due=True, scheduled=when, ordinal=1, every=0, unit="instant")

    JD.KINDS.register(at, "at")
    try:
        one = job("once", cadence={"at": clock.iso_at(T0)}, missed="once")
        assert not JD.evaluate(one, facts(T0 - 1)).due
        v = JD.evaluate(one, facts(T0 + 5))
        assert v.due and v.run_key == f"once@{clock.iso_at(T0)}"
        done = facts(T0 + 5, {"once": [ran(T0 + 1, key=v.run_key)]})
        assert JD.evaluate(one, done).state == "already-ran"
        with pytest.raises(ValueError):
            JD.KINDS.register(at, "at")
    finally:
        JD.KINDS.unregister("at")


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
