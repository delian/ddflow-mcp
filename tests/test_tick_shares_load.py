"""The scheduler tick a command runs on the way costs that command nothing when nothing is due
(PP-tick-shares-load): it judges from the load the command made, only reading it.

A tick runs in a thread, which has neither the command's read memo nor its view, so each of its
stages used to read and fold the whole log. Now one that finds something to do reads it once, for
all its stages, and a tick that overran its budget ends before the command goes on.
"""

from __future__ import annotations

import contextlib
import copy
import dataclasses
import functools
import json
import sys
import threading
import time
import types

import pytest
from _cli_helpers import run_setup

import ddflow.api.schedule_tick as API
from ddflow.adapters.fakes.clock import FakeClock
from ddflow.api import lifecycle
from ddflow.api._base import _load, events_of
from ddflow.api.knowledge import sessions
from ddflow.api.schedule import schedule_define
from ddflow.config import Config
from ddflow.core import model
from ddflow.core import schedule_fire as SF
from ddflow.core.events import Event
from ddflow.infra import signals as SIG
from ddflow.infra.log import EventLog, _read
from ddflow.services import flowstate as FL
from ddflow.services import schedule_tick as ST
from ddflow.services import ticks as TK
from ddflow.services.logview import log_view, view_state

ME = "me"
JOB = {
    "cadence": {"every_days": 1}, "misfire": "run_once", "action": {"kind": "note", "text": "x"},
}  # fmt: skip


@pytest.fixture
def proj(repo, monkeypatch):
    monkeypatch.setenv("DDFLOW_AGENT", ME)
    run_setup(repo, ["init"], ["task", "add", "T1", "--title", "T1", "--globs", "a.py"])
    return repo


@pytest.fixture
def ran():
    """The runs of `note` jobs."""
    seen: list[str] = []

    def runner(ctx: ST.FireCtx) -> ST.FireResult:
        seen.append(ctx.job.id)
        return ST.FireResult(SF.RAN, "did it")

    ST.RUNNERS.register(runner, "note")
    yield seen
    ST.RUNNERS.unregister("note")


@pytest.fixture
def cost(monkeypatch):
    """Whole-log reads and folds, by any thread; ``ticked`` counts the scheduler ticks run."""
    n = {"reads": 0, "folds": 0, "ticked": 0}
    cls, real_fold, real_run = _read._ReadMixin, model.fold, ST.run
    real_read = cls._read_all_uncached

    def read(self, *a, **k):
        n["reads"] += 1
        return real_read(self, *a, **k)

    def fold(*a, **k):
        n["folds"] += 1
        return real_fold(*a, **k)

    def run(*a, **k):
        n["ticked"] += 1
        return real_run(*a, **k)

    monkeypatch.setattr(cls, "_read_all_uncached", read)
    monkeypatch.setattr(ST, "run", run)
    for name, mod in list(sys.modules.items()):
        if name.split(".")[0] == "ddflow" and getattr(mod, "fold", None) is real_fold:
            monkeypatch.setattr(mod, "fold", fold)
    return n


def _due_again(repo) -> None:
    """The throttle is over."""
    (repo / ".ddflow" / "local" / "ticks.json").unlink(missing_ok=True)


def _watches(repo) -> None:
    (repo / ".ddflow" / "watches").mkdir()


def _triggers(repo) -> None:
    (repo / ".ddflow" / "triggers").mkdir()
    assert schedule_define(repo, "fix", {"cadence": {"every_days": 9}, "enabled": False}).exit == 0
    (repo / ".ddflow" / "triggers" / "t1.toml").write_text(
        'enabled = true\nevent = "gate.failed"\ncount = 3\nwindow = 60\nkey = "{subject}"\n[action]\njob = "fix"\n'
    )


def _paused_job(repo) -> None:
    """Not due, and held until tomorrow by a pause that has not ended."""
    _done_job(repo)
    pause = {"paused_until": "2999-01-01T00:00:00Z", "paused_by": "someone"}
    EventLog(repo, ME).append("schedule.updated", "audit", pause)


