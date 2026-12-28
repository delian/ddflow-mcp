"""SJ-tick: the lazy schedule tick -- claim before fire, at-most-once start, misfire, coalesce,
overlap, crash recovery, wall-clock jumps, caps and budget, and read verbs that write nothing.

Every instant is a `FakeClock`'s (the Clock port); the events' own timestamps are real, so a fake
clock starts at the real now and is advanced. The runner of an action kind is registered in the test,
as SJ-actions will do: with none, the tick claims nothing."""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

import ddflow.api.schedule_tick as API
from ddflow.adapters.fakes.clock import FakeClock
from ddflow.api import schedule as A
from ddflow.config import Config
from ddflow.core import schedule_fire as SF
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import schedule_tick as ST

DAY = 86400.0
NOTE = {"kind": "note", "text": "audit the queue"}


@pytest.fixture
def proj(repo: Path) -> Path:
    assert run_cli(repo, "init")[0] == 0
    return repo


@pytest.fixture
def runs():
    """A runner for `note` actions that records each run, and the log it saw when it ran."""
    seen: list[dict] = []

    def runner(ctx: ST.FireCtx) -> ST.FireResult:
        kinds = [e.kind for e in ctx.env.log.read_all()]
        seen.append({"job": ctx.job.id, "key": ctx.key, "kinds": kinds})
        return ST.FireResult(SF.RAN, "did it")

    ST.RUNNERS.register(runner, "note")
    yield seen
    ST.RUNNERS.unregister("note")


def define(repo: Path, jid: str = "audit", **spec) -> None:
    out = A.schedule_define(
        repo, jid, {"cadence": {"every_days": 1}, "action": NOTE, "misfire": "run_once", **spec}
    )
    assert out.exit == 0, out.reason


def env_for(repo: Path, clk: FakeClock, *, agent: str = "s1", **kw) -> ST.TickEnv:
    return ST.TickEnv(repo, Config.load(repo), EventLog(repo, agent), clk, **kw)


def now_clock() -> FakeClock:
    return FakeClock(wall=time.time() + 5)


def events(repo: Path) -> list:
    return EventLog(repo, "reader").read_all()


def kinds(repo: Path) -> list[str]:
    return [e.kind for e in events(repo)]


def fires(repo: Path, job: str = "audit") -> list[dict]:
    return fold(events(repo), strict=False).schedule_fires.get(job, [])


def tick(repo: Path, clk: FakeClock, **kw) -> ST.TickReport:
    return ST.run(env_for(repo, clk, **kw))


# -- claim before fire, at most once --------------------------------------------------------------


def test_a_due_job_is_claimed_before_it_runs_and_finished_after(proj, runs):
    define(proj)
    rep = tick(proj, now_clock())
    assert [r.state for r in rep.rows] == ["ran"]
    assert len(runs) == 1
    # the runner already found its own claim in the log: written BEFORE anything ran
    assert "schedule.fire.claimed" in runs[0]["kinds"]
    assert "schedule.fire.finished" not in runs[0]["kinds"]
    done = fires(proj)
    assert len(done) == 1 and done[0]["state"] == "ran" and done[0]["key"] == runs[0]["key"]
    assert "cadence.ran" in kinds(proj)  # the evaluator reads the occurrence as done


def test_the_same_occurrence_is_never_fired_twice(proj, runs):
    define(proj)
    clk = now_clock()
    tick(proj, clk)
    again = tick(proj, clk)
    assert len(runs) == 1
    assert not again.rows


