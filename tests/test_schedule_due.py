"""`ddflow schedule due` over the real log and definitions (B-sched-due).

The pure rules are in tests/test_jobdue_core.py. Here: the `[cadence]` passes, now jobs, are due
exactly when `ddflow cadence` says (count and calendar parity, at the same instant); a defined job
is judged with its own policy; and `now` is an argument the whole way, never read in the evaluation."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.api import schedule as A
from ddflow.config import Config
from ddflow.core import clock
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import cadence as CAD
from ddflow.services import jobdue as SJ
from ddflow.services import schedule as SV

DAY = 86400.0


@pytest.fixture
def proj(repo: Path) -> Path:
    assert run_cli(repo, "init")[0] == 0
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "p"})
    return repo


def _complete(repo: Path, n: int, start: int = 0) -> None:
    log = EventLog(repo, "seed")
    for i in range(start, start + n):
        log.append("task.added", f"T{i}", {"parent": "P1", "title": f"t{i}", "globs": []})
        log.append("item.completed", f"T{i}", {})


def _state(repo: Path):
    return fold(EventLog(repo, "seed").read_all())


def _old_rows(repo: Path, now: float, names: set[str]) -> dict[str, tuple]:
    """What `ddflow cadence` computes for the count and calendar passes, by name."""
    cfg, st = Config.load(repo), _state(repo)
    cal = SV.calendar(cfg)
    rows = CAD.count_due(st, cfg, replaced=set(cal)) + SV.calendar_due(st, cal, now)
    return {
        r["cadence"]: (r["since"], r["every"], r["unit"]) for r in rows if r["cadence"] in names
    }


def _new_rows(repo: Path, now: float, names: set[str]) -> dict[str, tuple]:
    cfg, st = Config.load(repo), _state(repo)
    defs = SV.definitions(repo, cfg, st)
    verdicts = SJ.evaluate(cfg, st, defs, now)
    return {
        v.job: (v.row()["since"], v.every, v.unit) for v in verdicts if v.due and v.job in names
    }


COUNT_NAMES = {name for name, _k, _u in SV.COUNT_PASSES}


def test_the_count_passes_are_due_exactly_when_cadence_says(proj):
    assert run_cli(proj, "config", "cadence.integration_tests_every_tasks", "3")[0] == 0
    assert run_cli(proj, "config", "cadence.architecture_review_every_phases", "1")[0] == 0
    now = 1_900_000_000.0
    for done in (0, 2, 3, 5, 6, 9):
        _complete(proj, done - (_state_done(proj)))
        assert _new_rows(proj, now, COUNT_NAMES) == _old_rows(proj, now, COUNT_NAMES), done
    # a recorded run moves the baseline for both
    assert run_cli(proj, "cadence", "--ran", "integration_tests")[0] == 0
    _complete(proj, 2, start=100)
    assert _new_rows(proj, now, COUNT_NAMES) == _old_rows(proj, now, COUNT_NAMES)
    _complete(proj, 1, start=200)
    new = _new_rows(proj, now, COUNT_NAMES)
    assert new == _old_rows(proj, now, COUNT_NAMES) and "integration_tests" in new


def _state_done(repo: Path) -> int:
    return SV.done_counts(_state(repo))[0]


def test_a_calendar_pass_is_due_exactly_when_cadence_says_at_every_instant(proj):
    assert run_cli(proj, "config", "cadence.every_days", '["weekly_probe=7"]')[0] == 0
    names = {"weekly_probe"}
    t0 = 1_900_000_000.0
    assert _new_rows(proj, t0, names) == _old_rows(proj, t0, names), "never run: both due"
    assert run_cli(proj, "cadence", "--ran", "weekly_probe")[0] == 0
    ran_at = SJ.run_of(_state(proj).cadences["weekly_probe"][-1]).at
    for days in (0, 1, 6.999, 7, 7.5, 20, 400):
        at = ran_at + days * DAY
        assert _new_rows(proj, at, names) == _old_rows(proj, at, names), days


def test_schedule_due_json_runs_at_the_instant_it_is_given(proj):
    assert run_cli(proj, "config", "cadence.every_days", '["weekly_probe=7"]')[0] == 0
    assert run_cli(proj, "cadence", "--ran", "weekly_probe")[0] == 0
    ran_at = SJ.run_of(_state(proj).cadences["weekly_probe"][-1]).at
    soon = clock.iso_at(ran_at + 3 * DAY)
    later = clock.iso_at(ran_at + 8 * DAY)
    code, out, _ = run_cli(proj, "--json", "schedule", "due", "--now", soon)
    assert code in (0, 2) and "weekly_probe" not in out  # other passes may be due; not this one
    code, out, err = run_cli(proj, "--json", "schedule", "due", "--now", later)
    assert code == 0, (out, err)
    row = next(r for r in json.loads(out) if r["cadence"] == "weekly_probe")
    assert row["state"] == "due" and row["run_key"].startswith("weekly_probe@")
    assert row["every"] == 7 and row["unit"] == "days"


def test_all_lists_the_jobs_that_are_not_due_with_why(proj):
    assert (
        A.schedule_define(proj, "off", {"cadence": {"every_days": 1}, "enabled": False}).exit == 0
    )
    assert A.schedule_define(proj, "up", {"cadence": {"every_days": 1}}).exit == 0
    assert (
        A.schedule_define(proj, "down", {"cadence": {"every_days": 1}, "needs": ["up"]}).exit == 0
    )
    code, out, err = run_cli(proj, "--json", "schedule", "due", "--all")
    assert code in (0, 2), (out, err)
    jobs = {r["cadence"]: r for r in json.loads(out)}
    assert jobs["off"]["state"] == "disabled"
    assert jobs["up"]["state"] == "due"
    assert jobs["down"]["state"] == "waiting" and jobs["down"]["waiting_on"] == ["up"]
    text = run_cli(proj, "schedule", "due", "--all")[1]
    assert "waiting" in text and "disabled" in text


def test_a_defined_job_is_judged_with_its_own_missed_policy(proj):
    assert (
        A.schedule_define(proj, "audit", {"cadence": {"every_days": 7}, "missed": "skip"}).exit == 0
    )
    assert (
        A.schedule_define(proj, "sweep", {"cadence": {"every_days": 7}, "missed": "once"}).exit == 0
    )
    log = EventLog(proj, "seed")
    for name in ("audit", "sweep"):
        log.append("cadence.ran", name, {"result": "", "evidence": {}})
    st = _state(proj)
    ran_at = max(SJ.run_of(r).at for r in st.cadences.get("sweep", []))
    now = ran_at + 3 * 7 * DAY + 3 * DAY  # three periods and three days on: late
    cfg = Config.load(proj)
    by = {v.job: v for v in SJ.evaluate(cfg, st, SV.definitions(proj, cfg, st), now)}
    assert by["audit"].state == "skipped" and by["sweep"].state == "due"


def test_the_evaluation_takes_its_instant_from_the_caller_not_a_clock(proj):
    """`now` is an argument: the same state judged at two instants gives two answers."""
    assert A.schedule_define(proj, "j", {"cadence": {"every_days": 7}, "missed": "once"}).exit == 0
    log = EventLog(proj, "seed")
    log.append("cadence.ran", "j", {"result": "", "evidence": {}})
    ran_at = SJ.run_of(_state(proj).cadences["j"][-1]).at
    cfg, st = Config.load(proj), _state(proj)
    defs = SV.definitions(proj, cfg, st)
    assert not next(v for v in SJ.evaluate(cfg, st, defs, ran_at + DAY) if v.job == "j").due
    assert next(v for v in SJ.evaluate(cfg, st, defs, ran_at + 8 * DAY) if v.job == "j").due


def test_a_run_recorded_with_a_key_and_an_outcome_is_read_back_as_one(proj):
    """`cadence.ran` evidence carries the run key and an outcome; a failed run does not satisfy a `needs`."""
    log = EventLog(proj, "seed")
    log.append("cadence.ran", "j", {"result": "", "evidence": {"key": "j@k", "outcome": "failed"}})
    log.append("cadence.ran", "j", {"result": "", "evidence": {"note": "plain"}})
    runs = [SJ.run_of(r) for r in _state(proj).cadences["j"]]
    assert [(r.key, r.ok) for r in runs] == [("j@k", False), ("", True)]


def test_the_policy_in_force_follows_sj_fields_misfire_then_the_legacy_missed_then_what_the_job_does(
    proj,
):
    """`misfire` wins; else `missed = once`; else by the action kind: a command coalesces, a prompt
    (a stale prompt acts on stale assumptions) skips, and the grace is the job's `grace_s`."""
    from ddflow.core.records.content import Schedule

    def policy(**kw):
        return SJ.policy_of(Schedule(id="j", cadence={"every_days": 1}, **kw))

    assert policy(misfire="skip", missed="once") == "skip"
    assert policy(misfire="run_once") == "once" and policy(misfire="coalesce") == "once"
    assert policy(missed="once") == "once"
    assert policy(action={"kind": "command", "argv": ["true"]}) == "once"
    assert policy(action={"kind": "prompt", "template": "x"}) == "skip"
    assert policy() == "skip"
    d = SV.Defined(Schedule(id="j", cadence={"every_days": 1}, grace_s=90), SV.SOURCE_LOG)
    assert SJ.spec_of(d).grace_s == 90.0