def _broken_trigger(repo) -> None:
    _triggers(repo)
    (repo / ".ddflow" / "triggers" / "bad.toml").write_text("id = 1\n")


def _done_job(repo) -> None:
    """A job that ran a moment ago, beside a reason to tick at all."""
    _watches(repo)
    assert schedule_define(repo, "audit", JOB).exit == 0
    API.lazy(repo, via="test", agent=ME)


CALLS = {
    "brief": lambda r: lifecycle.brief(r, agent=ME),
    "session start": lambda r: sessions.session_start(r, model="claude-opus", agent=ME),
}


@pytest.mark.parametrize("call", CALLS)
@pytest.mark.parametrize(
    "why",
    [_watches, _triggers, _broken_trigger, _done_job, _paused_job],
    ids=lambda f: f.__name__[1:],
)
def test_a_tick_with_nothing_due_costs_the_command_nothing(proj, ran, monkeypatch, cost, why, call):
    why(proj)
    CALLS[call](proj)  # what only a first call does is done
    spent = []
    for tick in (True, False):
        _due_again(proj)
        if not tick:
            monkeypatch.setattr(ST, "run", lambda env: pytest.fail("ticked"))
            monkeypatch.setattr(API, "_worth_ticking", lambda *a: False)
        before = dict(cost)
        assert CALLS[call](proj).exit == 0
        spent.append({k: cost[k] - before[k] for k in ("reads", "folds", "ticked")})
    with_tick, without = spent
    assert (with_tick.pop("ticked"), without.pop("ticked")) == (1, 0)
    if call == "session start":  # it wrote its session first, which the tick must see: one read
        without = {k: n + 1 for k, n in without.items()}
    assert with_tick == without


def test_a_due_job_fires_once_for_one_read_whatever_else_the_tick_does(proj, ran, cost):
    _triggers(proj)
    assert schedule_define(proj, "audit", JOB).exit == 0
    assert schedule_define(proj, "sweep", JOB).exit == 0
    log, cfg, st = _load(proj, ME)
    _due_again(proj)
    before = dict(cost)
    API.lazy(proj, via="test", agent=ME, loaded=(log, cfg, st))
    assert sorted(ran) == ["audit", "sweep"]
    assert (cost["reads"] - before["reads"], cost["folds"] - before["folds"]) == (1, 1)
    API.lazy(proj, via="test", agent=ME)
    _due_again(proj)
    API.lazy(proj, via="test", agent=ME)
    assert sorted(ran) == ["audit", "sweep"], "fired twice"


def test_the_tick_leaves_the_commands_state_alone(proj, ran):
    """Also the parts a tick keeps its own notes in: fires, pauses."""
    assert schedule_define(proj, "audit", JOB).exit == 0
    log, cfg, st = _load(proj, ME)
    before = copy.deepcopy(vars(st))
    API.lazy(proj, via="test", agent=ME, loaded=(log, cfg, st))
    assert ran == ["audit"]
    assert vars(st) == before


def test_a_job_another_lane_filed_since_the_load_is_fired_by_the_next_tick(proj, ran):
    """The judgement is as old as the command's load, never older: the next tick sees it."""
    _watches(proj)
    loaded = _load(proj, ME)
    assert schedule_define(proj, "audit", JOB, agent="lane-b").exit == 0
    API.lazy(proj, via="test", agent=ME, loaded=loaded)
    assert ran == []
    _due_again(proj)
    API.lazy(proj, via="test", agent=ME)
    assert ran == ["audit"]


def test_a_log_this_ddflow_cannot_read_fires_nothing(proj, ran):
    assert schedule_define(proj, "audit", JOB).exit == 0
    with EventLog(proj, "lane-b").shard.open("a") as fh:
        fh.write("{damaged\n")
    API.lazy(proj, via="test", agent=ME)
    assert ran == []