def test_two_ticks_at_once_fire_once(proj, runs):
    define(proj)
    clk = now_clock()
    start = threading.Barrier(6)
    reports: list[ST.TickReport] = []

    def go(i: int) -> None:
        env = env_for(proj, clk, agent=f"s{i}")
        start.wait()
        reports.append(ST.run(env))

    threads = [threading.Thread(target=go, args=(i,)) for i in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(runs) == 1
    assert kinds(proj).count("schedule.fire.claimed") == 1
    assert sum(len(r.fired()) for r in reports) == 1


def test_a_second_claim_of_one_key_is_counted_not_replacing(proj):
    log = EventLog(proj, "s1")
    data = {"job": "j", "key": "j@x", "scheduled": "x", "now": 5.0, "ttl_s": 60, "via": "t"}
    log.append("schedule.fire.claimed", "j", {**data, "session": "a"})
    EventLog(proj, "s2").append("schedule.fire.claimed", "j", {**data, "session": "b"})
    (entry,) = fires(proj, "j")
    assert entry["claims"] == 2 and entry["session"] == "a"


# -- coalesce, misfire, jitter --------------------------------------------------------------------


def test_ten_days_of_outage_is_one_run_not_ten(proj, runs):
    define(proj)
    clk = now_clock()
    tick(proj, clk)
    clk.advance(10 * DAY + 60)
    rep = tick(proj, clk)
    assert [r.state for r in rep.rows] == ["ran"]
    assert len(runs) == 2  # the first run, and ONE for the ten missed days


def test_a_late_occurrence_of_a_skip_job_is_recorded_skipped_once(proj, runs):
    define(proj, misfire="skip", grace_s=3600)
    clk = now_clock()
    tick(proj, clk)
    clk.advance(3.5 * DAY)  # the newest occurrence is half a day old: past its grace
    rep = tick(proj, clk)
    assert [r.state for r in rep.rows] == ["skipped"]
    assert "missed" in rep.rows[0].reason
    assert len(runs) == 1
    again = tick(proj, clk)
    assert not again.rows  # the history says why, once
    assert kinds(proj).count("schedule.fire.finished") == 2  # the run, and the skip


def test_a_cadence_pass_is_a_reminder_not_a_fire(proj, runs):
    # `[cadence]` jobs are due on a fresh project; the tick leaves them to `ddflow cadence`
    before = len(events(proj))
    rep = tick(proj, now_clock())
    assert not rep.rows and len(events(proj)) == before


# -- overlap --------------------------------------------------------------------------------------


def _claim(proj, job: str, key: str, now: float, ttl: int = 3600) -> None:
    EventLog(proj, "other").append(
        "schedule.fire.claimed",
        job,
        {"job": job, "key": key, "scheduled": "", "now": now, "ttl_s": ttl, "via": "tick"},
    )


def test_an_occurrence_is_skipped_while_the_job_is_running(proj, runs):
    define(proj)
    clk = now_clock()
    _claim(proj, "audit", "audit@elsewhere", clk.wall())
    rep = tick(proj, clk)
    assert [r.state for r in rep.rows] == ["skipped"] and "overlap" in rep.rows[0].reason
    assert not runs
    assert not tick(proj, clk).rows  # recorded once


def test_a_job_in_a_shared_group_blocks_its_neighbour(proj, runs):
    define(proj, "a", concurrency_group="g")
    define(proj, "b", concurrency_group="g")
    clk = now_clock()
    _claim(proj, "a", "a@elsewhere", clk.wall())
    rep = tick(proj, clk)
    states = {r.job: r.state for r in rep.rows}
    assert states == {"b": "skipped"} or states.get("b") == "skipped"
    assert [r["job"] for r in runs] == []


def test_overlap_allow_runs_beside_a_live_claim(proj, runs):
    define(proj, overlap="allow")
    clk = now_clock()
    _claim(proj, "audit", "audit@elsewhere", clk.wall())
    assert [r.state for r in tick(proj, clk).rows] == ["ran"]


# -- crash recovery -------------------------------------------------------------------------------


def test_a_claim_that_died_is_interrupted_after_its_ttl_and_never_refired(proj):
    define(proj)

    def dies(ctx):
        raise KeyboardInterrupt  # not an Exception: the process is gone; nothing is recorded

    ST.RUNNERS.register(dies, "note")
    clk = now_clock()
    try:
        with pytest.raises(KeyboardInterrupt):
            tick(proj, clk)
    finally:
        ST.RUNNERS.unregister("note")
    assert fires(proj)[0]["state"] == "claimed"
    seen: list[str] = []
    ST.RUNNERS.register(lambda c: seen.append(c.key) or ST.FireResult(), "note")
    try:
        assert not tick(proj, clk).rows  # inside the ttl: still running, nothing to do
        clk.advance(3601)
        rep = tick(proj, clk)
    finally:
        ST.RUNNERS.unregister("note")
    assert [r.state for r in rep.rows][:1] == ["interrupted"]
    assert fires(proj)[0]["state"] == "interrupted"
    assert not [k for k in seen if k == fires(proj)[0]["key"]]  # that occurrence is done


def test_a_runner_that_raises_is_a_failed_run_recorded_as_such(proj):
    define(proj)
    ST.RUNNERS.register(lambda c: 1 / 0, "note")
    try:
        rep = tick(proj, now_clock())
    finally:
        ST.RUNNERS.unregister("note")
    assert [r.state for r in rep.rows] == ["failed"] and "ZeroDivisionError" in rep.rows[0].reason
    ran = [e for e in events(proj) if e.kind == "cadence.ran"]
    assert ran and ran[-1].data["evidence"]["outcome"] == "failed"


# -- the wall clock -------------------------------------------------------------------------------


def test_a_clock_set_back_fires_nothing_until_it_catches_up(proj, runs):
    define(proj, "a")
    define(proj, "b", cadence={"every_days": 1})
    clk = now_clock()
    tick(proj, clk)
    clk.jump_wall(-3600)
    define(proj, "c")
    rep = tick(proj, clk)
    assert not rep.rows and rep.stopped.startswith("clock")
    clk.jump_wall(3600 + 1)
    assert [r.job for r in tick(proj, clk).rows] == ["c"]


# -- bounds ---------------------------------------------------------------------------------------


def test_the_per_tick_cap_leaves_the_rest_due_and_says_so(proj, runs):
    for j in ("a", "b", "c"):
        define(proj, j)
    clk = now_clock()
    env = env_for(proj, clk)
    env.cfg.scheduler.max_fires_per_tick = 2
    rep = ST.run(env)
    assert [r.job for r in rep.rows] == ["a", "b"]
    assert "max_fires_per_tick" in rep.stopped
    assert [r.job for r in tick(proj, clk).rows] == ["c"]


def test_the_hourly_cap_counts_every_claim(proj, runs):
    for j in ("a", "b"):
        define(proj, j)
    env = env_for(proj, now_clock())
    env.cfg.triggers.max_fires_per_hour = 1
    rep = ST.run(env)
    assert len(rep.rows) == 1 and "max_fires_per_hour" in rep.stopped


def test_an_exhausted_time_budget_stops_before_any_claim(proj, runs):
    define(proj)
    clk = now_clock()
    env = env_for(proj, clk)
    env.deadline = clk.monotonic() - 1
    rep = ST.run(env)
    assert (
        rep.stopped.startswith("budget") and not runs and "schedule.fire.claimed" not in kinds(proj)
    )


def test_a_job_with_no_runner_is_not_claimed(proj):
    define(proj)
    before = len(events(proj))
    rep = tick(proj, now_clock())
    assert [r.state for r in rep.rows] == ["no-runner"]
    assert len(events(proj)) == before


def test_the_off_knob_stops_the_automatic_tick_but_not_the_verb(proj, runs):
    define(proj)
    env = env_for(proj, now_clock())
    env.cfg.scheduler.tick = "off"
    assert ST.run(env).stopped.startswith("off") and not runs
    env.force = True
    assert [r.state for r in ST.run(env).rows] == ["ran"]


# -- read verbs write nothing ---------------------------------------------------------------------


def test_a_dry_run_writes_nothing(proj, runs):
    define(proj)
    before = len(events(proj))
    rep = tick(proj, now_clock(), dry_run=True)
    assert [r.state for r in rep.rows] == ["would-fire"] and not runs
    assert len(events(proj)) == before


def test_the_read_verbs_append_zero_events(proj, runs):
    define(proj)
    before = len(events(proj))
    for argv in (["schedule", "list"], ["schedule", "due"], ["schedule", "show", "audit"]):
        run_cli(proj, *argv)
    assert len(events(proj)) == before and not runs


def test_an_idle_tick_writes_nothing_and_a_triggerless_repo_is_not_scanned(proj, runs):
    before = len(events(proj))
    rep = tick(proj, now_clock())
    assert not rep.rows and not rep.stages and len(events(proj)) == before


def test_the_service_never_reads_the_wall_clock_itself():
    src = (Path(ST.__file__)).read_text()
    assert "time.time" not in src and "import time" not in src and "datetime.now" not in src


# -- the lazy entry and the verb ------------------------------------------------------------------


def test_lazy_runs_a_due_job_once_then_the_throttle_holds(proj, runs):
    define(proj)
    API.lazy(proj, via="brief", agent="s1")
    assert len(runs) == 1 and runs[0]["job"] == "audit"
    API.lazy(proj, via="brief", agent="s1")
    assert len(runs) == 1
    assert (proj / ".ddflow" / "local" / "ticks.json").is_file()


def test_lazy_on_an_idle_repo_touches_nothing(proj):
    before = len(events(proj))
    API.lazy(proj, via="brief", agent="s1")
    assert len(events(proj)) == before
    assert not (proj / ".ddflow" / "local" / "ticks.json").exists()


def test_lazy_respects_off_and_dry_run(proj, runs):
    define(proj)
    run_cli(proj, "config", "--set", "scheduler.tick", "off")
    API.lazy(proj, via="brief", agent="s1")
    run_cli(proj, "config", "--set", "scheduler.tick", "lazy")
    API.lazy(proj, via="brief", agent="s1", dry_run=True)
    assert not runs


def test_the_call_sites_run_the_tick(proj, runs, monkeypatch):
    define(proj)
    from ddflow.api import lifecycle as LC
    from ddflow.api.knowledge import sessions

    calls: list[str] = []
    monkeypatch.setattr(sessions, "_schedule_tick", lambda repo, **kw: calls.append(kw["via"]))
    sessions.session_start(proj, model="m", tool="t", agent="s1")
    assert calls == ["session_start"]
    B = sys.modules["ddflow.api.lifecycle.brief"]  # the package attribute is the function

    monkeypatch.setattr(B, "_schedule_tick", lambda repo, **kw: calls.append(kw["via"]))
    LC.brief(proj, agent="s1")
    assert "brief" in calls
    api = Path(ST.__file__).parents[1] / "api" / "lifecycle"
    for rel, via in (("merge.py", "merge"), ("complete/finish.py", "complete")):
        # wired at the end of the landing / the completion, before the events are committed
        text = " ".join((api / rel).read_text().split())
        assert (
            f'_schedule_tick( repo, via="{via}"' in text
            or f'_schedule_tick(repo, via="{via}"' in text
        )


def test_the_verb_ticks_and_says_when_nothing_is_due(proj, runs):
    code, out, err = run_cli(proj, "schedule", "tick")
    assert code == 2 and "nothing is due" in out
    define(proj)
    code, out, err = run_cli(proj, "schedule", "tick", "--dry-run")
    assert code in (0, 2) and not runs
    code, out, err = run_cli(proj, "--json", "schedule", "tick")
    assert code in (0, 2), (out, err)


def test_the_triggers_stage_is_quiet_when_nothing_is_met(proj):
    (proj / ".ddflow" / "triggers").mkdir(parents=True, exist_ok=True)
    define(proj, "remediate")
    (proj / ".ddflow" / "triggers" / "t1.toml").write_text(
        'event = "gate.failed"\ncount = 3\nwindow = 60\nkey = "{subject}"\n'
        '[action]\njob = "remediate"\n'
    )
    before = len(events(proj))
    rep = tick(proj, now_clock(), dry_run=False)
    assert "trigger.evaluated" not in kinds(proj)[before:]
    assert not rep.notes, rep.notes


# -- time-spec jobs through the tick (SJ-time-spec) -----------------------------------------------------------


def _one_shot(repo: Path, jid: str, instant: str) -> None:
    out = A.schedule_define(
        repo,
        jid,
        {"triggers": [{"kind": "time", "at": instant}], "action": NOTE, "misfire": "run_once"},
    )
    assert out.exit == 0, out.reason


def _enabled(repo: Path, jid: str) -> bool:
    return fold(events(repo), strict=False).schedules[jid].enabled


def test_a_one_shot_fires_once_through_the_tick_and_switches_itself_off(proj, runs):
    clk = now_clock()
    when = clk.wall() - 60  # a minute ago
    _one_shot(proj, "once", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when)))
    rep = tick(proj, clk)
    assert [r.state for r in rep.rows] == ["ran"] and len(runs) == 1
    assert _enabled(proj, "once") is False, (
        "a one-shot is off after its run; its runs stay in the log"
    )
    assert "cadence.ran" in kinds(proj)
    clk.advance(7 * DAY)
    assert tick(proj, clk).rows == [] and len(runs) == 1, "never again"


