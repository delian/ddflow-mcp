"""LR-lane-reporting: `ddflow lanes` says of each lane only what is true of that lane.

One test (or more) for each fault reproduced from this project's own log on 2026-12-27.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from conftest import run_cli

from ddflow.adapters.clock import DEFAULT as CLOCK
from ddflow.core import clock
from ddflow.core.model import fold
from ddflow.core.schedule import plan
from ddflow.services import lane_blocked as LBL
from ddflow.services import lanes as LN
from ddflow.services import waiting as WG
from ddflow.services.gates import running as RUN
from ddflow.services.lanes import present as PR
from ddflow.services.lanes import states as S


def _now() -> float:
    """The wall clock, through its port."""
    return CLOCK.wall()


def _task(log, item: str, **data) -> None:
    log.append("task.added", item, {"globs": [f"{item}.py"], **data})


def _claim(log, item: str, holder: str = "", ttl: float = 100_000.0) -> None:
    log.append(
        "lease.acquired",
        item,
        {
            "holder": holder or log.agent_id,
            "at": _now(),
            "ttl_s": ttl,
            "globs": [f"{item}.py"],
        },
    )
    log.append("item.started", item, {})


def _release(log, item: str) -> None:
    log.append("lease.released", item, {"holder": log.agent_id})


def _lanes(log, cfg, later: float = 1.0, probe=None) -> dict:
    events = log.read_all()
    st = fold(events)
    now = _now() + later
    rows = LN.build(events, st, cfg, now, plan(st, cfg, agent="\0lanes", now=now), probe=probe)
    return {ln.name: ln for ln in rows}


def _ask(log, ask_id: str, item: str) -> None:
    log.append(
        "ask.requested",
        ask_id,
        {
            "id": ask_id,
            "type": "approval",
            "subject": item,
            "verb": "review.force",
            "canon": json.dumps({"item": item}),
            "expires_at": (clock.now_utc() + timedelta(days=2)).isoformat(),
        },
    )


# 1: a free lane waits only for what is its own


def test_a_finished_lane_does_not_wait_for_other_lanes_blocked_items(log, cfg):
    _task(log, "Mine")
    _task(log, "Held")
    log.append("task.added", "Stuck", {"globs": ["Held.py"]})
    _claim(log, "Held", "other")
    _claim(log, "Mine")
    log.append("item.completed", "Mine", {})
    _release(log, "Mine")
    lane = _lanes(log, cfg)[log.agent_id]
    assert lane.state not in (S.WAIT_GLOB, S.WAIT_DEP), lane
    assert "blocked by" not in lane.detail


def test_a_lane_with_its_own_recorded_wait_is_shown_waiting(log, cfg):
    _task(log, "Held")
    _task(log, "Wanted", needs=[])
    log.append("session.started", "s1", {"tool": "t", "model": "m"})
    _claim(log, "Held", "other")
    WG.register(log, cfg, fold(log.read_all()), "Wanted", log.agent_id, ["Held.py"], _now())
    lane = _lanes(log, cfg)[log.agent_id]
    assert lane.state == S.WAIT_GLOB and "Held" in lane.detail, lane


# 2: a lane that stopped is not idle with work waiting for it


def test_stop_with_nothing_held_marks_the_lane_stopped(log, cfg, repo):
    _task(log, "Mine")
    _task(log, "Next")
    log.append("session.started", "s1", {"tool": "t", "model": "m"})
    _claim(log, "Mine")
    log.append("item.completed", "Mine", {})
    _release(log, "Mine")
    assert _lanes(log, cfg)[log.agent_id].state == S.IDLE_READY
    run_cli(repo, "stop", agent=log.agent_id)
    assert _lanes(log, cfg)[log.agent_id].state == S.STOPPED_DONE


def test_a_stopped_lane_that_speaks_again_is_a_lane_again(log, cfg, repo):
    _task(log, "Next")
    log.append("session.started", "s1", {"tool": "t", "model": "m"})
    run_cli(repo, "stop", agent=log.agent_id)
    log.append("session.prompt", "s1", {"text": "go on"})
    assert _lanes(log, cfg)[log.agent_id].state not in S.STOPPED


# 3: the harness, model, item and heartbeat of a lane are current


def test_harness_and_model_come_from_the_session_that_writes_now(log, cfg):
    log.append("session.started", "mine", {"tool": "hook", "model": ""})
    log.append("session.started", "other", {"tool": "cursor", "model": "grok"})
    log.append("session.prompt", "mine", {"text": "hello"})
    lane = _lanes(log, cfg)[log.agent_id]
    assert (lane.harness, lane.model, lane.session) == ("hook", "", "mine")


def test_a_free_lane_shows_no_item_or_heartbeat_older_than_the_window(log, cfg):
    _task(log, "Old")
    log.append("session.started", "s1", {"tool": "t", "model": "m"})
    _claim(log, "Old", ttl=1.0)
    log.append("lease.renewed", "Old", {"holder": log.agent_id, "at": _now()})
    _release(log, "Old")
    log.append("session.prompt", "s1", {"text": "hello"})
    cfg.lanes.window_s = 100
    cfg.lanes.ghost_after_s = 0
    events = log.read_all()
    st = fold(events)
    now = _now() + 1000
    # the lane spoke just now, long after it last had to do with the item
    late = [e if e.kind != "session.prompt" else _shifted(e, 999) for e in events]
    rows = LN.build(late, st, cfg, now, plan(st, cfg, agent="\0lanes", now=now))
    lane = next(ln for ln in rows if ln.name == log.agent_id)
    assert (lane.item, lane.heartbeat) == ("", 0.0), lane


def _shifted(event, seconds: float):
    from dataclasses import replace

    ts = datetime.fromtimestamp(_now() + seconds, UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return replace(event, ts=ts)


# 4 and 5: work, a live run, and heartbeats alone


def test_a_live_run_is_shown(log, cfg, repo):
    _task(log, "A")
    _claim(log, "A")
    log.append("gate.started", "A", {"gate": "ci"})
    RUN.mark_started(repo, "A", "ci")
    lane = _lanes(log, cfg, later=600, probe=RUN.running_since(repo))[log.agent_id]
    assert lane.run_s >= 599 and not lane.run_lost
    assert "ci (running 10m)" in LN.render_ledger([lane], _now() + 600)
    assert lane.quiet == ""


def test_heartbeats_without_work_are_said_to_be_only_heartbeats(log, cfg):
    _task(log, "A")
    _claim(log, "A")
    log.append("gate.passed", "A", {"gate": "rules"})
    later = 2 * cfg.lanes.idle_s
    events = log.read_all()
    events.append(_shifted(_renewal(log, "A"), later))
    st = fold(events)
    now = _now() + later + 1
    st.items["A"].lease.renewed_at = now - 1
    rows = LN.build(events, st, cfg, now, plan(st, cfg, agent="\0lanes", now=now))
    lane = next(ln for ln in rows if ln.name == log.agent_id)
    assert lane.quiet.startswith("heartbeats only for 1h"), lane
    assert lane.quiet in LN.render_ledger([lane], now)
    assert lane.as_dict(now)["last_work_age_s"] >= later - 1


def test_quiet_notes_show_sub_hour_spans_in_minutes():
    assert PR._quiet(30 * 60, 60, 15 * 60) == (
        "heartbeats only for 30m; stuck or busy cannot be told"
    )
    assert PR._quiet(30 * 60, 15 * 60, 15 * 60) == (
        "no work or live gate run for 30m, last heartbeat 15m ago; "
        "stuck or busy cannot be told"
    )


def _renewal(log, item: str):
    log.append("lease.renewed", item, {"holder": log.agent_id, "at": _now()})
    return log.read_all()[-1]


# 6: the step is the item's own


def test_the_step_is_of_the_item_the_row_shows(log, cfg):
    _task(log, "A")
    _task(log, "B")
    _claim(log, "B")
    log.append("gate.started", "B", {"gate": "ci"})
    _claim(log, "A")
    lane = _lanes(log, cfg)[log.agent_id]
    assert lane.item == "A", lane  # the freshest claim is the row's item
    assert lane.mid_gate == "" and lane.step != "ci", lane


def test_a_run_with_no_live_process_says_so(log, cfg, repo):
    _task(log, "A")
    _claim(log, "A")
    log.append("gate.started", "A", {"gate": "ci"})
    lane = _lanes(log, cfg, probe=RUN.running_since(repo))[log.agent_id]
    assert lane.run_lost
    assert "ci (no live run)" in LN.render_ledger([lane], _now())


# 7: a lane that paused on its ask waits


def test_a_lane_that_paused_on_its_ask_is_shown_waiting(log, cfg, repo):
    _task(log, "A")
    log.append("session.started", "s1", {"tool": "t", "model": "m"})
    _claim(log, "A")
    _ask(log, "Q1", "A")
    log.append("item.paused", "A", {"note": "waiting", "by": log.agent_id})
    _release(log, "A")
    cfg.schedule.blocked_after_s = 0
    now = _now() + 1
    st = fold(log.read_all())
    assert LBL.blocked(repo, st, cfg, now) == {}  # it holds no slot
    found = LBL.shown(repo, st, cfg, now)
    assert found["A"].on == ("Q1",)
    lanes = LBL.mark(list(_lanes(log, cfg).values()), found, now, {})
    lane = next(ln for ln in lanes if ln.name == log.agent_id)
    assert lane.blocked.startswith("waiting on approval Q1")
    assert "waiting" in LN.render_ledger([lane], now)


# what cannot be known is said


def test_lanes_says_what_it_cannot_see(log, repo):
    log.append("session.started", "s1", {"tool": "t", "model": "m"})
    code, out, err = run_cli(repo, "lanes")
    assert code == 0, err
    assert "harness permission prompt" in out and "stuck or busy" in out
    code, out, _ = run_cli(repo, "lanes", "--json")
    assert "permission prompt" in json.loads(out)["not_visible"]


def test_the_lead_view_says_what_it_cannot_see_too(log, repo):
    log.append("session.started", "s1", {"tool": "t", "model": "m"})
    code, out, err = run_cli(repo, "lanes", "lead", "--json")
    assert code == 0, err
    body = json.loads(out)
    assert "permission prompt" in body["not_visible"] and "permission prompt" in body["text"]


def test_a_repeated_request_of_one_ask_is_named_once(log, cfg, repo):
    _task(log, "A")
    _claim(log, "A")
    _ask(log, "Q1", "A")
    _ask(log, "Q1", "A")
    log.append("item.paused", "A", {"note": "waiting", "by": log.agent_id})
    _release(log, "A")
    cfg.schedule.blocked_after_s = 0
    assert LBL.shown(repo, fold(log.read_all()), cfg, _now() + 1)["A"].on == ("Q1",)


def test_a_lane_that_only_ever_heartbeats_is_said_to(log, cfg):
    _task(log, "A")
    _claim(log, "A")
    later = 2 * cfg.lanes.idle_s
    events = log.read_all()
    events.append(_shifted(_renewal(log, "A"), later))
    st = fold(events)
    now = _now() + later + 1
    st.items["A"].lease.renewed_at = now - 1
    rows = LN.build(events, st, cfg, now, plan(st, cfg, agent="\0lanes", now=now))
    lane = next(ln for ln in rows if ln.name == log.agent_id)
    assert lane.quiet.startswith("heartbeats only for 1h"), lane


def test_a_pause_leaves_no_lease_so_a_paused_ask_is_still_shown(repo):
    run_cli(repo, "task", "add", "X", "--title", "X fixture", "--globs", "f.py")
    assert run_cli(repo, "claim", "X", "--no-worktree", agent="holder")[0] == 0
    assert run_cli(repo, "pause", "X", "--note", "waiting", agent="holder")[0] == 0
    code, out, _ = run_cli(repo, "show", "X", "--json")
    assert code == 0 and not json.loads(out).get("lease"), out


def test_a_heartbeat_before_stop_does_not_unstop_a_lane(log, cfg, repo):
    _task(log, "Mine")
    log.append("session.started", "s1", {"tool": "t", "model": "m"})
    _claim(log, "Mine")
    _renewal(log, "Mine")
    log.append("item.completed", "Mine", {})
    _release(log, "Mine")
    run_cli(repo, "stop", agent=log.agent_id)
    assert _lanes(log, cfg)[log.agent_id].state == S.STOPPED_DONE


def test_a_renewal_stamped_after_the_stop_does_not_unstop_a_free_lane(log, cfg, repo):
    _task(log, "Mine")
    log.append("session.started", "s1", {"tool": "t", "model": "m"})
    _claim(log, "Mine")
    log.append("item.completed", "Mine", {})
    _release(log, "Mine")
    run_cli(repo, "stop", agent=log.agent_id)
    events = log.read_all()
    events.append(_shifted(_renewal(log, "Mine"), 30))  # a trailing beat of the released lease
    st = fold(events, strict=False)
    st.items["Mine"].lease = None
    now = _now() + 60
    rows = LN.build(events, st, cfg, now, plan(st, cfg, agent="\0lanes", now=now))
    lane = next(ln for ln in rows if ln.name == log.agent_id)
    assert lane.state == S.STOPPED_DONE, lane


def test_a_paused_item_that_still_has_a_lease_is_shown_waiting(log, cfg, repo):
    _task(log, "A")
    _claim(log, "A")
    _ask(log, "Q1", "A")
    log.append("item.paused", "A", {"note": "waiting", "by": log.agent_id})
    cfg.schedule.blocked_after_s = 0
    st = fold(log.read_all())
    assert st.items["A"].lease is not None and st.items["A"].paused
    assert LBL.shown(repo, st, cfg, _now() + 1)["A"].on == ("Q1",)


def test_heartbeats_are_said_of_a_lane_that_wrote_no_work_at_all(log, cfg):
    _task(log, "A")
    later = 2 * cfg.lanes.idle_s
    # the claim was written by another process for the lane: nothing is the lane's own work
    log.append(
        "lease.acquired",
        "A",
        {"holder": "quiet-lane", "at": _now(), "ttl_s": 100_000, "globs": ["A.py"]},
    )
    events = log.read_all()
    st = fold(events)
    now = _now() + later
    st.items["A"].lease.renewed_at = now - 1
    rows = LN.build(events, st, cfg, now, plan(st, cfg, agent="\0lanes", now=now))
    lane = next(ln for ln in rows if ln.name == "quiet-lane")
    assert lane.last_work == 0.0 and lane.quiet.startswith("heartbeats only for 1h"), lane


def test_a_hidden_old_item_takes_its_step_with_it(log, cfg):
    _task(log, "Old")
    log.append("session.started", "s1", {"tool": "t", "model": "m"})
    _claim(log, "Old")
    log.append("gate.started", "Old", {"gate": "unit_tests"})
    _release(log, "Old")
    cfg.lanes.window_s = 100
    cfg.lanes.ghost_after_s = 0
    events = [*log.read_all()]
    log.append("session.prompt", "s1", {"text": "hello"})
    events.append(_shifted(log.read_all()[-1], 999))
    st = fold(events, strict=False)
    now = _now() + 1000
    rows = LN.build(events, st, cfg, now, plan(st, cfg, agent="\0lanes", now=now))
    lane = next(ln for ln in rows if ln.name == log.agent_id)
    assert (lane.item, lane.mid_gate) == ("", "") and lane.step != "unit_tests", lane


def test_a_lane_with_another_item_it_can_work_on_is_not_waiting(log, cfg, repo):
    _task(log, "B")
    _task(log, "A")
    _claim(log, "B")
    _claim(log, "A")
    _ask(log, "Q1", "A")
    cfg.schedule.blocked_after_s = 0
    st = fold(log.read_all())
    now = _now() + 1
    found = LBL.shown(repo, st, cfg, now)
    assert list(found) == ["A"]
    lane = LN.Lane(name=log.agent_id, item="A", state=S.WORKING)
    (got,) = LBL.mark([lane], found, now, st.active_leases(now, cfg.lease.grace_s))
    # it still works (on B), and the wait on A is said all the same
    assert got.blocked.startswith("A: waiting on approval Q1") and got.also_working
    text = LN.render_ledger([got], now)
    assert "A: waiting on approval Q1" in text and "it also holds B" in text
    assert " partly waiting " in text.splitlines()[1]  # neither all working nor all waiting


def test_heartbeats_far_apart_are_still_only_heartbeats(log, cfg):
    _task(log, "A")
    _claim(log, "A")
    log.append("gate.passed", "A", {"gate": "rules"})
    limit = cfg.lanes.idle_s
    events = log.read_all()
    st = fold(events)
    now = _now() + 6 * limit
    st.items["A"].lease.renewed_at = now - 2 * limit  # beat after the work, then none for a while
    st.items["A"].lease.ttl_s = 100_000
    rows = LN.build(events, st, cfg, now, plan(st, cfg, agent="\0lanes", now=now))
    lane = next(ln for ln in rows if ln.name == log.agent_id)
    # no beat for longer than idle_s: not "heartbeats only", and the last beat's age is said
    assert lane.quiet.startswith("no work or live gate run for 3h, last heartbeat 1h ago"), lane


def test_a_stopped_lane_with_other_leases_still_names_its_stop():
    lane = LN.Lane(
        name="x", item="A", state=S.STOPPED_ENDED, blocked="A: waiting", also_working=True
    )
    text = LN.render_ledger([lane], _now())
    assert f"{S.STOPPED_ENDED}; waiting" in text and "partly waiting" not in text