def _tick_row(repo) -> str:
    rows = json.loads((repo / ".ddflow" / "local" / "ticks.json").read_text())["ticks"]
    return rows[ST.TICK_NAME]["detail"]


def test_a_load_with_an_event_nobody_here_understands_is_not_judged_from(proj):
    """A newer ddflow's event may be the very fire: the tick says it cannot tell, as before."""
    _watches(proj)
    ev = Event("gate.from_the_future", "T1", {}, "lane-b", 10**6, "2026-01-01T00:00:00Z")
    line = json.dumps({**dataclasses.asdict(ev), "id": ev.compute_id()})
    (EventLog(proj).dir / "lane-b.jsonl").write_text(line + "\n")
    API.lazy(proj, via="test", agent=ME, loaded=_load(proj, ME))
    assert "unreadable" in _tick_row(proj)


@pytest.mark.parametrize("held", [True, False], ids=["the-commands-load", "a-load-of-its-own"])
def test_a_damaged_line_is_still_said(proj, held):
    """It leaves no trace in the State, and what it held may be the job that is due."""
    _watches(proj)
    with EventLog(proj, "lane-b").shard.open("a") as fh:
        fh.write("{damaged\n")
    API.lazy(proj, via="test", agent=ME, loaded=_load(proj, ME) if held else None)
    assert "unreadable" in _tick_row(proj)


def test_an_ended_pause_is_still_lifted(proj, ran):
    _done_job(proj)
    pause = {"paused_until": "2026-01-01T00:00:00Z", "paused_by": "someone"}
    EventLog(proj, ME).append("schedule.updated", "audit", pause)
    _due_again(proj)
    API.lazy(proj, via="test", agent=ME, loaded=_load(proj, ME))
    assert _load(proj, ME)[2].schedules["audit"].paused_by == ""


def test_a_dead_claim_is_still_ended(proj, ran):
    """Its claimant died: recorded as interrupted, once, though nothing else is due."""
    _done_job(proj)
    claim = {"job": "audit", "key": "audit@old", "scheduled": "", "ttl_s": 60, "via": "tick"}
    EventLog(proj, "lane-b").append(
        "schedule.fire.claimed", "audit", {**claim, "now": time.time() - 3600}
    )
    for _ in range(2):
        _due_again(proj)
        API.lazy(proj, via="test", agent=ME, loaded=_load(proj, ME))
    ended = [
        e for e in EventLog(proj).read_all()
        if e.kind == "schedule.fire.finished" and e.data["key"] == "audit@old"
    ]  # fmt: skip
    assert [e.data["outcome"] for e in ended] == [SF.INTERRUPTED]


def test_the_jobs_stage_keeps_its_notes_out_of_the_view(proj):
    """A skip is written and noted: the view adds the written one, so a shared note is a second."""
    log = EventLog(proj, ME)
    with log_view():
        st, _events = ST._read(log)
        st.schedule_fires.setdefault("audit", []).append({"key": "k", "state": SF.SKIPPED})
        st.schedules["noted"] = None
        held = view_state(log)
        assert "audit" not in held.schedule_fires and "noted" not in held.schedules


# -- a tick that overran -------------------------------------------------------------------------


def _threads() -> list[str]:
    return [t.name for t in threading.enumerate() if t.name.startswith("tick:") and t.is_alive()]


def _pass(proj, target, budget=0.2):
    ctx = TK.TickCtx(proj, Config.load(proj), None)
    return TK.run_due(ctx, ticks=[TK.Tick("slow", every_s=0, budget_s=budget, target=target)])


def test_a_cut_tick_has_ended_when_the_command_goes_on(proj, monkeypatch):
    """It looks at its budget between steps; the command waits that moment, so the thread is
    gone before the next append."""
    monkeypatch.setattr(TK, "STOP_GRACE_S", 60)  # not what is tested: a loaded host is slow

    def steps(ctx):
        while not ctx.expired():
            time.sleep(0.3)  # a step longer than what is left of the budget

    (got,) = _pass(proj, steps)
    assert (got.status, _threads()) == (TK.CUT, [])