def _utc(instant: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(instant))


def _run_by_hand(repo: Path, clk: FakeClock, jid: str) -> ST.Row:
    st = fold(events(repo), strict=False)
    defs = ST.SV.definitions(repo, Config.load(repo), st)
    return ST.fire_now(env_for(repo, clk), defs.jobs[jid], st, defs, ST.RUNNERS.get("note"))


def test_a_run_by_hand_leaves_the_scheduled_one_shot_due(proj, runs):
    """Bdc924ba3c6 (a)."""
    clk = now_clock()
    _one_shot(proj, "once", _utc(clk.wall() + 3600))
    assert _run_by_hand(proj, clk, "once").state == "ran"
    assert _enabled(proj, "once") is True, "its own time is still ahead"
    clk.advance(3660)
    assert [r.state for r in tick(proj, clk).rows] == ["ran"] and len(runs) == 2
    assert _enabled(proj, "once") is False
    assert _run_by_hand(proj, clk, "once").state == "ran"  # by hand it runs whenever asked


def test_a_one_shot_with_two_times_runs_at_both_and_then_switches_off(proj, runs):
    """Bdc924ba3c6 (b)."""
    clk = now_clock()
    times = [{"kind": "time", "at": _utc(clk.wall() + h * 3600)} for h in (1, 2)]
    spec = {"triggers": times, "action": NOTE, "misfire": "run_once"}
    assert A.schedule_define(proj, "twice", spec).exit == 0
    clk.advance(3660)
    assert [r.state for r in tick(proj, clk).rows] == ["ran"]
    assert _enabled(proj, "twice") is True, "its second time is still ahead"
    clk.advance(3600)
    assert [r.state for r in tick(proj, clk).rows] == ["ran"] and len(runs) == 2
    assert _enabled(proj, "twice") is False
    clk.advance(DAY)
    assert tick(proj, clk).rows == []


