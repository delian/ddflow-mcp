"""The parallelism limit is judged from the events a command already loaded, and one question is
planned once (PF-plan-memo-per-load).

A second read is nearly free while the command's read memo holds the whole log, so it goes unseen
today; with a saved State it would be the one thing that still reads all of it. Counted: reads of
the log made while the limit is worked out, and planner runs.
"""

from __future__ import annotations

import contextlib
import json
import time

import pytest
from _cli_helpers import run_setup

from ddflow.api import dispatch, lane_views, lifecycle
from ddflow.api._base import _load, events_of
from ddflow.api.lifecycle import planning, pull, ready
from ddflow.api.reporting import overview
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import flowstate as FL
from ddflow.services.logview import log_view

ME = "me"


@pytest.fixture
def proj(repo, monkeypatch):
    monkeypatch.setenv("DDFLOW_AGENT", ME)
    run_setup(
        repo,
        ["init"],
        ["phase", "add", "P1", "--title", "one"],
        ["task", "add", "T1", "--phase", "P1", "--title", "T1", "--globs", "a.py"],
        ["task", "add", "T2", "--phase", "P1", "--title", "T2", "--globs", "b.py"],
    )
    ring = FL.ring_path(repo)  # without a sample the limit asks the log nothing
    ring.parent.mkdir(parents=True, exist_ok=True)
    row = {"at": time.time(), "signals": {}, "in_flight": 0, "limit_binding": False}
    ring.write_text(json.dumps(row) + "\n")
    return repo


@pytest.fixture
def seen(monkeypatch):
    """``limits``: how often a limit was worked out; ``reads``: log reads made meanwhile, by any
    route; ``other``: limits that got other events than the State was folded from, as from a
    read made beforehand; ``plans``: runs of `plan_for`, the one door to the queue's offer (the
    monitor and the uncapped count inside `dispatch` plan for questions of their own)."""
    n = {"limits": 0, "reads": 0, "other": 0, "plans": 0}
    inside = []
    real_limit, real_read, real_plan = FL.current_limit, EventLog.read_all, planning.plan

    def current_limit(ctx, *a, **k):
        n["limits"] += 1
        inside.append(1)
        try:
            n["other"] += ctx.log_events() is not events_of(ctx.state)
            return real_limit(ctx, *a, **k)
        finally:
            inside.pop()

    def read_all(self, *a, **k):
        n["reads"] += bool(inside)
        return real_read(self, *a, **k)

    def plan(*a, **k):
        n["plans"] += 1
        return real_plan(*a, **k)

    monkeypatch.setattr(FL, "current_limit", current_limit)
    monkeypatch.setattr(EventLog, "read_all", read_all)
    monkeypatch.setattr(planning, "plan", plan)
    return n


ASK = {
    "next": lambda r: ready.next_(r, agent=ME),
    "status": lambda r: overview.status(r, agent=ME),
    "brief": lambda r: lifecycle.brief(r, agent=ME),
    "lanes": lambda r: lane_views.lanes(r, agent=ME),
    "next --lane": lambda r: pull.next_lane(r, lane=ME, agent=ME),
    "dispatch": lambda r: dispatch.dispatch(r, agent=ME, briefs=False),
}


@pytest.mark.parametrize("verb", ASK)
def test_the_limit_reads_no_log_and_a_question_is_planned_once(proj, seen, verb):
    out = ASK[verb](proj)
    assert out.exit in (0, 2), out.reason
    assert seen["limits"] > 0, "the limit was not worked out: this proves nothing"
    assert (seen["reads"], seen["other"], seen["plans"]) == (0, 0, 1)


def test_a_phase_is_another_question(proj, seen):
    """`dispatch --phase` offers from the phase and reports on the whole queue: two plans."""
    out = dispatch.dispatch(proj, agent=ME, briefs=False, phase="P1")
    assert out.exit == 0, out.reason
    assert (seen["reads"], seen["other"], seen["plans"]) == (0, 0, 2)


@pytest.mark.parametrize("scope", ["load", "view", "no load of its own"])
def test_the_limit_is_the_one_the_whole_log_gives(proj, monkeypatch, scope):
    """Also in a log view, whose State remembers no events, and for a State folded elsewhere: the
    rates are taken from every event of the log, so they cannot differ."""
    given = []
    real = FL._log_signals
    monkeypatch.setattr(FL, "_log_signals", lambda ev, now: given.append(list(ev)) or real(ev, now))
    with log_view() if scope == "view" else contextlib.nullcontext():
        if scope == "no load of its own":
            log, cfg = EventLog(proj, ME), Config.load(proj)
            st = fold(log.read_all(), strict=False)
        else:
            log, cfg, st = _load(proj, ME)
        given.clear()  # a due sample of the load asks too
        got = planning.limit_now(proj, log, cfg, st)
    whole = EventLog(proj, "reader").read_all()
    assert [[e.id for e in events] for events in given] == [[e.id for e in whole]]
    assert got == FL.limit_for(proj, cfg, st, whole)