def test_a_tick_that_stopped_itself_just_in_time_is_still_cut(proj):
    """It saw its deadline before the command's wait ended: its work is not done all the same."""
    now = [0.0]

    def stops(ctx):
        now[0] = 100.0
        return "left the rest" if ctx.expired() else "all of it"

    tick = TK.Tick("own", every_s=0, budget_s=50, target=stops)
    ctx = TK.TickCtx(proj, Config.load(proj), None)
    (got,) = TK.run_due(ctx, ticks=[tick], pass_budget_s=60, mono=lambda: now[0])
    assert (got.status, got.detail) == (TK.CUT, "left the rest")


def test_a_tick_that_never_looks_does_not_hold_the_command(proj):
    over = threading.Event()
    (got,) = _pass(proj, lambda ctx: over.wait(300) and None)
    try:
        assert got.status == TK.CUT and "still running" in got.detail
        assert _threads() == ["tick:slow"], "the command waited for its end"
    finally:
        over.set()


@pytest.mark.parametrize("at", ["the host", "the log"])
def test_the_flow_sample_stops_at_its_next_step(proj, monkeypatch, at):
    """Cut while it reads the host, it does not go on to the log; cut there, it writes nothing."""
    steps = []
    late = {"now": False}

    class Host:
        reasons = types.MappingProxyType({})

        def sample(self):
            steps.append("host")
            late["now"] = at == "the host"
            return {}

    def rates(_events, _now):
        steps.append("log")
        late["now"] = True
        return {}

    monkeypatch.setattr(FL, "_log_signals", rates)
    monkeypatch.setattr(SIG, "controller_signals", lambda raw: raw)
    ctx = FL.FlowCtx(proj, Config.load(proj), model.State(), (), out_of_time=lambda: late["now"])
    FL.ring_path(proj).unlink(missing_ok=True)
    got = FL.sample_if_due(ctx, Host())
    assert not got.written and "budget" in got.reason
    assert steps == (["host"] if at == "the host" else ["host", "log"])
    assert not FL.ring_path(proj).exists()


def test_a_cut_schedule_tick_starts_no_further_stage(proj, monkeypatch):
    seen = []
    monkeypatch.setattr(
        ST, "STAGES", {"one": lambda e, r: seen.append(1), "two": lambda e, r: seen.append(2)}
    )
    log, cfg, _st = _load(proj, ME)
    clk = FakeClock()

    def one(env, rep):
        seen.append(1)
        clk.advance(1000)  # its last job ran past the budget: nothing in the stage says so

    ST.STAGES["one"] = one
    rep = ST.run(ST.TickEnv(proj, cfg, log, clk))  # `ddflow schedule tick`: its own budget
    assert (rep.stopped, seen) == (ST.SPENT, [1])


def test_no_job_starts_after_the_command_went_on(proj, monkeypatch):
    """The command stops waiting at its own limit, which may be short of `tick_budget_s`."""
    for job in ("a1", "a2"):
        assert schedule_define(proj, job, JOB).exit == 0
    started = []

    def slow(ctx):
        started.append(ctx.job.id)
        time.sleep(1.3)
        return ST.FireResult(SF.RAN, "")

    monkeypatch.setattr(TK, "run_due", functools.partial(TK.run_due, pass_budget_s=1))
    log, cfg, st = _load(proj, ME)
    cfg.scheduler.tick_budget_s = 60
    ST.RUNNERS.register(slow, "note")
    try:
        API.lazy(proj, via="test", agent=ME, loaded=(log, cfg, st))
        for t in threading.enumerate():
            if t.name.startswith("tick:"):
                t.join(20)
    finally:
        ST.RUNNERS.unregister("note")
    assert started == ["a1"]