def test_a_one_shot_given_a_new_time_after_its_run_fires_again(proj, runs):
    """Bdc924ba3c6 (c)."""
    clk = now_clock()
    _one_shot(proj, "again", _utc(clk.wall() - 60))
    tick(proj, clk)
    assert len(runs) == 1 and _enabled(proj, "again") is False
    later = {"triggers": [{"kind": "time", "at": _utc(clk.wall() + 3600)}], "enabled": True}
    assert A.schedule_update(proj, "again", later).exit == 0
    clk.advance(3660)
    assert [r.state for r in tick(proj, clk).rows] == ["ran"] and len(runs) == 2
    assert _enabled(proj, "again") is False


def test_a_one_shot_in_the_future_waits_and_a_recurring_job_stays_enabled(proj, runs):
    clk = now_clock()
    _one_shot(proj, "later", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(clk.wall() + 3600)))
    out = A.schedule_define(
        proj,
        "daily",
        {
            "triggers": [{"kind": "time", "cron": "* * * * *"}],
            "action": NOTE,
            "misfire": "run_once",
        },
    )
    assert out.exit == 0, out.reason
    clk.advance(120)  # a cron minute boundary falls after the job was defined
    rep = tick(proj, clk)
    assert {r.job for r in rep.rows} == {"daily"} and len(runs) == 1
    assert _enabled(proj, "later") is True and _enabled(proj, "daily") is True


