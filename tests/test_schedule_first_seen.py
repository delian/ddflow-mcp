"""When a job's times count from (Bd3f00efbfd, B942275cfdb; operator Qdad5ac946a, Q6e327cf321).

A job in a file has no creation time in the log: the first tick that sees it records one, with the
agent that saw it, and nothing older runs. `in` and an unanchored `every` count from the last time
the job was enabled or its trigger changed, and the due instant of `in` is stored right then."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from test_schedule_tick import NOTE, proj, runs  # noqa: F401 -- fixtures

import ddflow.api.schedule_tick as API
from ddflow.adapters.fakes.clock import FakeClock
from ddflow.api import schedule as A
from ddflow.api import schedule_author as SA
from ddflow.config import Config
from ddflow.core import clock
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import schedule_tick as ST

MINUTE, HOUR, DAY = 60.0, 3600.0, 86400.0


@pytest.fixture
def at(monkeypatch):
    """One clock for the authoring commands, the tick and the folded events."""
    fake = FakeClock(time.time())
    for module in (A, SA, API):
        monkeypatch.setattr(module, "CLOCK", fake)
    return fake


def _file_job(repo: Path, name: str, trigger: str, **extra: str) -> None:
    d = repo / ".ddflow" / "schedules"
    d.mkdir(parents=True, exist_ok=True)
    more = "".join(f"{k} = {v}\n" for k, v in extra.items())
    (d / f"{name}.toml").write_text(
        f'id = "{name}"\nmisfire = "coalesce"\n{more}'
        f'triggers = [{{ kind = "time", {trigger} }}]\n'
        'action = { kind = "note", text = "audit" }\n'
    )


def define(repo, jid, **spec):
    out = A.schedule_define(repo, jid, {"action": NOTE, "misfire": "run_once", **spec})
    assert out.exit == 0, out.reason


def _tick(repo, at, agent="lane-a"):
    env = ST.TickEnv(repo, Config.load(repo), EventLog(repo, agent), at, force=True)
    return ST.run(env, stages=["jobs"])


def _events(repo, kind):
    return [e for e in EventLog(repo).read_all() if e.kind == kind]


def _state(repo):
    return fold(EventLog(repo).read_all(), strict=False)


# -- a job in a file ---------------------------------------------------------------------------


def test_a_new_file_job_never_runs_an_occurrence_from_before_it_was_seen(proj, runs, at):  # noqa: F811
    """The falsifier: a yearly job added in December ran at once for the first of January."""
    month = clock.iso_at(at.wall() - 40 * DAY)[5:10].replace("-", " ").split()
    _file_job(proj, "yearly", f'cron = "0 0 {int(month[1])} {int(month[0])} *"')
    for _ in range(3):
        _tick(proj, at)
        at.advance(HOUR)
    assert runs == []
    at.advance(330 * DAY)
    _tick(proj, at)
    assert [r["job"] for r in runs] == ["yearly"], "the next one runs"


@pytest.mark.parametrize("trigger", ['every = "30m"', 'in = "30m"'])
def test_a_file_job_counts_from_the_first_tick_that_saw_it(proj, runs, at, trigger):  # noqa: F811
    _file_job(proj, "soon", trigger)
    _tick(proj, at)
    at.advance(29 * MINUTE)
    _tick(proj, at)
    assert runs == []
    at.advance(2 * MINUTE)
    _tick(proj, at)
    assert [r["job"] for r in runs] == ["soon"]


def test_the_first_sighting_is_one_event_with_its_time_and_agent(proj, runs, at):  # noqa: F811
    _file_job(proj, "soon", 'in = "30m"')
    _tick(proj, at, agent="lane-a")
    at.advance(MINUTE)
    _tick(proj, at, agent="lane-b")
    (seen,) = _events(proj, "schedule.seen")
    assert (seen.subject, seen.agent) == ("soon", "lane-a")
    assert seen.data["now"] == pytest.approx(at.wall() - MINUTE, abs=1)
    assert clock.epoch(seen.data["due"]["30m"]) == pytest.approx(at.wall() + 29 * MINUTE, abs=1)
    _file_job(proj, "soon", 'in = "10m"')  # another trigger starts the clock again
    _tick(proj, at, agent="lane-b")
    assert len(_events(proj, "schedule.seen")) == 2


def test_a_dry_run_and_a_disabled_file_job_record_no_sighting(proj, runs, at):  # noqa: F811
    _file_job(proj, "off", 'in = "30m"', enabled="false")
    _tick(proj, at)
    _file_job(proj, "soon", 'in = "30m"')
    env = ST.TickEnv(proj, Config.load(proj), EventLog(proj, "x"), at, dry_run=True, force=True)
    ST.run(env, stages=["jobs"])
    assert _events(proj, "schedule.seen") == []


def test_an_instant_that_passed_before_the_file_was_seen_never_runs(proj, runs, at):  # noqa: F811
    past = clock.iso_at(at.wall() - DAY, timespec="seconds").replace("+00:00", "Z")
    _file_job(proj, "late", f'at = "{past}"')
    _tick(proj, at)
    at.advance(HOUR)
    _tick(proj, at)
    assert runs == []
    row = next(
        r
        for r in A.schedule_due(proj, now=at.wall(), show_all=True).data["jobs"]
        if "late" in r.values()
    )
    assert row["state"] == "unavailable" and "before" in row["reason"]


# -- a job in the log --------------------------------------------------------------------------


def test_in_counts_from_the_enable_and_stores_the_instant(proj, runs, at):  # noqa: F811
    """An agent's job starts disabled; enabled two hours later it ran at once, while the answer
    promised 30 minutes."""
    define(proj, "soon", triggers=[{"kind": "time", "in": "30m"}], enabled=False)
    at.advance(2 * HOUR)
    out = SA.set_enabled(proj, "soon", True)
    assert out.exit == 0, out.reason
    promised = out.data["next_fires"][0]["utc"]
    stored = _events(proj, "schedule.updated")[-1].data["due"]["30m"]
    assert stored.startswith(promised.removesuffix("Z")), (stored, promised)
    _tick(proj, at)
    assert runs == []
    at.advance(31 * MINUTE)
    _tick(proj, at)
    assert len(runs) == 1


def test_another_edit_does_not_start_the_clock_again_and_is_echoed_truly(proj, runs, at):  # noqa: F811
    define(proj, "soon", triggers=[{"kind": "time", "in": "30m"}])
    first = _events(proj, "schedule.defined")[-1].data["due"]["30m"]
    at.advance(20 * MINUTE)
    out = A.schedule_update(proj, "soon", {"title": "another title"})
    assert first.startswith(out.data["next_fires"][0]["utc"].removesuffix("Z"))
    out = A.schedule_update(proj, "soon", {"triggers": [{"kind": "time", "in": "40m"}]})
    again = _events(proj, "schedule.updated")[-1].data["due"]["40m"]
    assert clock.epoch(again) == pytest.approx(at.wall() + 40 * MINUTE, abs=1)
    at.advance(39 * MINUTE)
    _tick(proj, at)
    assert runs == []


def test_an_overdue_one_shot_runs_once_and_says_that_it_was_late(proj, runs, at):  # noqa: F811
    define(proj, "soon", triggers=[{"kind": "time", "in": "30m"}])
    at.advance(5 * HOUR)  # nothing ran ddflow meanwhile
    _tick(proj, at)
    at.advance(HOUR)
    _tick(proj, at)
    assert len(runs) == 1
    (done,) = _events(proj, "schedule.fire.finished")
    assert done.data["outcome"] == "ran" and "late by 4.5h" in done.data["reason"]


def test_an_overdue_one_shot_past_its_expiry_is_recorded_skipped_once(proj, runs, at):  # noqa: F811
    ends = clock.iso_at(at.wall() + HOUR, timespec="seconds").replace("+00:00", "Z")
    define(proj, "soon", triggers=[{"kind": "time", "in": "30m"}], expires_at=ends)
    at.advance(5 * HOUR)
    for _ in range(2):
        assert ST.pending(proj, Config.load(proj), _state(proj), at.wall()) == (
            not _events(proj, "schedule.fire.finished")
        )
        _tick(proj, at)
    assert runs == []
    (done,) = _events(proj, "schedule.fire.finished")
    assert done.data["outcome"] == "skipped" and "expired" in done.data["reason"]


def test_a_job_whose_events_store_no_due_instant_still_counts_from_the_change(proj, runs, at):  # noqa: F811
    """Records of an older ddflow: the time of the event stands in."""
    log = EventLog(proj, "old")
    log.append(
        "schedule.defined",
        "soon",
        {"triggers": [{"kind": "time", "in": "30m"}], "action": NOTE, "enabled": True},
    )
    _tick(proj, at)
    assert runs == []
    at.advance(31 * MINUTE)
    _tick(proj, at)
    assert len(runs) == 1


@pytest.mark.parametrize("every", ["30m", "1d"])
@pytest.mark.parametrize("restart", ["enable", "trigger"])
def test_every_waits_one_whole_step_after_the_clock_starts(proj, runs, at, every, restart):  # noqa: F811
    """The instant of the enable or of the trigger change is not an occurrence itself."""
    if restart == "enable":
        define(proj, "often", triggers=[{"kind": "time", "every": every}], enabled=False)
        assert SA.set_enabled(proj, "often", True).exit == 0
    else:
        define(proj, "often", triggers=[{"kind": "time", "every": "6w"}])
        out = A.schedule_update(proj, "often", {"triggers": [{"kind": "time", "every": every}]})
        assert out.exit == 0, out.reason
    step = {"30m": 30 * MINUTE, "1d": DAY}[every]
    _tick(proj, at)
    at.advance(step - 5 * MINUTE)
    _tick(proj, at)
    assert runs == []
    at.advance(6 * MINUTE)
    _tick(proj, at)
    assert len(runs) == 1


def test_the_same_definition_again_echoes_the_clock_that_runs(proj, at):  # noqa: F811
    spec = {"triggers": [{"kind": "time", "in": "30m"}], "action": NOTE}
    first = A.schedule_define(proj, "soon", spec).data["next_fires"]
    at.advance(20 * MINUTE)
    again = A.schedule_define(proj, "soon", {**spec, "title": "another title"})
    assert again.data["next_fires"] == first
    assert "due" not in _events(proj, "schedule.defined")[-1].data
    held = SA.pause(proj, "soon", until="5m", now=at.wall())
    assert held.data["next_fires"] == first
    ended = SA.set_enabled(proj, "soon", True)
    assert ended.exit == 0 and ended.data["next_fires"] == first