def test_a_job_that_waited_for_the_log_past_the_deadline_is_not_claimed(proj, ran, monkeypatch):
    """Another lane held the log: nothing is written, so the occurrence stays due."""
    assert schedule_define(proj, "audit", JOB).exit == 0
    log, cfg, _st = _load(proj, ME)
    clk = FakeClock(wall=time.time() + 5)
    env = ST.TickEnv(proj, cfg, log, clk, deadline=clk.monotonic() + 5)
    real = EventLog.decide_then_append

    @contextlib.contextmanager
    def after_a_wait(self, decide):
        with real(self, decide) as decided:
            clk.advance(10)
            yield decided

    ST.STAGES.register(lambda env, rep: ran.append("a later stage"), "after")
    try:
        with monkeypatch.context() as m:
            m.setattr(EventLog, "decide_then_append", after_a_wait)
            rep = ST.run(env, stages=["jobs", "after"])
    finally:
        ST.STAGES.unregister("after")
    assert (rep.stopped, rep.rows, ran) == (ST.SPENT, [], [])
    assert not [e for e in EventLog(proj).read_all() if e.kind.startswith("schedule.fire")]
    env.deadline = None
    ST.run(env)
    assert ran == ["audit"], "the next tick runs it"


def test_a_trigger_on_a_job_the_tick_ran_fires_with_the_next_tick(proj, ran):
    """Triggers are judged at the instant the tick began, so what it wrote itself is later."""
    _triggers(proj)
    (proj / ".ddflow" / "triggers" / "t1.toml").write_text(
        'enabled = true\nevent = "schedule.fire.finished"\ncount = 1\nwindow = 3600\n'
        'key = "{subject}"\n[action]\njob = "fix"\n'
    )
    assert schedule_define(proj, "audit", JOB).exit == 0
    fired = []
    for _ in range(3):
        _due_again(proj)
        API.lazy(proj, via="test", agent=ME, loaded=_load(proj, ME))
        fired.append([e.kind for e in EventLog(proj).read_all()].count("trigger.fired"))
    assert (ran, fired) == (["audit"], [0, 1, 1])


def test_what_the_command_wrote_before_its_tick_is_judged(proj, ran):
    """Between its load and the tick, as session start does."""
    _triggers(proj)
    (proj / ".ddflow" / "triggers" / "t1.toml").write_text(
        'enabled = true\nevent = "gate.failed"\ncount = 1\nwindow = 3600\n'
        'key = "{subject}"\n[action]\njob = "fix"\n'
    )
    loaded = _load(proj, ME)
    loaded[0].append("gate.failed", "T1", {"gate": "g"})
    API.lazy(proj, via="test", agent=ME, loaded=loaded)
    assert [e.kind for e in EventLog(proj).read_all()].count("trigger.fired") == 1


def test_a_stage_after_one_that_wrote_does_not_judge_from_the_load(proj):
    """Another lane's event is no reason: it is as if it came a moment after the tick."""
    log, cfg, st = _load(proj, ME)
    env = ST.TickEnv(proj, cfg, log, FakeClock(), loaded=ST.Loaded(log, st, events_of(st)))
    EventLog(proj, "lane-b").append("session.note", "s", {"text": "x"})
    assert ST.judged(env) is not None
    log.append("session.note", "s", {"text": "x"})
    assert ST.judged(env) is None


def test_a_state_that_moves_is_never_given_to_a_tick(proj, monkeypatch):
    """Inside a log view the State is brought forward in place, by this thread, while a cut tick
    may still read it: there the tick reads for itself."""
    _watches(proj)
    given = []
    monkeypatch.setattr(ST, "run", lambda env: given.append(env.loaded) or ST.TickReport(0, "test"))
    API.lazy(proj, via="test", agent=ME, loaded=_load(proj, ME))
    _due_again(proj)
    with log_view():
        API.lazy(proj, via="test", agent=ME, loaded=_load(proj, ME))
    assert [g is None for g in given] == [False, True]


