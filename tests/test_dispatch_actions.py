"""AD-tick-contract dispatch@2 contract, admission and permission regressions."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from conftest import run_cli
from test_orchestrator_monitor import _state

from ddflow.api.dispatch import dispatch
from ddflow.infra.log import EventLog
from ddflow.services.dispatch.plan import Move
from ddflow.services.orchestrator import Act, action_row

pytest_plugins = "test_lane_owner_epoch"


def _rows(cfg):
    return [
        action_row(cfg, Act("recover", "STALL", "interrupted"), owner="controller", now=100),
        action_row(cfg, Act("complete", "MERGE", "already merged"), owner="controller", now=100),
        action_row(cfg, Act("resume", "PAUSED", "clean pause"), owner="controller", now=100),
        action_row(cfg, Act("fill", "READY", "ready"), owner="controller", now=100),
    ]


def test_default_contract_delay_matches_dispatch_config(cfg):
    from ddflow.services.dispatch.actions import contract

    cfg.dispatch.next_check_s = 60
    stream = contract(cfg, [])
    assert stream["next_in_s"] == 60
    assert stream["next_check_s"] == 60


def test_real_dispatch_with_world_facts_honors_configured_delay(repo):
    assert run_cli(repo, "config", "--set", "dispatch.next_check_s", "60")[0] == 0

    stream = dispatch(repo, agent="controller", mode="plan", briefs=False)

    assert stream.exit == 0
    assert stream.data["next_in_s"] == 60
    assert stream.data["next_check_s"] == 60


def test_dispatch_fixture_has_one_typed_stream_and_stable_action_ids(log, cfg):
    st = _state(log)
    log.append("task.added", "READY3", {"parent": "P1", "priority": 5, "globs": ["r3/*"]})
    assert not st.items["STALL"].terminal

    from ddflow.services.dispatch.actions import Rest, contract

    rest = Rest(
        moves=[Move("RESUME", "stopped-lane", "lane stopped; reopen its brief")],
        lanes={"stopped-lane": {"item": "STOPPED", "harness": "generic", "owner": "controller"}},
        launches={"READY": {"lane": "template-neutral", "brief": "implement READY"}},
        next_in_s=270,
    )
    first = contract(cfg, _rows(cfg), rest=rest, controller="controller", repo=log.root)
    second = contract(cfg, _rows(cfg), rest=rest, controller="controller", repo=log.root)

    assert first == second
    assert first["schema"] == "dispatch@2"
    assert first["tick_id"] == f"tick:{first['fingerprint']}"
    verbs = {(a["verb"], a["item"]) for a in first["actions"]}
    assert {
        ("recover", "STALL"),
        ("complete", "MERGE"),
        ("resume", "PAUSED"),
        ("resume", "STOPPED"),
        ("refill", "READY"),
    } <= verbs
    _assert_typed_actions(first)


def _assert_typed_actions(stream):
    for action in stream["actions"]:
        assert action["schema"] == "dispatch_action@2"
        assert action["id"] and action["mode"] in {"auto", "ask"}
        assert {"id", "lane", "item", "why", "evidence", "next_call"} <= action.keys()
        assert action["evidence"]
        assert action["next_call"]["cli"].startswith("ddflow ")
        assert {"tool", "arguments"} <= action["next_call"]["mcp"].keys()
        assert "m" not in action["next_call"]["mcp"]
        assert action["next_call"]["mcp"]["tool"].startswith("ddflow_")
        assert isinstance(action["next_call"]["mcp"]["arguments"], dict)
        assert action["id"].startswith(action["verb"] + ":")
    refill = next(a for a in stream["actions"] if a["verb"] == "refill")
    assert refill["lane"] == "template-neutral"
    assert refill["send"]["bounded"] is True
    assert refill["send"]["text"].startswith("<ddflow-record ")
    assert "implement READY" in refill["send"]["text"]
    assert stream["next_in_s"] == 270


def test_refill_off_action_id_uses_its_own_verb_once(cfg):
    from ddflow.services.dispatch.actions import _off_action

    assert _off_action({"verb": "fill"}, "refill", "lane", "READY")["id"] == "refill:lane:READY"
    assert _off_action({"id": "fill:lane:READY"}, "refill", "lane", "READY")["id"] == (
        "refill:lane:READY"
    )


def test_exhausted_recovery_is_operator_question_even_with_automatic_capacity(cfg):
    from ddflow.services.dispatch.actions import contract

    cfg.dispatch.resume_per_lane_h = 0
    row = action_row(
        cfg, Act("resume", "PAUSED", "clean pause"), owner="controller", now=100, remaining=0
    )
    assert row["state"] == "operator_unavailable"
    actions = contract(cfg, [row], controller="controller")["actions"]

    assert len(actions) == 1
    action = actions[0]
    assert {"mode": action["mode"], "state": action["state"]} == {
        "mode": "ask",
        "state": "operator_unavailable",
    }
    assert action["owner"] == "operator" and action["attempt_budget"] == 0
    assert "agent_action" not in action
    assert action["question"] == row["question"]
    assert action["next_call"] == row["next_call"]


@pytest.mark.parametrize("cap", [1, 0])
def test_configured_person_actions_do_not_use_the_automatic_cap(cfg, cap):
    from ddflow.services.dispatch.actions import contract

    cfg.dispatch.actions_max = cap
    cfg.dispatch.act = {**cfg.dispatch.act, "recover": "ask", "resume": "ask", "complete": "off"}

    rows = _rows(cfg)
    result = contract(cfg, rows, controller="controller")
    person_actions = [a for a in result["actions"] if a["item"] in {"STALL", "PAUSED"}]

    assert [(a["item"], a["mode"], a["owner"]) for a in person_actions] == [
        ("STALL", "ask", "operator"),
        ("PAUSED", "ask", "operator"),
    ]
    state = "actionable" if cap else "operator_unavailable"
    assert all(a["state"] == state and "agent_action" not in a for a in person_actions)
    assert [a["next_call"] for a in person_actions] == [rows[0]["next_call"], rows[2]["next_call"]]
    automatic = [a["item"] for a in result["actions"] if a["mode"] == "auto"]
    assert automatic == (["READY"] if cap else [])
    if not cap:
        (fallback,) = [a for a in result["actions"] if a not in person_actions]
        assert fallback["item"] == "READY"
        assert fallback["blocker"]["kind"] == "action_budget"


def test_cap_off_zero_and_per_lane_circuit_are_explicit(log, cfg):
    cfg.dispatch.actions_max = 2
    cfg.dispatch.act = {**cfg.dispatch.act, "complete": "off", "resume": "ask"}

    from ddflow.services.dispatch.actions import contract

    out = contract(cfg, _rows(cfg), controller="controller", repo=log.root)

    assert [a["verb"] for a in out["actions"]] == ["recover", "refill", "resume"]
    assert out["actions_omitted"] == 1
    assert [a["mode"] for a in out["actions"]] == ["auto", "auto", "ask"]
    cfg.dispatch.actions_max = 0
    zero = contract(cfg, _rows(cfg), controller="controller", repo=log.root)
    assert [a["verb"] for a in zero["actions"]] == ["resume", "recover"]
    resume, recover = zero["actions"]
    assert resume["mode"] == "ask" and resume["state"] == "operator_unavailable"
    assert resume["question"].startswith("Resume PAUSED manually")
    assert recover["mode"] == "ask" and recover["state"] == "operator_unavailable"
    assert "ddflow claim STALL" in recover["question"]
    assert zero["state"] == "blocked"


def test_rolling_launch_counter_does_not_change_identity_of_same_actions(cfg):
    from ddflow.services.dispatch.actions import Rest, contract

    cfg.dispatch.launches_per_h = 4
    remaining = [2, 3]
    streams = [
        contract(cfg, [], rest=Rest(launches_remaining=available), controller="controller")
        for available in remaining
    ]
    assert [stream["caps"]["launches_remaining"] for stream in streams] == remaining
    assert streams[0]["fingerprint"] == streams[1]["fingerprint"]


def test_zero_cap_fallback_removes_executable_delegation(cfg):
    from copy import deepcopy

    from ddflow.services.dispatch.actions import contract

    rows = _rows(cfg)
    requires_agent_action = "agent_action" in rows[0]
    assert requires_agent_action
    before = deepcopy(rows)
    cfg.dispatch.actions_max = 0
    fallback = contract(cfg, rows, controller="controller")["actions"][0]

    assert fallback["verb"] == "recover"
    assert fallback["mode"] == "ask"
    assert "agent_action" not in fallback
    assert fallback["next_call"] == before[0]["next_call"]
    assert fallback["question"].startswith("Recover STALL manually:")
    assert rows == before


def test_legacy_steering_obeys_off_modes_and_action_budget(repo, monkeypatch):
    from ddflow.api import dispatch as dispatch_api
    from ddflow.config import Config
    from ddflow.services.dispatch.actions import Rest, contract
    from ddflow.services.dispatch.plan import Move

    rest = Rest(
        moves=[
            Move("YIELD", "lane-a", "park"),
            Move("NUDGE", "lane-b", "wait"),
        ],
        lanes={
            "lane-a": {"item": "PARKME", "owner": "controller"},
            "lane-b": {"item": "WAITME", "owner": "controller"},
        },
    )
    legacy_rows = [
        {"verb": "YIELD", "lane": "lane-a", "item": "PARKME"},
        {"verb": "NUDGE", "lane": "lane-b", "item": "WAITME"},
    ]

    def projected(actions):
        monkeypatch.setattr(
            dispatch_api, "_stream", lambda _read: {"actions": actions, "peers": []}
        )
        read = SimpleNamespace(
            log=EventLog(repo, "controller"),
            cfg=Config.load(repo),
            repo=repo,
            mode="plan",
            briefs=False,
            rows=[],
            move_rows=[dict(row) for row in legacy_rows],
            events=[],
            free=0,
            parallel=SimpleNamespace(limit=4),
            lane_plan={"chains": []},
            monitor_dirty=False,
        )
        return dispatch_api._dispatch_result(read, since="")

    for verb in ("park", "wait"):
        code, out, err = run_cli(repo, "config", f"dispatch.act.{verb}", "off")
        assert code == 0, out + err
    blocked = projected(
        contract(Config.load(repo), [], rest=rest, controller="controller")["actions"]
    )
    assert blocked.data["moves"] == []
    assert "YIELD" not in blocked.data["text"]
    assert "NUDGE" not in blocked.data["text"]

    for key, value in (("park", "auto"), ("wait", "auto"), ("actions_max", "1")):
        option = f"dispatch.{key if key == 'actions_max' else 'act.' + key}"
        code, out, err = run_cli(repo, "config", option, value)
        assert code == 0, out + err
    bounded = projected(
        contract(Config.load(repo), [], rest=rest, controller="controller")["actions"]
    )
    assert [a["verb"] for a in bounded.data["actions"]] == ["park"]
    assert [move["verb"] for move in bounded.data["moves"]] == ["YIELD"]
    assert "YIELD lane-a" in bounded.data["text"]
    assert "NUDGE" not in bounded.data["text"]


@pytest.mark.parametrize("mode, owner", [("auto", "controller"), ("ask", "operator")])
def test_dispatch_legacy_nudge_requires_an_automatic_wait(repo, monkeypatch, mode, owner):
    from ddflow.api import dispatch as api
    from ddflow.api import dispatch_projection

    assert run_cli(repo, "init")[0] == 0
    assert run_cli(repo, "config", "dispatch.act.wait", mode)[0] == 0
    monkeypatch.setattr(
        api.PLAN, "steer", lambda _moves: [Move("NUDGE", "owned-lane", "lane is stationary")]
    )
    monkeypatch.setattr(
        dispatch_projection,
        "_owners",
        lambda _read: ({"owned-lane": "controller"}, {"owned-lane": "ACTIVE"}, {}),
    )

    result = dispatch(repo, agent="controller", mode="plan", briefs=False)

    assert result.exit == 0, result.reason
    (action,) = result.data["actions"]
    assert (action["verb"], action["lane"], action["mode"], action["owner"]) == (
        "wait",
        "owned-lane",
        mode,
        owner,
    )
    assert action["next_call"]["mcp"]["tool"] == "ddflow_dispatch"
    assert [move["verb"] for move in result.data["moves"]] == (["NUDGE"] if mode == "auto" else [])
    assert ("steer NUDGE owned-lane" in result.data["text"]) == (mode == "auto")


def test_off_before_cap_does_not_starve_ready_work(log):
    from test_orchestrator_monitor import _task

    log.append("phase.added", "P1", {"title": "phase"})
    _task(log, "MERGE", parent="P1", priority=70)
    log.append("worktree.merged", "MERGE", {"sha": "a1b2c3d4e5f67890abcdef12"})
    log.append("task.added", "READY", {"parent": "P1", "priority": 5, "globs": ["ready/*"]})
    code, out, err = run_cli(log.root, "config", "dispatch.actions_max", "1")
    assert code == 0, out + err
    code, out, err = run_cli(log.root, "config", "dispatch.act.complete", "off")
    assert code == 0, out + err

    result = dispatch(log.root, agent="controller", briefs=False)

    assert [a["verb"] for a in result.data["actions"]] == ["refill"]
    assert result.data["actions"][0]["item"] == "READY"
    assert result.data["actions_total"] == 2
    assert result.data["actions_omitted"] == 1


def _one_slot_capacity():
    from ddflow.adapters.optimizer import Slots

    return (Slots(flight=1, tree=1, ordinary_flight=1, ordinary_tree=1), frozenset(), {})


def test_disabled_recovery_does_not_consume_slot_before_refill(cfg):
    from ddflow.api.dispatch import _admit_rows, _admitted_start_items
    from ddflow.services.dispatch.actions import contract

    cfg.dispatch.act = {**cfg.dispatch.act, "recover": "off"}
    rows = _admit_rows(
        cfg,
        [Act("recover", "STALL"), Act("fill", "READY")],
        owner="controller",
        now=100.0,
        capacity=_one_slot_capacity(),
        state=SimpleNamespace(items={}),
    )
    assert [row["item"] for row in rows if row["verb"] != "recover"] == ["READY"]
    assert next(row for row in rows if row["item"] == "READY")["state"] == "actionable"
    assert _admitted_start_items(rows) == {"READY"}
    kept = contract(cfg, rows, controller="controller")["actions"]
    assert [(row["verb"], row["item"]) for row in kept] == [("refill", "READY")]
    assert contract(cfg, rows, controller="controller")["actions_omitted"] == 1


def test_auto_resume_off_preserves_smaller_independent_refill_slot(cfg):
    from ddflow.api.dispatch import _admit_rows, _admitted_start_items
    from ddflow.services.dispatch.actions import contract

    cfg.lanes.auto_resume = "off"
    rows = _admit_rows(
        cfg,
        [Act("resume", "PAUSED"), Act("fill", "READY")],
        owner="controller",
        now=100.0,
        remaining={"PAUSED": 1},
        capacity=_one_slot_capacity(),
        state=SimpleNamespace(items={}),
    )
    assert [row["item"] for row in rows if row["verb"] != "resume"] == ["READY"]
    assert next(row for row in rows if row["item"] == "READY")["state"] == "actionable"
    assert _admitted_start_items(rows) == {"READY"}
    kept = contract(cfg, rows, controller="controller")["actions"]
    assert [(row["verb"], row["item"]) for row in kept] == [("refill", "READY")]
    assert contract(cfg, rows, controller="controller")["actions_omitted"] == 1


def test_starts_follow_final_refill_cap_and_off_mode(repo, monkeypatch):
    from test_orchestrator_monitor import _init_repo

    from ddflow.services.dispatch.nudge import _plan_text
    from ddflow.services.dispatch.plan import Start as LaunchStart
    from ddflow.services.dispatch.plan import fill as launch_fill

    _init_repo(repo)
    for item in ("R1", "R2"):
        assert run_cli(repo, "task", "add", item, "--title", item)[0] == 0
    real_fill = launch_fill

    def both_starts(*args, **kwargs):
        starts, world = real_fill(*args, **kwargs)
        existing = {start.item for start in starts}
        extra = [LaunchStart(item, "controller") for item in ("R1", "R2") if item not in existing]
        return [*list(starts), *extra], world

    monkeypatch.setattr("ddflow.api.dispatch.PLAN.fill", both_starts)
    code, out, err = run_cli(repo, "config", "dispatch.actions_max", "1")
    assert code == 0, out + err
    result = dispatch(repo, agent="controller", briefs=False)
    refilled = {a["item"] for a in result.data["actions"] if a["verb"] == "refill"}
    assert len(refilled) == 1
    assert [row["item"] for row in result.data["starts"]] == list(refilled)
    assert not ({"R1", "R2"} - refilled) & set(_plan_text(result.data, 4, 5).split())

    code, out, err = run_cli(repo, "config", "dispatch.act.refill", "off")
    assert code == 0, out + err
    disabled = dispatch(repo, agent="controller", briefs=False)
    assert disabled.data["starts"] == []
    assert not any(a["verb"] == "refill" for a in disabled.data["actions"])
    assert "R1" not in _plan_text(disabled.data, 4, 5)
    assert "R2" not in _plan_text(disabled.data, 4, 5)


@pytest.mark.parametrize("verb", ["recover", "complete", "resume", "verify", "refill"])
def test_ask_mode_monitor_work_belongs_to_operator(cfg, verb):
    from ddflow.services.dispatch.actions import contract

    cfg.dispatch.act = {**cfg.dispatch.act, verb: "ask"}
    source_verb = "fill" if verb == "refill" else verb
    row = action_row(cfg, Act(source_verb, "ITEM", "test"), owner="controller", now=100)
    expected_call = row["next_call"]
    action = contract(cfg, [row], controller="controller")["actions"][0]
    assert action["item"] == "ITEM"
    assert action["mode"] == "ask"
    assert action["owner"] == "operator"
    assert action["next_call"] == expected_call


def test_launch_budget_downgrade_removes_delegated_launch(cfg):
    from ddflow.services.dispatch.actions import _launch_budget_row

    original = {
        "verb": "refill",
        "state": "actionable",
        "mode": "auto",
        "attempt_budget": 4,
        "agent_action": {"instruction": "launch READY"},
        "next_call": {"cli": "ddflow claim READY"},
    }
    result = _launch_budget_row(original, 0)
    assert result["mode"] == "ask"
    assert result["state"] == "waiting_operator"
    assert result["owner"] == "operator"
    assert result["attempt_budget"] == 0
    assert result["next_call"] == original["next_call"]
    assert "agent_action" not in result
    assert "agent_action" in original
    assert original["attempt_budget"] == 4


def test_approve_off_never_validates_or_emits_malformed_approval(cfg, monkeypatch):
    from ddflow.services.dispatch.actions import contract

    cfg.dispatch.act = {**cfg.dispatch.act, "approve-relay": "off"}
    monkeypatch.setattr(
        "ddflow.services.dispatch.actions._approval_identity",
        lambda _value: (_ for _ in ()).throw(AssertionError("off row entered identity validation")),
    )
    row = {
        "verb": "question",
        "item": "PENDING",
        "approval": {"id": "incomplete-approval"},
        "agent_action": {"instruction": "emitted even if off"},
    }
    out = contract(cfg, [row], controller="controller")
    assert len(out["actions"]) == 1
    blocked = out["actions"][0]
    assert blocked["verb"] == "approve-relay"
    assert blocked["mode"] == "off"
    assert blocked["state"] == "operator_unavailable"
    assert blocked["blocker"]["kind"] == "approval_identity"
    assert blocked["next_call"]["cli"].startswith("ddflow digest ")
    assert blocked["next_call"]["mcp"]["tool"] == "ddflow_digest"
    assert "agent_action" not in blocked


def test_approval_relay_identity_distinguishes_renewals_and_queue_kinds(cfg):
    from ddflow.services.dispatch.actions import mechanical_action

    first = {"id": "A1", "digest": "D1", "expires_at": "E1"}
    renewed = {"id": "A2", "digest": "D2", "expires_at": "E2"}
    actions = [
        mechanical_action(cfg, "approve-relay", item="ITEM", lane="lane", approval=first),
        mechanical_action(cfg, "approve-relay", item="ITEM", lane="lane", approval=renewed),
        mechanical_action(
            cfg, "approve-relay", item="ITEM", lane="lane", approval=first, queue_kind="gate_skip"
        ),
    ]
    assert len({action["id"] for action in actions}) == 3
    assert (
        actions[0]["id"]
        == mechanical_action(cfg, "approve-relay", item="ITEM", lane="lane", approval=first)["id"]
    )


def test_blocked_cursor_keeps_action_accounting_consistent():
    from ddflow.api.dispatch_reservation import _apply_blocked_cursor

    stream = {"fingerprint": "f" * 24, "actions_total": 3, "actions_omitted": 2}
    _apply_blocked_cursor(stream, stream["fingerprint"])

    assert stream["unchanged"] is True
    assert stream["actions"] == []
    assert stream["actions_omitted"] == stream["actions_total"] == 3


def test_passive_recovery_and_wait_rows_share_cap(cfg):
    from ddflow.services.dispatch.actions import Rest, contract, mechanical_action

    cfg.dispatch.actions_max = 2
    blocked = mechanical_action(cfg, "recover", item="BLOCKED", controller="controller")
    blocked["state"] = "blocked"
    out = contract(
        cfg,
        [blocked],
        rest=Rest(
            moves=[Move("NUDGE", "lane-a", "stationary"), Move("NUDGE", "lane-b", "stationary")],
            lanes={
                "lane-a": {"item": "A", "owner": "controller"},
                "lane-b": {"item": "B", "owner": "controller"},
            },
            owners={"lane-a": "controller", "lane-b": "controller"},
        ),
        controller="controller",
    )
    assert len(out["actions"]) == 2
    assert [a["verb"] for a in out["actions"]] == ["recover", "wait"]
    assert out["actions_omitted"] == 1


def test_second_operator_unavailable_lanes_stay_visible_inside_cap(cfg):
    from ddflow.services.dispatch.actions import contract, mechanical_action

    cfg.dispatch.actions_max = 8
    rows = [
        mechanical_action(cfg, "recover", item="A", lane="lane-a", controller="controller"),
        mechanical_action(cfg, "resume", item="B", lane="lane-b", controller="controller"),
    ]
    for row in rows:
        row["state"] = "operator_unavailable"
    out = contract(cfg, rows, controller="controller")
    assert [row["item"] for row in out["actions"]] == ["A", "B"]
    assert out["actions_omitted"] == 0


def test_launch_allowance_uses_actual_recent_launch_history(repo):
    from test_orchestrator_monitor import _init_repo

    _init_repo(repo)
    assert run_cli(repo, "task", "add", "SPENT", "--title", "spent")[0] == 0
    assert run_cli(repo, "task", "add", "READY", "--title", "ready")[0] == 0
    code, out, err = run_cli(repo, "claim", "SPENT", agent="another-lane")
    assert code == 0, out + err
    code, out, err = run_cli(repo, "config", "dispatch.launches_per_h", "1")
    assert code == 0, out + err

    result = dispatch(repo, agent="controller", briefs=False)

    assert result.data["caps"]["launches_per_h"] == 1
    assert result.data["caps"]["launches_remaining"] == 0
    assert not any(a["verb"] == "refill" and a["mode"] == "auto" for a in result.data["actions"])
    blocked = [a for a in result.data["actions"] if a["verb"] == "refill"]
    assert len(blocked) == 1
    assert blocked[0]["mode"] == "ask"
    assert blocked[0]["state"] == "waiting_operator"
    assert blocked[0]["owner"] == "operator"
    assert blocked[0]["blocker"]["kind"] == "launch_budget"
    assert blocked[0]["attempt_budget"] == 0


def test_launch_allowance_charges_old_acquisition_once_inside_window(cfg):
    from datetime import UTC, datetime

    from ddflow.core.events import Event
    from ddflow.services.orchestrator import remaining_launches

    old = 1_000.0
    cfg.dispatch.launches_per_h = 1
    events = [
        Event(
            kind="lease.acquired",
            subject="WORK",
            agent="lane",
            ts=datetime.fromtimestamp(old, UTC).isoformat(),
            data={"item": "WORK", "instance": "lane", "claim": "old"},
        )
    ]

    # Each call derives allowance afresh from events and its independently supplied clock.
    # An out-of-window claim costs none and cannot leave suppression state across polls.
    assert remaining_launches(events, cfg, old + 3601) == 1
    assert remaining_launches(events, cfg, old + 1800) == 0
    assert remaining_launches(events, cfg, old + 3601) == 1


@pytest.mark.parametrize(
    "paused, release, verb, remaining",
    [
        (False, {"holder": "worker"}, "fill", 0),
        ("item", {"holder": "worker"}, "resume", 1),
        ("lane", {"holder": "worker"}, "fill", 1),
        (False, {"holder": "worker", "transfer": True}, "recover", 1),
        (False, {"holder": "other", "event": "another-claim"}, "recover", 1),
    ],
    ids=["refill", "item-resume", "lane-parked", "transfer", "stale-release"],
)
def test_launch_allowance_recounts_fresh_refill_after_release(
    cfg, paused, release, verb, remaining
):
    from datetime import UTC, datetime

    from ddflow.core.events import Event
    from ddflow.core.model import fold
    from ddflow.services.orchestrator import monitor, remaining_launches

    now = 10_000
    earlier = now - 7200
    cfg.dispatch.launches_per_h = 1

    def event(kind, at, data=None):
        return Event(
            kind=kind,
            subject="WORK",
            agent="worker",
            ts=datetime.fromtimestamp(at, UTC).isoformat(),
            data=data or {},
        )

    events = [
        event("task.added", earlier, {"title": "Work"}),
        event("lease.acquired", earlier, {"holder": "worker", "at": earlier, "ttl_s": 1800}),
        event("item.started", earlier + 1),
    ]
    if paused:
        events.append(
            event(
                "lane.parked" if paused == "lane" else "item.paused",
                earlier + 80,
                {"worktree": ".ddflow/worktrees/WORK", "uncommitted": 0, "note": "resume later"},
            )
        )
    events.append(event("lease.released", earlier + 90, release))
    assert [(action.verb, action.item) for action in monitor(cfg, fold(events), now=now)] == [
        (verb, "WORK")
    ]
    assert remaining_launches(events, cfg, now) == 1

    events.append(
        event("lease.acquired", now - 1, {"holder": "next", "at": now - 1, "ttl_s": 1800})
    )
    assert remaining_launches(events, cfg, now) == remaining


def test_incomplete_approval_keeps_independent_dispatch_refill(repo):
    from datetime import UTC, datetime, timedelta

    assert run_cli(repo, "init")[0] == 0
    for item in ("WAITING", "READY"):
        assert run_cli(repo, "task", "add", item, "--title", item)[0] == 0
    EventLog(repo, "importer").append(
        "ask.requested",
        "Q-incomplete",
        {
            "subject": "WAITING",
            "type": "approval",
            "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            "text": "Imported without a digest",
        },
    )

    view = dispatch(repo, agent="controller", briefs=False)

    assert view.exit == 0
    assert [
        (row["item"], row["mode"]) for row in view.data["actions"] if row["verb"] == "refill"
    ] == [("READY", "auto")]
    (blocked,) = [row for row in view.data["actions"] if row["item"] == "WAITING"]
    assert blocked["state"] == "operator_unavailable" and blocked["owner"] == "operator"
    assert blocked["blocker"]["kind"] == "approval_identity"
    assert blocked["attempt_budget"] == 0
    assert "approval" not in blocked and "agent_action" not in blocked
    assert blocked["next_call"]["cli"].startswith("ddflow digest ")
    assert blocked["next_call"]["mcp"]["tool"] == "ddflow_digest"


@pytest.mark.parametrize("ts", ["1970-01-01T00:16:40+00:00", "1970-01-01T00:16:40.5+00:00"])
def test_launch_allowance_counts_claims_after_the_poll_clock_sample(cfg, ts):
    from ddflow.core.events import Event
    from ddflow.services.orchestrator import remaining_launches

    cfg.dispatch.launches_per_h = 1
    event = Event(kind="lease.acquired", subject="CLAIMED", ts=ts)

    assert remaining_launches([], cfg, now=1000) == 1
    assert remaining_launches([event], cfg, now=1000) == 0


def test_stop_off_omits_action_but_keeps_hard_refusal(repo):
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "config", "dispatch.act.stop", "off")
    assert code == 0, out + err
    stop = repo / ".ddflow" / "local" / "dispatch.stop"
    stop.parent.mkdir(parents=True, exist_ok=True)
    stop.write_text("operator stopped", encoding="utf-8")

    result = dispatch(repo, agent="controller", briefs=False)

    assert result.exit == 3
    assert result.data["state"] == "killed"
    assert result.data["actions"] == []
    assert result.data["actions_omitted"] == 1
    assert "dispatch.stop" in result.reason


def test_ask_mode_refill_never_becomes_an_automatic_nudge_start(repo):
    from ddflow.services.dispatch.nudge import _compact_hint, _plan_text, decide

    run_cli(repo, "task", "add", "READY", "--title", "ready")
    code, out, err = run_cli(repo, "config", "dispatch.act.refill", "ask")
    assert code == 0, out + err
    result = dispatch(repo, agent="controller", briefs=False)
    action = next(a for a in result.data["actions"] if a["verb"] == "refill")
    assert action["mode"] == "ask"

    text = _plan_text(result.data, result.data["free"], 5)
    hint, _state = decide(result.data, {}, 100.0)

    assert text.startswith("question READY")
    assert "owner operator" in text
    assert "start no-worktree:" not in text
    assert "start:" not in text
    assert action["next_call"]["cli"] in text
    assert "start no-worktree:" not in hint
    assert "start:" not in hint
    assert "ddflow claim READY" in hint
    large_auto = {
        "verb": "recover",
        "item": "OTHER",
        "next_call": {"cli": "ddflow recover " + "X" * 500},
    }
    compact = _compact_hint([large_auto, action], 400)
    assert compact.startswith("question READY")
    assert "owner=operator; mode=ask" in compact
    assert action["next_call"]["cli"] in compact
    assert len(compact) <= 400
    assert "X" * 500 not in compact


def test_adoptable_yield_stays_advisory_without_park_execution(cfg):
    from ddflow.api.dispatch_projection import _allowed_resume_moves
    from ddflow.services.dispatch.actions import Rest, contract
    from ddflow.services.dispatch.plan import Move

    move = Move("YIELD", "adoptable-lane", "over the parallel limit")
    nudge = Move("NUDGE", "waiting-lane", "stalled work")
    owners = {move.lane: "adoptable:unowned", nudge.lane: "adoptable:unowned"}
    out = contract(
        cfg,
        [],
        rest=Rest(
            moves=[move, nudge],
            lanes={move.lane: {"item": "SHARED"}, nudge.lane: {"item": "WAITING"}},
            owners=owners,
        ),
        controller="controller",
    )

    assert not [action for action in out["actions"] if action["verb"] == "park"]
    assert out["peers"] == []
    assert _allowed_resume_moves([vars(move), vars(nudge)], out["actions"]) == [
        vars(move),
        vars(nudge),
    ]


def test_wait_off_preserves_visible_bounded_idle_stream(repo):
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "config", "dispatch.act.wait", "off")
    assert code == 0, out + err

    result = dispatch(repo, agent="controller", briefs=False)

    assert len(result.data["actions"]) == 1
    action = result.data["actions"][0]
    assert action["verb"] == "wait" and action["mode"] == "off"
    assert action["why"] and action["next_call"]
    assert result.data["state"] == "waiting"


def test_idle_zero_action_budget_emits_no_automatic_wait(repo):
    code, out, err = run_cli(repo, "config", "dispatch.actions_max", "0")
    assert code == 0, out + err

    result = dispatch(repo, agent="controller", briefs=False)

    assert result.data["actions"] == []
    assert result.data["state"] == "waiting"