# -- fire_now: the public one-job entry `schedule run` uses (SJ-doctor-list-show) --------------------------------


def test_fire_now_runs_one_job_under_its_own_key_whether_or_not_it_is_due(proj, runs):
    from ddflow.services import schedule as SV

    define(proj, cadence={"every_days": 30})
    clk = now_clock()
    cfg = Config.load(proj)
    st = fold(events(proj), strict=False)
    defs = SV.definitions(proj, cfg, st)
    d = defs.jobs["audit"]
    row = ST.fire_now(env_for(proj, clk), d, st, defs, ST.RUNNERS.get("note"))
    assert row.state == "ran" and row.key.startswith("audit@manual-")
    assert len(runs) == 1 and runs[0]["key"] == row.key
    assert "schedule.fire.claimed" in kinds(proj) and "cadence.ran" in kinds(proj)


def test_fire_now_on_a_dry_run_says_would_fire_and_writes_nothing(proj, runs):
    from ddflow.services import schedule as SV

    define(proj, cadence={"every_days": 30})
    st = fold(events(proj), strict=False)
    defs = SV.definitions(proj, Config.load(proj), st)
    before = len(events(proj))
    env = env_for(proj, now_clock())
    env.dry_run = True
    row = ST.fire_now(env, defs.jobs["audit"], st, defs, ST.RUNNERS.get("note"))
    assert row.state == "would-fire" and not runs and len(events(proj)) == before


