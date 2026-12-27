"""SL-blocked-state: a blocked lane is defined in one place, and shown as waiting.

A live lease is blocked only when ddflow's records show it: an approval or question of its
holder pending longer than `[schedule].blocked_after_s`, or a recorded wait on another item or
locked file. Silence, a running gate, a parked item or a lapsed lease say nothing of the kind.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta

from conftest import run_cli

from ddflow.core.model import fold
from ddflow.services import lane_blocked as LBL
from ddflow.services import waiting as WG
from ddflow.services import waits as WT
from ddflow.services.gates import running as RUN
from ddflow.services.lanes import states as S
from ddflow.services.lanes.ledger import Lane
from ddflow.services.lanes.render import render_ledger

LATER = 3600.0


def _lease(log, item: str, holder: str = "", ttl: float = 100_000.0) -> None:
    log.append("task.added", item, {"globs": [f"{item}.py"]})
    log.append(
        "lease.acquired",
        item,
        {
            "holder": holder or log.agent_id,
            "at": time.time(),
            "ttl_s": ttl,
            "globs": [f"{item}.py"],
        },
    )
    log.append("item.started", item, {})


def _ask(log, ask_id: str, item: str, *, kind: str = "approval", verb: str = "review.force", **kw):
    log.append(
        "ask.requested",
        ask_id,
        {
            "id": ask_id,
            "type": kind,
            "subject": item,
            "verb": verb if kind == "approval" else "",
            "canon": json.dumps({"item": item}),
            "expires_at": (datetime.now(UTC) + timedelta(days=2)).isoformat(),
            **kw,
        },
    )


def _blocked(log, cfg, repo, later: float = LATER):
    return LBL.blocked(repo, fold(log.read_all()), cfg, time.time() + later)


def test_the_default_delay_is_ten_minutes(cfg):
    assert cfg.schedule.blocked_after_s == 600


def test_an_ask_pending_longer_than_the_delay_blocks_its_lane(log, cfg, repo):
    _lease(log, "A")
    _ask(log, "Q1", "A")
    got = _blocked(log, cfg, repo)
    assert list(got) == ["A"]
    assert got["A"].kind == "approval" and got["A"].on == ("Q1",)
    assert got["A"].holder == log.agent_id


def test_a_younger_ask_does_not(log, cfg, repo):
    _lease(log, "A")
    _ask(log, "Q1", "A")
    assert _blocked(log, cfg, repo, later=60.0) == {}


def test_a_question_about_the_item_blocks_too(log, cfg, repo):
    _lease(log, "A")
    _ask(log, "Q1", "A", kind="question")
    assert _blocked(log, cfg, repo)["A"].kind == "question"


def test_a_pin_request_of_the_holder_blocks_what_it_holds(log, cfg, repo):
    _lease(log, "A")
    _ask(log, "Q1", "a-pin", verb="pins.regenerate")
    assert list(_blocked(log, cfg, repo)) == ["A"]


def test_asks_that_say_nothing_about_this_lane(log, cfg, repo):
    _lease(log, "A")
    _lease(log, "B", "someone-else")
    _ask(log, "Qown", "A", bot_answerable=True)  # the agent may answer it itself
    _ask(log, "Qnone", "")  # names no item
    _ask(log, "Qother", "B")  # asked by this agent about an item another one holds
    _ask(log, "Qdone", "A")
    log.append("ask.answered", "Qdone", {"id": "Qdone", "outcome": "approved"})
    _ask(log, "Qgone", "A", expires_at="2000-01-01T00:00:00+00:00")
    assert _blocked(log, cfg, repo) == {}


def test_a_recorded_wait_for_a_locked_file_blocks(log, cfg, repo):
    _lease(log, "A")
    _lease(log, "B", "someone-else")
    st = fold(log.read_all())
    WG.register(
        log, cfg, st, "A", log.agent_id, ["A.py", "B.py"], time.time(), lease=st.items["A"].lease
    )
    got = _blocked(log, cfg, repo)
    assert got["A"].kind == "wait" and got["A"].on == ("B",)
    log.append("lease.released", "B", {"holder": "someone-else"})
    assert _blocked(log, cfg, repo) == {}


def test_a_ddflow_wait_for_another_item_blocks(log, cfg, repo):
    _lease(log, "A")
    _lease(log, "B", "someone-else")
    WT.register(
        repo,
        WT.Waiter(
            agent=log.agent_id,
            item="B",
            waiting_on=["B"],
            since=time.time(),
            until=time.time() + 100_000,
        ),
    )
    got = _blocked(log, cfg, repo)
    assert got["A"].kind == "wait" and got["A"].on == ("B",)


def test_a_recorded_wait_blocks_at_once_only_an_ask_is_delayed(log, cfg, repo):
    _lease(log, "A")
    _lease(log, "B", "someone-else")
    WT.register(
        repo,
        WT.Waiter(
            agent=log.agent_id,
            item="B",
            waiting_on=["B"],
            since=time.time(),
            until=time.time() + 100_000,
        ),
    )
    assert list(_blocked(log, cfg, repo, later=1.0)) == ["A"]


def test_a_stopped_blocked_lane_keeps_its_stop_and_says_it_waits():
    lane = Lane(name="x", item="A", state=S.STOPPED_ENDED, blocked="waiting on approval Q for 1m")
    assert f"{S.STOPPED_ENDED}; waiting" in render_ledger([lane], time.time())


def test_a_lane_running_a_gate_is_not_blocked(log, cfg, repo):
    _lease(log, "A")
    _ask(log, "Q1", "A")
    RUN.mark_started(repo, "A", "ci")
    assert _blocked(log, cfg, repo) == {}


def test_silence_parking_and_a_lapsed_lease_are_not_blocked(log, cfg, repo):
    _lease(log, "A")  # silent: nothing recorded
    _lease(log, "P")
    _ask(log, "Qp", "P")
    log.append("item.paused", "P", {"note": "parked"})
    _lease(log, "L", ttl=1.0)
    _ask(log, "Ql", "L")
    assert _blocked(log, cfg, repo) == {}


def _cli_queue(log, repo) -> None:
    (repo / ".ddflow").mkdir(exist_ok=True)
    cfg_file = repo / ".ddflow" / "config.toml"
    old = cfg_file.read_text() if cfg_file.exists() else ""
    cfg_file.write_text(old + "\n[schedule]\nblocked_after_s = 0\n")
    log.append("session.started", "s1", {"tool": "t", "model": "m"})
    _lease(log, "A")


def test_lanes_status_and_brief_show_a_blocked_lane_as_waiting(log, repo):
    _cli_queue(log, repo)
    _ask(log, "Qshow", "A")
    for argv in (["lanes"], ["status"], ["brief"]):
        code, out, err = run_cli(repo, *argv)
        assert code == 0, (argv, err)
        assert "waiting on approval Qshow" in out, (argv, out)
    code, out, _ = run_cli(repo, "lanes", "--json")
    row = next(r for r in json.loads(out)["lanes"] if r["item"] == "A")
    assert row["blocked"].startswith("waiting on approval Qshow")


def test_nothing_is_added_while_nobody_is_blocked(log, repo):
    _cli_queue(log, repo)
    for argv in (["lanes"], ["status"], ["brief"]):
        code, out, err = run_cli(repo, *argv)
        assert code == 0, (argv, err)
        assert "Blocked lanes" not in out and "waiting on" not in out, (argv, out)
    code, out, _ = run_cli(repo, "lanes", "--json")
    assert all("blocked" not in r for r in json.loads(out)["lanes"])