# -- the time grammar end to end (SJ-time-spec) ---------------------------------------------------------------

ONCE = {
    "triggers": [{"kind": "time", "at": "2026-12-01T09:00 Europe/Sofia"}],
    "misfire": "run_once",
    "action": {"kind": "note", "text": "ping"},
}


def _due_json(proj, now):
    code, out, err = run_cli(proj, "--json", "schedule", "due", "--all", "--now", now)
    assert code in (0, 2), (out, err)
    return {r["cadence"]: r for r in json.loads(out)}


def test_a_one_shot_runs_once_is_recorded_with_its_key_and_switches_itself_off(proj):
    pytest.importorskip("zoneinfo")
    assert A.schedule_define(proj, "once", dict(ONCE)).exit == 0
    before, after = "2026-12-01T06:59:00Z", "2026-12-01T07:01:00Z"
    assert _due_json(proj, before)["once"]["state"] == "not-due"
    row = _due_json(proj, after)["once"]
    assert row["state"] == "due" and row["run_key"] == "once@2026-12-01T07:00:00.000000Z"
    # the run is recorded with the key of the occurrence it answered
    code, out, err = run_cli(proj, "cadence", "--ran", "once")
    assert code == 0, (out, err)
    st = _state(proj)
    assert SJ.run_of(st.cadences["once"][-1]).at > 0
    assert st.schedules["once"].enabled is False, "a one-shot switches itself off after its run"
    assert [r["evidence"].get("key", "") for r in st.cadences["once"]] in (
        [""],  # run before the instant on this machine's clock: no key
        ["once@2026-12-01T07:00:00.000000Z"],
    )


def test_a_one_shot_that_ran_is_done_whatever_the_clock_says(proj):
    pytest.importorskip("zoneinfo")
    assert A.schedule_define(proj, "once", dict(ONCE)).exit == 0
    assert run_cli(proj, "cadence", "--ran", "once")[0] == 0
    for now in ("2026-12-01T07:01:00Z", "2030-01-01T00:00:00Z", "2020-01-01T00:00:00Z"):
        assert _due_json(proj, now)["once"]["state"] in ("done", "disabled"), now


def test_cadence_still_refuses_a_name_that_is_no_job_and_no_pass(proj):
    code, _out, err = run_cli(proj, "cadence", "--ran", "no_such_pass_anywhere")
    assert code == 1 and "unknown cadence name" in err + _out


def test_a_trigger_outside_the_grammar_is_refused_at_the_write(proj):
    out = A.schedule_define(
        proj,
        "bad",
        {
            "triggers": [{"kind": "time", "cron": "not a cron"}],
            "action": {"kind": "note", "text": "x"},
        },
    )
    assert out.exit != 0 and "cron" in out.reason