def test_fire_now_is_what_schedule_run_calls_and_the_private_names_are_not(proj):
    import inspect

    from ddflow.api import schedule_author as SA

    src = inspect.getsource(SA)
    assert "ST.fire_now(" in src and "ST._fire" not in src and "ST._Pass" not in src


# -- Bb9960e3791: a skip of a never-run cadence job's first occurrence ---------------------------------


def _skip_first(repo: Path, jid: str, clk: FakeClock) -> str:
    """Record the never-run job's one occurrence skipped (as an overlap or a pause would): its key is the
    one a dry run says it would fire under."""
    (row,) = tick(repo, clk, dry_run=True).rows
    EventLog(repo, "s0").append(
        "schedule.fire.finished",
        jid,
        {
            "job": jid,
            "key": row.key,
            "outcome": SF.SKIPPED,
            "reason": "overlap",
            "now": clk.wall(),
            "via": "tick",
        },
    )
    return row.key


def test_a_skipped_first_occurrence_of_a_never_run_cadence_job_does_not_stop_it_for_ever(
    proj, runs
):
    """Bb9960e3791: a never-run every_days job has ONE run key (`<job>@first`) until it runs; a skip
    recorded for it must move the next occurrence one period on, never hold the job due-but-claimed."""
    define(proj)
    clk = now_clock()
    first = _skip_first(proj, "audit", clk)
    assert not tick(
        proj, clk
    ).rows  # the skipped occurrence is settled: nothing until a period passes
    clk.advance(DAY + 60)
    rep = tick(proj, clk)
    assert [r.state for r in rep.rows] == ["ran"], [r.data() for r in rep.rows]
    assert len(runs) == 1 and runs[0]["key"] != first