def test_the_automatic_call_cuts_its_tick(proj, monkeypatch):
    """The command's budget reaches the stages: what is left waits for a later tick."""
    _watches(proj)
    monkeypatch.setattr(TK, "STOP_GRACE_S", 60)
    seen = []

    def slow(_env, _rep):
        seen.append("slow")
        time.sleep(1.3)

    monkeypatch.setattr(ST, "STAGES", {"slow": slow, "next": lambda e, r: seen.append("next")})
    log, cfg, st = _load(proj, ME)
    cfg.scheduler.tick_budget_s = 1
    API.lazy(proj, via="test", agent=ME, loaded=(log, cfg, st))
    assert (seen, _threads()) == (["slow"], [])


@pytest.mark.parametrize(
    ("ends", "status"),
    [("raises", TK.FAILED), ("finishes", TK.RAN), ("was told", TK.CUT), ("cannot tell", TK.CUT)],
)
def test_how_a_tick_ended_just_after_the_wait_is_what_is_recorded(proj, monkeypatch, ends, status):
    monkeypatch.setattr(TK, "STOP_GRACE_S", 60)  # not what is tested: a loaded host is slow

    def tick(ctx):
        time.sleep(0.3)  # past the wait of 0 s
        if ends == "raises":
            raise ValueError("broken")
        if ends != "finishes":
            assert ctx.expired()
        if ends == "cannot tell":
            raise TK.TickUnavailable("the sample was cut")
        return "done"

    ctx = TK.TickCtx(proj, Config.load(proj), None, deadline=0.0)
    got = TK._call(TK.Tick("late", 0, 1.0, tick), ctx, 0.0)
    assert got[0] == status, got


def test_a_load_whose_shard_is_gone_is_not_judged_from(proj):
    log, _cfg, st = _load(proj, ME)
    log.append("session.note", "s", {"text": "x"})
    log, _cfg, st = _load(proj, ME)
    held = events_of(st)
    assert ST.Loaded(log, st, held).usable()
    log.shard.write_text("")
    assert not ST.Loaded(log, st, held).usable()


def test_a_load_whose_shard_cannot_be_looked_at_is_not_judged_from(proj, monkeypatch):
    log, _cfg, st = _load(proj, ME)

    class NoShard:
        def stat(self):
            raise PermissionError("no")

    monkeypatch.setattr(EventLog, "shard", NoShard())
    assert not ST.Loaded(log, st, events_of(st)).usable()


def test_a_tick_whose_jobs_used_up_its_time_is_recorded_as_cut(proj, monkeypatch):
    """The first job ends within the grace, the second is left: that tick is not done."""
    for jid in ("a1", "a2"):
        assert schedule_define(proj, jid, JOB).exit == 0
    monkeypatch.setattr(TK, "STOP_GRACE_S", 60)  # not what is tested: a loaded host is slow
    log, cfg, st = _load(proj, ME)
    clk = FakeClock(wall=time.time() + 5)
    monkeypatch.setattr(API, "CLOCK", clk)
    started = []

    def slow(ctx):
        started.append(ctx.job.id)
        clk.advance(1000)
        return ST.FireResult(SF.RAN, "")

    ST.RUNNERS.register(slow, "note")
    try:
        API.lazy(proj, via="test", agent=ME, loaded=(log, cfg, st))
    finally:
        ST.RUNNERS.unregister("note")
    row = json.loads((proj / ".ddflow" / "local" / "ticks.json").read_text())["ticks"][ST.TICK_NAME]
    assert (started, row["status"], row["cut"]) == (["a1"], TK.CUT, 1)


def test_a_cut_tick_still_says_which_cap_stopped_its_jobs(proj, monkeypatch):
    def capped(env, rep):
        rep.stopped = "cap: one job a tick"
        env.clock.advance(1000)

    monkeypatch.setattr(ST, "STAGES", {"jobs": capped, "after": lambda e, r: None})
    log, cfg, _st = _load(proj, ME)
    rep = ST.run(ST.TickEnv(proj, cfg, log, FakeClock()))
    assert (rep.stopped, rep.notes) == (ST.SPENT, ["cap: one job a tick"])
