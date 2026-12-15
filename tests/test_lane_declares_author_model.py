"""B0275e90828: a launched lane's author model is declared by the launcher, which chose it.

The lane gets DDFLOW_AGENT and only hook sessions (model ""), so every review it ran saw an
unknown author. The launcher writes a ``session.started`` for the lane agent naming the model
(and family) it launched; hook sessions do not hide it (B14b9e58413). Only the fake agent runs.
"""

# ruff: noqa: F811
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_lane_launch_generic import (  # noqa: F401  (fixtures + helpers)
    LN,
    PR,
    _env,
    cat,
    descriptor,
    fake_claude,
    request,
    state,
    streams,
    tpl,
    tree,
)

from ddflow.api.review.tier import _author
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services.recovery_measurement import open_session_model


def _launch(tmp_path, tree, t):
    repo, _, home = tree
    descriptor(repo)
    streams(repo)
    log = EventLog(repo, "controller")  # the launcher is NOT the lane's identity
    r = LN.launch(request(tmp_path, tree, t=t, log=log))
    assert isinstance(r, LN.Launched), r
    r.driver.stop(r.handle)
    r.release()
    PR.resolve("claude", repo).cleanup(home)
    return log


def _hook_session(log, agent):
    EventLog(log.root, agent).append("session.started", "h-1", {"tool": "hook", "model": ""})


def test_launch_declares_the_routes_served_model_for_the_lane(tmp_path, tree):
    log = _launch(tmp_path, tree, tpl())
    _hook_session(log, "lane-7")  # what a harness hook opens afterwards
    st = fold(log.read_all(), strict=False)
    assert open_session_model(st, "lane-7") == "SERVED-MODEL-ID"
    started = [e for e in log.read_all() if e.kind == "session.started" and e.subject != "h-1"]
    assert [e.agent for e in started] == ["lane-7"]
    assert started[0].data["family"] == "deepseek"
    assert started[0].data["model"] == "SERVED-MODEL-ID" and started[0].data["tool"] == "launcher"


def test_the_template_model_wins_and_the_family_is_the_last_resort(tmp_path, tree):
    log = _launch(tmp_path, tree, tpl(model="my-model"))
    assert open_session_model(fold(log.read_all(), strict=False), "lane-7") == "my-model"


def test_kilo_shaped_prep_and_the_family_fallback():
    """Kilo and opencode preps carry the model on ``endpoint`` (the lan-kimi route); a harness
    login serving no model still declares its family, never ''."""
    from types import SimpleNamespace as NS

    t = tpl(family="moonshot")
    kimi = NS(endpoint=NS(model="moonshotai/Kimi-K3.1-Pro"), model="")
    assert LN.declared_model(t, kimi) == "moonshotai/Kimi-K3.1-Pro"
    assert LN.declared_model(t, NS(endpoint=None, model="")) == "moonshot"
    assert LN.declared_model(tpl(family=""), NS(endpoint=None, model="")) == ""
    assert LN.declared_model(tpl(family="", model="m"), NS(endpoint=None, model="")) == "m"


def test_the_declared_model_gives_the_author_for_the_review_tier(tmp_path, tree):
    log = _launch(tmp_path, tree, tpl())
    _hook_session(log, "lane-7")
    st = fold(log.read_all(), strict=False)
    assert _author(st, Config(), "lane-7") == "SERVED-MODEL-ID"


def test_a_log_that_cannot_be_reopened_as_the_lane_writes_nothing_under_the_wrong_agent(
    tmp_path, tree
):
    class Opaque:
        agent_id = "controller"

        def __init__(self):
            self.rows = []

        def append(self, kind, subject, data=None):
            self.rows.append((kind, data))

    repo, _, home = tree
    descriptor(repo)
    streams(repo)
    log = Opaque()
    r = LN.launch(request(tmp_path, tree, log=log))
    assert isinstance(r, LN.Launched), r
    r.driver.stop(r.handle)
    r.release()
    PR.resolve("claude", repo).cleanup(home)
    assert [k for k, _ in log.rows] == ["session.note", "session.note"]  # undeclared, audited
    assert "author_undeclared" in log.rows[0][1]["text"]


def test_the_family_is_written_when_the_harness_serves_no_model(tmp_path, tree):
    from types import SimpleNamespace as NS

    repo, wt, _ = tree
    log = EventLog(repo, "lane-7")
    req = NS(log=log, agent="lane-7", cfg=Config(), worktree=wt)
    LN._write_author(req, tpl(family="moonshot"), NS(endpoint=None, model=""))
    assert open_session_model(fold(log.read_all(), strict=False), "lane-7") == "moonshot"


def test_any_log_failure_is_an_audit_note_not_a_lost_lane(tmp_path, tree):
    class Dying:
        agent_id = "lane-7"

        def __init__(self):
            self.rows = []

        def append(self, kind, subject, data=None):
            if kind == "session.started":
                raise sqlite3.OperationalError("database is locked")
            self.rows.append((kind, data))

    repo, _, home = tree
    descriptor(repo)
    streams(repo)
    log = Dying()
    r = LN.launch(request(tmp_path, tree, log=log))
    assert isinstance(r, LN.Launched), r
    r.driver.stop(r.handle)
    r.release()
    PR.resolve("claude", repo).cleanup(home)
    assert "author_undeclared OperationalError" in log.rows[0][1]["text"]
    assert "OperationalError" in json.loads(r.decision_note)["author_undeclared"]