def test_a_skipped_milestone_of_a_never_run_counted_job_fires_at_the_next_milestone(proj, runs):
    """The counted kinds key an occurrence by its milestone (`<job>#<n>`), not by an instant: a skipped
    milestone is used up and the job fires at the next one, never stays stuck (Bb9960e3791, every_tasks)."""
    log = EventLog(proj, "seed")
    log.append("phase.added", "P1", {"title": "p"})

    def complete(start: int, n: int) -> None:
        for i in range(start, start + n):
            log.append("task.added", f"T{i}", {"parent": "P1", "title": f"t{i}", "globs": []})
            log.append("item.completed", f"T{i}", {})

    out = A.schedule_define(proj, "audit", {"cadence": {"every_tasks": 2}, "action": NOTE})
    assert out.exit == 0, out.reason
    complete(0, 2)
    clk = now_clock()
    first = _skip_first(proj, "audit", clk)
    assert first.startswith("audit#")
    assert not tick(proj, clk).rows  # the skipped milestone stays settled
    complete(2, 2)
    clk.advance(60)
    rep = tick(proj, clk)
    assert [r.state for r in rep.rows] == ["ran"], [r.data() for r in rep.rows]
    assert runs[0]["key"] != first


# -- B6fccd69645: every ordinary error family is tolerated, process death is not ----------------------


def _group(msg: str) -> ExceptionGroup:
    return ExceptionGroup(msg, [ValueError("a child task failed")])


@pytest.mark.parametrize(
    "exc", [StopIteration, NameError, EOFError, BufferError, LookupError, _group]
)
def test_a_runner_raising_any_ordinary_error_is_a_failed_run_and_the_tick_goes_on(proj, exc):
    define(proj, "a")
    define(proj, "b")

    def runner(ctx: ST.FireCtx) -> ST.FireResult:
        if ctx.job.id == "a":
            raise exc("data ran out")
        return ST.FireResult(SF.RAN, "ok")

    ST.RUNNERS.register(runner, "note")
    try:
        rep = tick(proj, now_clock())
    finally:
        ST.RUNNERS.unregister("note")
    states = {r.job: r.state for r in rep.rows}
    assert states == {"a": "failed", "b": "ran"}, [r.data() for r in rep.rows]


def test_a_fact_raising_stopiteration_is_unavailable_not_a_crash():
    from ddflow.config import Config
    from ddflow.core.model import State
    from ddflow.services import jobfacts as JF

    def boom(ctx, args):
        return next(iter(()))  # an empty search: StopIteration

    fact = JF.FactDef("t_empty_search", "int", "a test fact", boom)
    JF.FACTS.register(fact, "t_empty_search")
    try:
        ctx = JF.FactCtx(repo=Path("."), cfg=Config(), st=State(), now=0.0)
        got = JF.evaluate(ctx, "t_empty_search")
    finally:
        JF.FACTS.unregister("t_empty_search")
    assert not got.available and "StopIteration" in got.reason


@pytest.mark.parametrize(
    "fatal", [KeyboardInterrupt, SystemExit, GeneratorExit, MemoryError, BaseExceptionGroup]
)
def test_process_death_and_out_of_memory_are_never_swallowed(fatal):
    """The contract the tuple's comment states: what ends a process, and running out of memory, are
    never turned into a failed run."""
    assert not any(issubclass(fatal, e) for e in ST.NONFATAL), fatal
    with pytest.raises(
        BaseExceptionGroup
    ):  # a group carrying a process exit is not an ExceptionGroup
        try:
            raise BaseExceptionGroup("exit", [SystemExit(1)])
        except ST.NONFATAL:
            pytest.fail("a group carrying SystemExit was tolerated")


def test_a_memory_error_wrapped_in_a_group_still_ends_the_tick(proj):
    define(proj)
    ST.RUNNERS.register(
        lambda c: (_ for _ in ()).throw(ExceptionGroup("oom", [MemoryError()])), "note"
    )
    try:
        with pytest.raises(ExceptionGroup):
            tick(proj, now_clock())
    finally:
        ST.RUNNERS.unregister("note")
