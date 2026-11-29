"""AD-tick-contract: the bounded, idempotent ``dispatch@2`` control-session stream.

These tests first run against the pre-contract tree: it has ``dispatch_action@1`` monitor
rows, but no versioned envelope, steering/park rows, cursor, pause/kill semantics or
fingerprint-collapsed ``dispatch.acted`` audit event.
"""

from __future__ import annotations

import json
import os
import shlex
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from conftest import run_cli
from test_orchestrator_monitor import _state

from ddflow.api.dispatch import dispatch
from ddflow.core.events import Event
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
    refill = next(a for a in stream["actions"] if a["verb"] == "refill")
    assert refill["lane"] == "template-neutral"
    assert refill["send"]["bounded"] is True
    assert refill["send"]["text"].startswith("<ddflow-record ")
    assert "implement READY" in refill["send"]["text"]
    assert stream["next_in_s"] == 270


def test_cap_off_zero_and_per_lane_circuit_are_explicit(log, cfg):
    cfg.dispatch.actions_max = 2
    cfg.dispatch.act = {**cfg.dispatch.act, "complete": "off", "resume": "ask"}

    from ddflow.services.dispatch.actions import contract

    out = contract(cfg, _rows(cfg), controller="controller", repo=log.root)

    assert len(out["actions"]) == 2  # recover + ask resume; complete=off, refill over cap
    assert out["actions_omitted"] == 2
    assert [a["mode"] for a in out["actions"]] == ["auto", "ask"]
    cfg.dispatch.actions_max = 0
    zero = contract(cfg, _rows(cfg), controller="controller", repo=log.root)
    assert [a["verb"] for a in zero["actions"]] == ["recover"]
    assert zero["actions"][0]["mode"] == "ask"
    assert zero["actions"][0]["state"] == "operator_unavailable"
    assert "ddflow claim STALL" in zero["actions"][0]["question"]
    assert zero["state"] == "blocked"


def test_zero_cap_fallback_removes_executable_delegation(cfg):
    from ddflow.services.dispatch.actions import contract

    original = _rows(cfg)[0]
    assert "agent_action" in original, "the real action_row must carry delegation for this probe"
    before = dict(original)
    cfg.dispatch.actions_max = 0
    fallback = contract(cfg, _rows(cfg), controller="controller")["actions"][0]

    assert fallback["verb"] == "recover"
    assert fallback["mode"] == "ask"
    assert "agent_action" not in fallback
    assert fallback["next_call"] == before["next_call"]
    assert fallback["question"].startswith("Recover STALL manually:")
    assert original == before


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
        "agent_action": {"instruction": "launch READY"},
        "next_call": {"cli": "ddflow claim READY"},
    }
    result = _launch_budget_row(original, 0)
    assert result["mode"] == "ask"
    assert result["state"] == "waiting_operator"
    assert result["owner"] == "operator"
    assert "agent_action" not in result
    assert "agent_action" in original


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
    assert all(a["verb"] != "approve-relay" for a in out["actions"])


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
    from ddflow.services.dispatch.nudge import _plan_text, decide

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


def test_wait_off_produces_a_bounded_empty_idle_stream(repo):
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "config", "dispatch.act.wait", "off")
    assert code == 0, out + err

    result = dispatch(repo, agent="controller", briefs=False)

    assert result.data["actions"] == []
    assert result.data["state"] == "waiting"


def test_idle_zero_action_budget_emits_no_automatic_wait(repo):
    code, out, err = run_cli(repo, "config", "dispatch.actions_max", "0")
    assert code == 0, out + err

    result = dispatch(repo, agent="controller", briefs=False)

    assert result.data["actions"] == []
    assert result.data["state"] == "waiting"


def test_since_is_a_read_only_unchanged_cursor_and_tick_writes_once(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    first = dispatch(repo, agent="controller", mode="tick", briefs=False)
    assert first.exit == 0, first.reason
    assert first.data["schema"] == "dispatch@2"

    again = dispatch(repo, agent="controller", mode="tick", briefs=False)
    assert [a["id"] for a in again.data["actions"]] == [a["id"] for a in first.data["actions"]]
    cursor = dispatch(
        repo,
        agent="controller",
        briefs=False,
        since=first.data["fingerprint"],
    )
    assert cursor.data["unchanged"] is True
    assert cursor.data["actions"] == []
    assert cursor.data["fingerprint"] == first.data["fingerprint"]
    acted = [e for e in EventLog(repo).read_all() if e.kind == "dispatch.acted"]
    assert len(acted) == 1
    assert acted[0].data["fingerprint"] == first.data["fingerprint"]
    assert acted[0].data["actions"] == len(first.data["actions"])


def test_marker_reservation_and_finalization_are_serialized(repo, monkeypatch):
    from pathlib import Path

    from ddflow.api import dispatch as api

    log = EventLog(repo, "controller")
    pending, done = api._tick_paths(repo, "f" * 24)
    stream = {"fingerprint": "f" * 24, "tick_id": "tick:" + "f" * 24}
    original_tx = log.transaction
    original_write = api.FS.atomic_write
    original_unlink = Path.unlink
    held = [0]
    unlinked = []

    @contextmanager
    def observed_tx():
        with original_tx():
            held[0] += 1
            try:
                yield log
            finally:
                held[0] -= 1

    def guarded_write(path, text, **kwargs):
        if Path(path) in {pending, done}:
            assert held[0], f"marker write escaped append lock: {path.name}"
        return original_write(path, text, **kwargs)

    def guarded_unlink(path, *args, **kwargs):
        if Path(path) in {pending, done}:
            assert held[0], f"marker unlink escaped append lock: {path.name}"
            unlinked.append(Path(path))
        return original_unlink(path, *args, **kwargs)

    monkeypatch.setattr(log, "transaction", observed_tx)
    monkeypatch.setattr(api.FS, "atomic_write", guarded_write)
    monkeypatch.setattr(Path, "unlink", guarded_unlink)

    assert api._begin_tick(log, stream) == "reserve"
    assert pending.exists() and not done.exists()
    with log.transaction():
        log.append(
            "dispatch.acted",
            "dispatch",
            {
                "fingerprint": stream["fingerprint"],
                "tick_id": stream["tick_id"],
                "controller": "controller",
                "state": "work",
                "actions": 0,
            },
        )
    assert api._complete_marker(log, stream, done, pending) is True
    assert done.exists() and not pending.exists()
    assert unlinked == [pending]
    assert held[0] == 0


def test_pending_marker_uses_bounded_nofollow_port(repo, monkeypatch):
    from ddflow.api import dispatch as api

    pending, _done = api._tick_paths(repo, "e" * 24)
    pending.parent.mkdir(parents=True, exist_ok=True)
    actual = api.FS.read_regular_file_nofollow
    calls = []

    def capped(path, *, limit=None):
        calls.append(limit)
        return actual(path, limit=limit)

    monkeypatch.setattr(api.FS, "read_regular_file_nofollow", capped)
    pending.write_bytes(b"{}" + b"x" * api._PENDING_MAX_BYTES)
    assert api._pending_document(pending) == (None, None)
    assert calls == [api._PENDING_MAX_BYTES + 1]

    pending.write_text('{"reservation_id":"resident"}', encoding="utf-8")
    document, version = api._pending_document(pending)
    assert document == {"reservation_id": "resident"}
    assert version == api.DG.content_digest(pending.read_bytes())


@pytest.mark.parametrize("audit", [None, {"id": "not-a-real-event"}])
def test_forged_done_marker_needs_authoritative_audit(repo, audit):
    from ddflow.api import dispatch as dispatch_api
    from ddflow.config import Config

    fingerprint = "c" * 24
    stream = {
        "fingerprint": fingerprint,
        "tick_id": f"tick:{fingerprint}",
        "state": "work",
        "actions": [],
    }
    log = EventLog(repo, "controller")
    _pending, done = dispatch_api._tick_paths(repo, fingerprint)
    done.parent.mkdir(parents=True, exist_ok=True)
    material = {
        "fingerprint": fingerprint,
        "tick_id": f"tick:{fingerprint}",
        "mark": dispatch_api._shard_mark(log),
    }
    if audit is not None:
        material["audit"] = audit
    done.write_text(json.dumps(material), encoding="utf-8")

    with log.transaction():
        assert dispatch_api._begin_tick_locked(log, stream) is None
    read = SimpleNamespace(repo=repo, log=log, me="controller", cfg=Config.load(repo))
    assert dispatch_api._audit_tick(read, stream) is False
    assert not [ev for ev in log.read_all() if ev.kind == "dispatch.acted"]


def test_audit_locator_repairs_legacy_done_and_bounds_warm_reuse(repo, monkeypatch):
    from ddflow.api import dispatch as dispatch_api
    from ddflow.infra.log import EventLog

    fingerprint = "e" * 24
    stream = {
        "fingerprint": fingerprint,
        "tick_id": f"tick:{fingerprint}",
        "state": "work",
        "actions": [],
    }
    log = EventLog(repo, "controller")
    log.append(
        "dispatch.acted",
        "dispatch",
        {
            "fingerprint": fingerprint,
            "tick_id": f"tick:{fingerprint}",
            "controller": "controller",
            "state": "work",
            "actions": 0,
        },
    )
    _pending, done = dispatch_api._tick_paths(repo, fingerprint)
    assert dispatch_api._complete_marker(log, stream, done) is True

    # A legacy marker with the current mark but no locator is reconstructed from
    # authoritative bytes, not accepted because its cache happens to match.
    done.write_text(
        json.dumps(
            {
                "fingerprint": fingerprint,
                "tick_id": f"tick:{fingerprint}",
                "mark": dispatch_api._shard_mark(log),
            }
        ),
        encoding="utf-8",
    )
    log.append("dispatch.paused", "dispatch", {"paused": False, "controller": "controller"})
    with log.transaction():
        assert dispatch_api._begin_tick_locked(log, stream) == "done"

    locator = json.loads(done.read_text(encoding="utf-8"))["audit"]
    assert {"id", "shard", "offset", "bytes", "digest"} <= locator.keys()
    assert locator["offset"] >= 0 and locator["bytes"] > 0
    log.append("dispatch.paused", "dispatch", {"paused": False, "controller": "controller"})

    def forbidden_history(*args, **kwargs):
        raise AssertionError("warm-done proof unexpectedly reparsed history")

    windows = []
    actual_tail = dispatch_api.read_range_nofollow

    def bounded_tail(path, start, window):
        windows.append(window)
        assert 0 < window <= locator["bytes"] + 1
        return actual_tail(path, start, window)

    with monkeypatch.context() as guard:
        for method in ("read_all", "_read_shard", "_read_delta"):
            guard.setattr(EventLog, method, forbidden_history)
        guard.setattr(dispatch_api, "read_range_nofollow", bounded_tail)
        with log.transaction():
            assert dispatch_api._begin_tick_locked(log, stream) == "done"
    assert windows
    audits = [ev for ev in log.read_all() if ev.kind == "dispatch.acted"]
    assert [ev.data["fingerprint"] for ev in audits] == [fingerprint]


def test_warm_done_marker_finalizes_inside_decision_transaction(repo, monkeypatch):
    from ddflow.api import dispatch as dispatch_api
    from ddflow.config import Config
    from ddflow.infra.log import EventLog

    run_cli(repo, "init")
    log = EventLog(repo, "controller")
    fingerprint = "a" * 24
    stream = {
        "fingerprint": fingerprint,
        "tick_id": f"tick:{fingerprint}",
        "state": "work",
        "actions": [],
    }
    _pending, done = dispatch_api._tick_paths(repo, fingerprint)
    log.append(
        "dispatch.acted",
        "dispatch",
        {
            "fingerprint": fingerprint,
            "tick_id": f"tick:{fingerprint}",
            "controller": "controller",
            "state": "work",
            "actions": 0,
        },
    )
    log.append("dispatch.paused", "dispatch", {"paused": False, "controller": "controller"})
    with log.transaction():
        dispatch_api._complete_marker(log, stream, done)

    real_decide = log.decide_then_append
    real_complete = dispatch_api._complete_marker
    outer_depth = [0]
    seen_depths = []

    @contextmanager
    def observed_decide(callback):
        with real_decide(callback) as decision:
            outer_depth[0] += 1
            try:
                yield decision
            finally:
                outer_depth[0] -= 1

    def checked_complete(log_, stream_, done_, pending_=None):
        seen_depths.append(outer_depth[0])
        assert outer_depth[0] > 0, "warm-done marker finalization escaped the decision lock"
        return real_complete(log_, stream_, done_, pending_)

    monkeypatch.setattr(log, "decide_then_append", observed_decide)
    monkeypatch.setattr(dispatch_api, "_complete_marker", checked_complete)
    read = SimpleNamespace(repo=repo, log=log, me="controller", cfg=Config.load(repo))
    assert dispatch_api._audit_tick(read, stream) is True
    assert seen_depths == [1]
    assert outer_depth[0] == 0
    audits = [ev for ev in log.read_all() if ev.kind == "dispatch.acted"]
    assert len(audits) == 1, "a warm done tick must reuse the audit, not append another"


def test_lost_done_marker_does_not_duplicate_durable_audit(repo):
    from ddflow.api.dispatch import _tick_paths

    first = dispatch(repo, agent="controller", mode="tick", briefs=False)
    assert first.exit == 0
    fingerprint = first.data["fingerprint"]
    _pending, done = _tick_paths(repo, fingerprint)
    done.unlink()
    assert not done.exists()

    second = dispatch(repo, agent="controller", mode="tick", briefs=False)

    assert second.exit == 0
    assert second.data["fingerprint"] == fingerprint
    assert done.exists()
    acted = [e for e in EventLog(repo).read_all() if e.kind == "dispatch.acted"]
    assert len(acted) == 1
    assert acted[0].data["fingerprint"] == fingerprint


def test_durable_audit_precedes_done_marker_finalization(repo, monkeypatch):
    from ddflow.api import dispatch as dispatch_api
    from ddflow.services.dispatch.actions import acted_fingerprints

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    original = dispatch_api._complete_marker

    def checked(log, stream, done, pending=None):
        fingerprint = stream["fingerprint"]
        assert fingerprint in acted_fingerprints(log.read_all()), (
            "done marker finalized before authoritative audit arrived"
        )
        return original(log, stream, done, pending)

    monkeypatch.setattr(dispatch_api, "_complete_marker", checked)
    result = dispatch(repo, agent="controller", mode="tick", briefs=False)
    assert result.exit == 0
    assert len([e for e in EventLog(repo).read_all() if e.kind == "dispatch.acted"]) == 1


def test_pause_cache_reads_only_appended_bytes_under_transaction(repo, monkeypatch):
    from ddflow.api import dispatch as dispatch_api
    from ddflow.infra.log import EventLog

    run_cli(repo, "init")
    log = EventLog(repo, "controller")
    for index in range(64):
        fingerprint = f"{index:024x}"
        log.append(
            "dispatch.acted",
            "dispatch",
            {
                "fingerprint": fingerprint,
                "tick_id": f"tick:{fingerprint}",
                "controller": "controller",
                "state": "work",
                "actions": 0,
            },
        )
    with log.transaction():
        dispatch_api._write_pause(repo, log, False, "controller")
    original_size = log.shard.stat().st_size
    windows = []
    real_tail = dispatch_api.TAIL.tail_bytes

    def bounded_tail(path, window):
        assert window < original_size, (
            f"read {window} bytes into existing history of {original_size}"
        )
        windows.append(window)
        return real_tail(path, window)

    def cannot_read_history(self, *args, **kwargs):
        raise AssertionError("whole-shard/history read inside the warm writer lock")

    def cached_pause():
        with monkeypatch.context() as guard:
            for method in ("read_all", "_read_shard", "_read_delta"):
                guard.setattr(EventLog, method, cannot_read_history)
            guard.setattr(dispatch_api.TAIL, "tail_bytes", bounded_tail)
            with log.transaction():
                return dispatch_api._pause_state(log)

    fingerprint = "d" * 24
    log.append(
        "dispatch.acted",
        "dispatch",
        {
            "fingerprint": fingerprint,
            "tick_id": f"tick:{fingerprint}",
            "controller": "controller",
            "state": "work",
            "actions": 0,
        },
    )
    assert cached_pause() is False, "unrelated appends preserve the cached false pause"
    first_append_end = log.shard.stat().st_size
    log.append("dispatch.paused", "dispatch", {"paused": True, "controller": "pauser"})
    assert cached_pause() is True
    final_append_end = log.shard.stat().st_size

    assert windows == [first_append_end - original_size + 1, final_append_end - original_size + 1]


def test_pending_unproved_reservation_returns_unavailable_not_success(repo, monkeypatch):
    from ddflow.api import dispatch as dispatch_api
    from ddflow.config import Config
    from ddflow.infra.log import EventLog

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    log = EventLog(repo, "controller")
    read = SimpleNamespace(repo=repo, log=log, me="controller", cfg=Config.load(repo))
    attempts = [0]

    def cannot_prere(_log, _stream):
        attempts[0] += 1

    monkeypatch.setattr(dispatch_api, "_begin_tick", cannot_prere)
    fingerprint = "d" * 24
    stream = {
        "fingerprint": fingerprint,
        "tick_id": f"tick:{fingerprint}",
        "state": "work",
        "actions": [],
    }

    result = dispatch_api._audit_tick(read, stream)

    assert result is False
    assert attempts[0] == 2
    assert not [ev for ev in log.read_all() if ev.kind == "dispatch.acted"]


def test_tick_attempts_are_independent_of_resume_hour_budget(repo, monkeypatch):
    from ddflow.api import dispatch as dispatch_api
    from ddflow.config import Config
    from ddflow.infra.log import EventLog

    run_cli(repo, "init")
    cfg = Config.load(repo)
    cfg.dispatch.resume_per_lane_h = 3
    cfg.dispatch.tick_attempts = 1
    log = EventLog(repo, "controller")
    read = SimpleNamespace(repo=repo, log=log, me="controller", cfg=cfg)
    attempts = []

    def cannot_reserve(_log, _stream):
        attempts.append(_stream["tick_id"])

    monkeypatch.setattr(dispatch_api, "_begin_tick", cannot_reserve)
    stream = {
        "fingerprint": "a" * 24,
        "tick_id": "tick:" + "a" * 24,
        "state": "work",
        "actions": [],
    }

    assert dispatch_api._audit_tick(read, stream) is False
    assert attempts == ["tick:" + "a" * 24]
    assert not [ev for ev in log.read_all() if ev.kind == "dispatch.acted"]


def test_tick_attempts_validation_rejects_unbounded_values():
    from ddflow.config_sections.dispatch import _tick_attempts

    assert all(_tick_attempts(value) == "" for value in (1, 2, 8))
    assert all(_tick_attempts(value) for value in (True, 1.5, 0, 9, "2"))


def test_cold_rebuild_cannot_resume_away_a_concurrent_pause(repo, monkeypatch):
    import threading

    from ddflow.api import dispatch as dispatch_api
    from ddflow.infra.log import EventLog

    run_cli(repo, "init")
    assert not (dispatch_api._index_dir(repo) / "ready.json").exists()
    log = EventLog(repo, "controller")
    real_mark = log.mark
    done = threading.Event()
    errors = []
    contended = [False]

    def pause():
        try:
            result = dispatch(repo, agent="pauser", pause=True, briefs=False)
            if result.exit != 0:
                errors.append(f"pause exit={result.exit}: {result!r}")
        except Exception as exc:
            errors.append(repr(exc))
        finally:
            done.set()

    writer = threading.Thread(target=pause, daemon=True)

    def contend_after_history(*args, **kwargs):
        if not contended[0]:
            contended[0] = True
            writer.start()
            # With an atomic rebuild the writer may be blocked here; without it the
            # pause event can land before this mark although the event snapshot was older.
            done.wait(timeout=1.0)
        return real_mark(*args, **kwargs)

    monkeypatch.setattr(log, "mark", contend_after_history)
    dispatch_api._rebuild_index(log)
    writer.join(timeout=5)
    assert not writer.is_alive(), f"pause writer did not finish: {errors}"
    assert errors == [], errors
    assert contended[0]

    def pause_events():
        return [ev for ev in EventLog(repo).read_all() if ev.kind == "dispatch.paused"]

    assert len(pause_events()) == 1, "fixture failed to install the concurrent pause"
    resumed = dispatch(repo, agent="controller", pause=False, briefs=False)
    assert resumed.exit == 0
    assert [ev.data.get("paused") for ev in pause_events()] == [True, False]


def test_tick_finalization_cannot_overwrite_a_later_pause(repo, monkeypatch):
    from ddflow.api import dispatch as dispatch_api

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    inserted = [False]
    original = dispatch_api._complete_marker

    def pause_before_final_marker(log, stream, done, pending=None):
        # Drive the second controller between the audit append and final pause-cache write.
        # Its real pause event must survive finalization, whether true concurrently or nested.
        if not inserted[0]:
            inserted[0] = True
            assert dispatch(repo, agent="pauser", pause=True, briefs=False).exit == 0
        return original(log, stream, done, pending)

    monkeypatch.setattr(dispatch_api, "_complete_marker", pause_before_final_marker)
    assert dispatch(repo, agent="controller", mode="tick", briefs=False).exit == 0

    resumed = dispatch(repo, agent="controller", pause=False, briefs=False)
    assert resumed.exit == 0
    values = [
        ev.data.get("paused") for ev in EventLog(repo).read_all() if ev.kind == "dispatch.paused"
    ]
    assert values == [True, False]


def test_markers_reject_larger_history_with_rewound_lamport(repo):
    from ddflow.api import dispatch as dispatch_api
    from ddflow.config import Config
    from ddflow.infra.log import EventLog

    fingerprint = "c" * 24
    stream = {
        "fingerprint": fingerprint,
        "tick_id": f"tick:{fingerprint}",
        "state": "work",
        "actions": [],
    }
    log = EventLog(repo, "controller")
    for item in (fingerprint, "b" * 24):
        log.append(
            "dispatch.acted",
            "dispatch",
            {
                "fingerprint": item,
                "tick_id": f"tick:{item}",
                "controller": "controller",
                "state": "work",
                "actions": 0,
            },
        )
    _pending, done = dispatch_api._tick_paths(repo, fingerprint)
    dispatch_api._complete_marker(log, stream, done)
    dispatch_api._write_pause(repo, log, False, "controller")

    before = json.loads(done.read_text(encoding="utf-8"))
    cached_pause = json.loads(
        (dispatch_api._index_dir(repo) / "paused.json").read_text(encoding="utf-8")
    )
    real_highs = [shard[2] for shard in before["mark"]]
    assert real_highs and all(0 < high == real_highs[0] for high in real_highs)
    assert [shard[2] for shard in cached_pause["mark"]] == real_highs
    original_size = log.shard.stat().st_size
    restored = json.loads(log.shard.read_text(encoding="utf-8").splitlines()[-1])
    restored["kind"] = "dispatch.paused"
    restored["lamport"] = max(0, real_highs[0] - 1)
    restored["data"] = {"paused": True, "controller": "controller", "note": "x" * 4096}
    log.shard.write_text(json.dumps(restored) + "\n", encoding="utf-8")
    assert log.shard.stat().st_size > original_size
    assert dispatch_api._append_only_forward(before["mark"], log) is False
    assert dispatch_api._append_only_forward(cached_pause["mark"], log) is False

    read = SimpleNamespace(repo=repo, log=log, me="controller", cfg=Config.load(repo))
    assert dispatch_api._audit_tick(read, stream) is False
    assert [ev for ev in log.read_all() if ev.kind == "dispatch.acted"] == []
    paused_path = dispatch_api._index_dir(repo) / "paused.json"
    assert json.loads(paused_path.read_text(encoding="utf-8"))["paused"] is True
    # Neither falsely acknowledge a completed tick nor replay work whose outcome is
    # unknown after a history restore. Unknown is explicit unavailability, with no audit.
    assert dispatch_api._audit_tick(read, stream) is False
    assert [ev for ev in log.read_all() if ev.kind == "dispatch.acted"] == []


def test_two_concurrent_ticks_collapse_to_one_acted_event(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")

    with ThreadPoolExecutor(max_workers=2) as pool:
        rows = list(
            pool.map(
                lambda _n: dispatch(repo, agent="controller", mode="tick", briefs=False),
                range(2),
            )
        )

    assert all(row.exit == 0 for row in rows)
    assert len({row.data["fingerprint"] for row in rows}) == 1
    assert len([e for e in EventLog(repo).read_all() if e.kind == "dispatch.acted"]) == 1


def test_warm_tick_and_pause_use_bounded_index_under_lock(repo, monkeypatch):
    from ddflow.api.dispatch import _index_dir

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    assert dispatch(repo, agent="controller", mode="tick", briefs=False).exit == 0
    assert (_index_dir(repo) / "ready.json").exists()

    depth = [0]
    entered = [0]
    original_tx = EventLog.transaction

    @contextmanager
    def observed_tx(self):
        with original_tx(self):
            entered[0] += 1
            depth[0] += 1
            try:
                yield self
            finally:
                depth[0] -= 1

    original_read = EventLog.read_all

    def no_history_scan(self, *args, **kwargs):
        assert not depth[0], "a full history read happened inside the log transaction"
        return original_read(self, *args, **kwargs)

    from ddflow.api import dispatch as dispatch_api

    calls = []
    original_audit = dispatch_api._audit_tick

    def observed_audit(read, stream):
        calls.append(stream["fingerprint"])
        return original_audit(read, stream)

    monkeypatch.setattr(EventLog, "transaction", observed_tx)
    monkeypatch.setattr(EventLog, "read_all", no_history_scan)
    monkeypatch.setattr(dispatch_api, "_audit_tick", observed_audit)
    assert dispatch(repo, agent="controller", pause=True, briefs=False).data["state"] == "paused"
    assert dispatch(repo, agent="controller", mode="tick", briefs=False).exit == 0
    resumed = dispatch(repo, agent="controller", pause=False, briefs=False)
    assert resumed.data["state"] == "work"
    assert entered[0] > 0
    assert len(calls) == 1


def test_foreign_live_pending_tick_is_never_stolen(repo, sleeper, monkeypatch):
    from dataclasses import asdict

    import ddflow.api.dispatch as api
    from ddflow.config import Config
    from ddflow.infra import fsio as FS
    from ddflow.services.dispatch.actions import ACTOR

    fingerprint = "b" * 24
    pending, done = api._tick_paths(repo, fingerprint)
    stream = {
        "fingerprint": fingerprint,
        "tick_id": f"tick:{fingerprint}",
        "unchanged": False,
        "state": "work",
        "actions": [
            {
                "verb": "refill",
                "mode": "auto",
                "state": "actionable",
                "lane": "controller",
                "item": "READY",
                "owner": "controller",
                "deadline_at": 1,
                "attempt_budget": 1,
                "next_call": {"cli": "ddflow claim READY"},
            }
        ],
        "actions_total": 1,
        "actions_omitted": 0,
        "peers": [],
        "actor": dict(ACTOR),
        "caps": {},
        "next_in_s": 270,
        "next_check_s": 270,
    }
    owner = sleeper("tick-reserver")
    FS.atomic_write(
        pending,
        json.dumps(
            {
                "fingerprint": fingerprint,
                "tick_id": stream["tick_id"],
                "reservation_id": "foreign-reserver-resume-incident",
                "reservation": asdict(owner),
            }
        ),
    )
    read = SimpleNamespace(
        log=EventLog(repo, "controller"),
        cfg=Config.load(repo),
        repo=repo,
        mode="tick",
        briefs=False,
        me="controller",
        rows=[],
        move_rows=[],
        lane_plan={"chains": []},
        events=EventLog(repo).read_all(),
        free=0,
        parallel=SimpleNamespace(limit=1),
        monitor_dirty=False,
    )
    monkeypatch.setattr(api, "_stream", lambda _read: dict(stream))
    blocked = api._dispatch_result(read, "")
    assert blocked.exit == 2
    assert blocked.data["state"] == "blocked"
    assert len(blocked.data["actions"]) == 1
    waiter = blocked.data["actions"][0]
    _assert_pending_wait(read, owner, blocked, waiter)
    assert pending.exists() and not done.exists()
    assert not [e for e in read.log.read_all() if e.kind == "dispatch.acted"]

    blocked_fingerprint = blocked.data["fingerprint"]
    assert blocked_fingerprint != stream["fingerprint"]
    assert blocked_fingerprint != ""

    os.kill(owner.pid, 9)
    time.sleep(0.3)
    finished = api._dispatch_result(read, blocked_fingerprint)
    assert finished.exit == 0
    assert finished.data["unchanged"] is False
    assert finished.data["fingerprint"] == stream["fingerprint"]
    assert any(a["item"] == "READY" for a in finished.data["actions"])
    assert len([e for e in read.log.read_all() if e.kind == "dispatch.acted"]) == 1


def _assert_pending_wait(read, owner, blocked, waiter):
    assert waiter["verb"] == "wait" and waiter["mode"] == "ask"
    assert waiter["state"] == "waiting_operator" and waiter["owner"] == "operator"
    assert waiter["attempt_budget"] == 1
    assert waiter["retry_after_s"] == read.cfg.dispatch.next_check_s
    assert blocked.data["actions_total"] == 2
    assert blocked.data["actions_omitted"] == 1
    assert waiter["evidence"][0]["reserver"]["pid"] == owner.pid
    assert waiter["next_call"]["mcp"]["tool"] == "ddflow_lanes"
    assert waiter["next_call"]["mcp"]["arguments"]["view"] == "owners"


def test_stale_cleanup_never_deletes_a_newer_reservation(repo, monkeypatch):
    from dataclasses import asdict

    import ddflow.api.dispatch as api
    from ddflow.infra import fsio as FS
    from ddflow.infra import procowner as PO

    fingerprint = "c" * 24
    pending, done = api._tick_paths(repo, fingerprint)
    stale = {
        "fingerprint": fingerprint,
        "tick_id": f"tick:{fingerprint}",
        "reservation_id": "old-reservation",
        "reservation": asdict(api._resident(EventLog(repo, "controller"))),
    }
    stale["reservation"]["pid"] += 10
    FS.atomic_write(pending, json.dumps(stale))
    monkeypatch.setattr(PO, "verdict", lambda _rec, _here: ("dead", "known-dead fixture"))
    stream = {"fingerprint": fingerprint, "tick_id": stale["tick_id"]}
    original_delete = api._delete_if_same

    def replaced_while_deleting(path, digest):
        destination = pending
        if path == destination:
            FS.atomic_write(
                destination,
                json.dumps({**stale, "reservation_id": "fresh-live-reservation"}),
            )
        return original_delete(path, digest)

    monkeypatch.setattr(api, "_delete_if_same", replaced_while_deleting)
    assert api._begin_tick(EventLog(repo, "controller"), stream) is None
    assert FS.read_json(pending)["reservation_id"] == "fresh-live-reservation"
    assert not done.exists()

    pending.unlink()
    log = EventLog(repo, "controller")
    log.append(
        "dispatch.acted",
        "dispatch",
        {
            "fingerprint": fingerprint,
            "tick_id": stream["tick_id"],
            "controller": "controller",
            "state": "work",
            "actions": 0,
        },
    )
    api._complete_marker(log, stream, done, pending)  # another actor already removed it
    assert done.exists()


def test_tick_fingerprint_cannot_escape_index_directory(repo):
    from ddflow.api.dispatch import _tick_paths

    with pytest.raises(ValueError, match="invalid dispatch fingerprint"):
        _tick_paths(repo, "../escape")


def test_append_forward_requires_lamport_not_just_bytes():
    from ddflow.api.dispatch import _append_only_forward

    log = SimpleNamespace(mark=lambda **_kwargs: SimpleNamespace(shards=[("worker.jsonl", 101, 8)]))
    before = [("worker.jsonl", 100, 9)]
    assert _append_only_forward(before, log) is False
    lag = SimpleNamespace(mark=lambda **_kwargs: SimpleNamespace(shards=[("worker.jsonl", 100, 8)]))
    assert _append_only_forward(before, lag) is False


def test_resume_after_lost_cache_update_is_reconciled_from_durable_log(repo):
    from ddflow.api.dispatch import _index_dir
    from ddflow.infra import fsio as FS

    assert dispatch(repo, agent="controller", pause=True, briefs=False).exit == 0
    marker_path = _index_dir(repo) / "paused.json"
    stale = FS.read_json(marker_path)
    assert dispatch(repo, agent="controller", pause=False, briefs=False).exit == 0
    # Restore only the earlier valid checkpoint, as if resume's cache update crashed.
    FS.atomic_write(marker_path, json.dumps(stale))

    result = dispatch(repo, agent="controller", pause=True, briefs=False)

    assert result.exit == 0
    assert [e.data["paused"] for e in EventLog(repo).read_all() if e.kind == "dispatch.paused"] == [
        True,
        False,
        True,
    ]
    assert FS.read_json(marker_path)["paused"] is True


@pytest.mark.parametrize("raw", ["null", "[]", '"string"'])
def test_malformed_done_marker_recovers_from_event_not_marker(repo, raw):
    from ddflow.api.dispatch import _begin_tick, _tick_paths
    from ddflow.infra import fsio as FS

    fingerprint = "a" * 24
    stream = {"fingerprint": fingerprint, "tick_id": f"tick:{fingerprint}", "state": "work"}
    log = EventLog(repo, "controller")
    log.append(
        "dispatch.acted",
        "dispatch",
        {
            "fingerprint": fingerprint,
            "tick_id": stream["tick_id"],
            "controller": "controller",
            "state": "work",
            "actions": 0,
        },
    )
    _pending, done = _tick_paths(repo, fingerprint)
    FS.atomic_write(done, raw)

    assert _begin_tick(log, stream) == "done"
    assert len([e for e in log.read_all() if e.kind == "dispatch.acted"]) == 1
    FS.atomic_write(done, json.dumps({"fingerprint": 42, "mark": 8}))
    assert _begin_tick(log, stream) is None


def test_cold_pause_and_resume_keep_log_order(repo, monkeypatch):
    import ddflow.api.dispatch as dispatch_api

    pause_started = threading.Event()
    resume_started = threading.Event()
    original_rebuild = dispatch_api._rebuild_index
    original_tx = EventLog.transaction

    def rebuilt_paused_index(log):
        if threading.current_thread().name == "pause":
            pause_started.set()
            assert resume_started.wait(10), "resume did not reach its locked recheck"
        return original_rebuild(log)

    def ordered_tx(self):
        if threading.current_thread().name == "resume":
            resume_started.set()
        return original_tx(self)

    monkeypatch.setattr(dispatch_api, "_rebuild_index", rebuilt_paused_index)
    monkeypatch.setattr(EventLog, "transaction", ordered_tx)
    outcomes = {}
    errors = {}

    def call(name, paused):
        try:
            outcomes[name] = dispatch(repo, agent="controller", pause=paused, briefs=False)
        except Exception as exc:
            errors[name] = repr(exc)

    first = threading.Thread(target=call, args=("pause", True), name="pause")
    second = threading.Thread(target=call, args=("resume", False), name="resume")
    first.start()
    assert pause_started.wait(10), "cold pause did not reach rebuilding"
    second.start()
    first.join(45)
    second.join(45)
    assert not first.is_alive() and not second.is_alive()
    assert not errors, errors
    assert all(outcome.exit == 0 for outcome in outcomes.values())
    assert dispatch(repo, agent="controller", pause=False, briefs=False).data["state"] != "paused"
    events = [e for e in EventLog(repo).read_all() if e.kind == "dispatch.paused"]
    assert [e.data["paused"] for e in events] == [True, False]


def test_pending_tick_marker_recovers_authoritatively(repo):
    from ddflow.api.dispatch import _audit_tick, _begin_tick, _tick_paths

    fingerprint = "a" * 24
    stream = {
        "fingerprint": fingerprint,
        "tick_id": f"tick:{fingerprint}",
        "state": "work",
        "actions": [],
    }
    from ddflow.config import Config

    read = SimpleNamespace(
        log=EventLog(repo, "controller"), cfg=Config.load(repo), repo=repo, me="controller"
    )
    assert _begin_tick(read.log, stream) == "reserve"
    pending, done = _tick_paths(repo, fingerprint)
    assert pending.exists() and not done.exists()

    _audit_tick(read, stream)

    assert not pending.exists() and done.exists()
    acted = [e for e in read.log.read_all() if e.kind == "dispatch.acted"]
    assert len(acted) == 1
    assert acted[0].data["fingerprint"] == fingerprint
    _audit_tick(read, stream)
    assert len([e for e in read.log.read_all() if e.kind == "dispatch.acted"]) == 1


def test_pause_drains_and_resume_reopens_without_native_session_assumption(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    paused = dispatch(repo, agent="controller", briefs=False, pause=True)
    assert paused.data["state"] == "paused"
    assert not [a for a in paused.data["actions"] if a["verb"] in {"refill", "resume"}]
    assert paused.data["starts"] == []
    assert paused.data["chains"]["chains"] == []
    assert not [m for m in paused.data["moves"] if m["verb"] == "RESUME"]
    assert "1. READY" not in paused.data["text"]
    assert paused.data["actions"][-1]["verb"] == "wait"
    assert paused.data["actor"] == {
        "kind": "control_session",
        "native_session_resume": "not_assumed",
        "daemon_scheduling": "not_assumed",
    }
    resumed = dispatch(repo, agent="controller", briefs=False, pause=False)
    assert resumed.data["state"] == "work"
    assert any(a["verb"] == "refill" for a in resumed.data["actions"])


def test_disabled_tick_retains_exact_pending_question(repo, monkeypatch):
    from test_orchestrator_monitor import _committed_paused_worktree, _request_paused_approval

    _committed_paused_worktree(repo)
    _request_paused_approval(repo)
    monkeypatch.setenv("DDFLOW_DISPATCH_ENABLED", "false")

    out = dispatch(repo, agent="controller", mode="tick", briefs=False)

    assert out.exit == 2
    assert out.data["state"] == "paused"
    assert out.data["starts"] == [] and out.data["chains"]["chains"] == []
    pending = [a for a in out.data["actions"] if a["verb"] == "approve-relay"]
    assert len(pending) == 1
    assert all(pending[0]["approval"][key] for key in ("id", "digest", "expires_at"))
    assert not any(a["verb"] in {"refill", "resume"} for a in out.data["actions"])


def test_pause_drains_all_legacy_projection_kinds(cfg):
    from ddflow.api.dispatch import _apply_drain, _render

    for recorded in (False, True):
        read = SimpleNamespace(
            rows=[{"item": "READY", "lane": "lane", "note": ""}],
            move_rows=[{"verb": "RESUME", "lane": "dead"}, {"verb": "NUDGE", "lane": "live"}],
            lane_plan={
                "chains": [{"id": "c1", "items": ["READY", "SUCCESSOR"], "after": ["SUCCESSOR"]}]
            },
            events=[Event(kind="dispatch.paused", subject="dispatch", data={"paused": recorded})]
            if recorded
            else [],
            cfg=cfg,
        )
        cfg.dispatch.enabled = recorded
        _apply_drain(read)
        text = _render(read.rows, read.move_rows, read.lane_plan["chains"], [])
        assert read.rows == []
        assert [move["verb"] for move in read.move_rows] == ["NUDGE"]
        assert read.lane_plan["chains"] == []
        assert "READY" not in text and "RESUME" not in text and "SUCCESSOR" not in text
        cfg.dispatch.enabled = True


def test_unrelated_appends_keep_dedupe_and_pause_index_bounded(repo, monkeypatch):
    run_cli(repo, "init")
    assert dispatch(repo, agent="controller", mode="tick", briefs=False).exit == 0
    log = EventLog(repo, "controller")
    depth = [0]
    original_tx = EventLog.transaction

    @contextmanager
    def observed_tx(self):
        with original_tx(self):
            depth[0] += 1
            try:
                yield self
            finally:
                depth[0] -= 1

    original_read = EventLog.read_all

    def guarded_read(self, *args, **kwargs):
        assert not depth[0], "unrelated appends forced full log reads inside the writer lock"
        return original_read(self, *args, **kwargs)

    monkeypatch.setattr(EventLog, "transaction", observed_tx)
    monkeypatch.setattr(EventLog, "read_all", guarded_read)
    for agent in ("controller", "other-controller"):
        EventLog(repo, agent).append("session.note", "worker", {"text": "unrelated heartbeat"})
    assert dispatch(repo, agent="controller", mode="tick", briefs=False).exit == 0
    assert len([e for e in log.read_all() if e.kind == "dispatch.acted"]) == 1
    marker = log.root / ".ddflow" / "local" / "dispatch-state-v1" / "paused.json"
    from ddflow.infra import fsio as FS

    assert FS.read_json(marker)["paused"] is False


def _steering_fixture(repo, monkeypatch, owner_kind, resume_mode):
    run_cli(repo, "init")
    run_cli(repo, "config", "dispatch.act.resume", resume_mode)
    monkeypatch.setattr(
        "ddflow.api.dispatch.OW.view",
        lambda *args, **kwargs: {
            "rows": [
                {
                    "lane": "own-lane",
                    "item": "PAUSED",
                    "class": owner_kind,
                    "session": "owner-session",
                    "epoch": 1,
                }
            ]
        },
    )
    monkeypatch.setattr(
        "ddflow.api.dispatch.PLAN.steer",
        lambda _view: [Move("RESUME", "own-lane", "stopped checkpoint")],
    )


def test_legacy_resume_off_cannot_leave_raw_move(repo, monkeypatch):
    _steering_fixture(repo, monkeypatch, "mine", "off")
    result = dispatch(repo, agent="controller", briefs=False)
    assert not any(a["verb"] == "resume" for a in result.data["actions"])
    assert result.data["moves"] == []
    assert "steer RESUME" not in result.data["text"]


def test_legacy_resume_and_orphan_adoption_are_projection_consistent(repo, monkeypatch):
    _steering_fixture(repo, monkeypatch, "mine", "auto")
    allowed = dispatch(repo, agent="controller", briefs=False)
    assert any(a["verb"] == "resume" and a["mode"] == "auto" for a in allowed.data["actions"])
    assert [row["lane"] for row in allowed.data["moves"]] == ["own-lane"]

    _steering_fixture(repo, monkeypatch, "orphan", "auto")
    result = dispatch(repo, agent="controller", briefs=False)
    adoption = next(a for a in result.data["actions"] if a["verb"] == "resume")
    assert adoption["mode"] == "ask"
    assert adoption["next_call"]["mcp"]["arguments"]["view"] == "adopt"
    assert result.data["moves"] == []
    assert "steer RESUME" not in result.data["text"]


@pytest.mark.parametrize("mode", ["plan", "tick"])
def test_dispatch_stop_file_is_a_hard_bounded_refusal(repo, mode):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    stop = repo / ".ddflow" / "local" / "dispatch.stop"
    stop.parent.mkdir(parents=True, exist_ok=True)
    stop.write_text("operator stopped\n", encoding="utf-8")

    out = dispatch(repo, agent="controller", briefs=False, mode=mode)

    assert out.exit == 3
    assert out.data["state"] == "killed"
    assert [a["verb"] for a in out.data["actions"]] == ["stop"]
    assert out.data["actions"][0]["mode"] == "ask"
    assert out.data["actions"][0]["evidence"][0]["kind"] == "kill_file"


def test_plan_alias_and_view_family_share_the_same_contract(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    code, out, err = run_cli(repo, "--json", "dispatch", "--plan", agent="controller")
    assert code == 0, out + err
    body = json.loads(out)
    assert body["schema"] == "dispatch@2"

    from ddflow.surfaces.mcp import Server

    response = Server(repo, agent="controller").handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ddflow_view",
                "arguments": {"action": "dispatch", "plan": True},
            },
        }
    )
    mcp = json.loads(response["result"]["content"][0]["text"])
    assert mcp["schema"] == "dispatch@2"
    assert [a["id"] for a in mcp["actions"]] == [a["id"] for a in body["actions"]]


def test_descriptor_capabilities_drive_generic_send_fallback(cfg):
    from ddflow.services.dispatch.actions import harness_capabilities

    subagents = SimpleNamespace(
        id="custom-harness",
        capabilities=SimpleNamespace(none=False, patterns=("subagents",)),
        orchestration=SimpleNamespace(none=False, loop="custom-loop", keepalive="custom-keepalive"),
    )
    unavailable = SimpleNamespace(id="offline-harness", capabilities=None, orchestration=None)
    capable = harness_capabilities(subagents)
    fallback = harness_capabilities(unavailable)

    assert capable == {
        "id": "custom-harness",
        "delegate": "subagents",
        "loop": "custom-loop",
        "keepalive": "custom-keepalive",
        "native_session_resume": "not_assumed",
        "daemon_scheduling": "not_assumed",
    }
    assert fallback["delegate"] == "unavailable"
    assert fallback["loop"] == "unavailable"
    assert fallback["native_session_resume"] == "not_assumed"
    assert fallback["daemon_scheduling"] == "not_assumed"


def test_peer_lanes_are_read_only_and_never_steered(cfg):
    from ddflow.services.dispatch.actions import Rest, contract

    out = contract(
        cfg,
        [],
        rest=Rest(
            moves=[
                Move("RESUME", "peer-lane", "do not steal a peer"),
                Move("YIELD", "own-lane", "over cap"),
            ],
            lanes={
                "peer-lane": {"item": "PEER", "owner": "other-controller"},
                "own-lane": {"item": "OWN", "owner": "controller"},
            },
            owners={"peer-lane": "other-controller", "own-lane": "controller"},
        ),
        controller="controller",
    )

    assert [a["verb"] for a in out["actions"]] == ["park"]
    assert out["actions"][0]["lane"] == "own-lane"
    assert out["actions"][0]["item"] == "OWN"
    assert out["actions"][0]["mode"] == "ask"
    assert out["actions"][0]["next_call"]["mcp"]["tool"] == "ddflow_lanes"
    assert out["peers"] == [
        {
            "lane": "peer-lane",
            "item": "PEER",
            "controller": "other-controller",
            "read_only": True,
            "why": "controlled by another session; never steered",
        }
    ]


def test_dispatch_uses_control_session_owner_view_not_lane_event_verb(repo, monkeypatch):
    run_cli(repo, "init")
    monkeypatch.setattr(
        "ddflow.api.dispatch.OW.view",
        lambda *args, **kwargs: {
            "rows": [
                {
                    "lane": "peer-lane",
                    "class": "peer",
                    "session": "other-session",
                    "items": ["PEER"],
                }
            ]
        },
    )
    monkeypatch.setattr(
        "ddflow.api.dispatch.PLAN.steer",
        lambda _view: [Move("RESUME", "peer-lane", "peer must remain read-only")],
    )
    out = dispatch(repo, agent="controller", briefs=False)
    assert out.data["peers"] == [
        {
            "lane": "peer-lane",
            "item": "PEER",
            "controller": "other-session",
            "read_only": True,
            "why": "controlled by another session; never steered",
        }
    ]
    assert not any(a["lane"] == "peer-lane" for a in out.data["actions"])
    assert out.data["moves"] == []
    assert "steer RESUME peer-lane" not in out.data["text"]
    assert "peer-lane" not in out.data["text"]


def test_actions_accept_json_safe_data_without_event_objects():
    """A surfaced action never leaks a non-JSON Event instance through evidence."""
    from ddflow.services.dispatch.actions import bounded_send

    event = Event(kind="session.note", subject="X", data={"text": "x" * 2000})
    sent = bounded_send("brief</ddflow-record>" + "x" * 2000, event=event, max_chars=300)
    assert sent["bounded"] is True and sent["truncated"] is True
    assert sent["text"].startswith("<ddflow-record ")
    assert sent["text"].endswith("</ddflow-record>")
    assert len(sent["text"]) <= 300
    json.dumps(sent)


def test_recover_complete_and_park_fallbacks_have_the_exact_target(cfg):
    from ddflow.services.dispatch.actions import mechanical_action

    recover = mechanical_action(cfg, "recover", item="STALL", controller="controller")
    complete = mechanical_action(cfg, "complete", item="MERGED", controller="controller")
    parked = mechanical_action(
        cfg, "park", lane="stopped-lane", item="STOPPED", controller="controller"
    )

    assert recover["next_call"]["cli"] == "ddflow claim STALL --agent controller"
    assert recover["next_call"]["mcp"] == {
        "tool": "ddflow_claim",
        "arguments": {"id": "STALL", "as_agent": "controller"},
    }
    assert complete["next_call"]["cli"].startswith("ddflow complete MERGED --auto --reason ")
    assert complete["next_call"]["mcp"]["tool"] == "ddflow_complete"
    assert complete["next_call"]["mcp"]["arguments"]["id"] == "MERGED"
    assert complete["next_call"]["mcp"]["arguments"]["auto"] is True
    assert parked["next_call"]["cli"].startswith("ddflow lanes park STOPPED ")
    assert parked["next_call"]["mcp"]["tool"] == "ddflow_lanes"
    assert parked["next_call"]["mcp"]["arguments"]["lane"] == "STOPPED"
    assert parked["next_call"]["mcp"]["arguments"]["item"] == "STOPPED"


def test_resume_merging_requires_nonempty_item_and_one_lane_identity():
    from ddflow.services.dispatch.actions import _merge_resume

    refill = {"verb": "refill", "item": "", "lane": "stopped", "evidence": []}
    assert not _merge_resume([refill], "stopped", "", "stopped without assigned item")
    recover = {"verb": "recover", "item": "ITEM", "lane": "lane-a", "evidence": []}
    assert not _merge_resume([recover], "lane-b", "ITEM", "another lane holding ITEM")
    assert _merge_resume([recover], "lane-a", "ITEM", "same lane and item")


def test_unowned_stopped_lane_requires_explicit_adoption_not_a_fake_peer(cfg):
    from ddflow.services.dispatch.actions import Rest, contract

    out = contract(
        cfg,
        [],
        rest=Rest(
            moves=[Move("RESUME", "orphan-lane", "crashed controller")],
            lanes={"orphan-lane": {"item": "ORPHAN", "owner": ""}},
        ),
        controller="controller",
    )

    assert out["peers"] == []
    assert len(out["actions"]) == 1
    action = out["actions"][0]
    assert action["verb"] == "resume" and action["mode"] == "ask"
    assert action["state"] == "waiting_operator"
    assert action["lane"] == "orphan-lane" and action["item"] == "ORPHAN"
    assert action["next_call"]["cli"].endswith("lanes adopt orphan-lane --agent controller")
    assert action["next_call"]["mcp"]["tool"] == "ddflow_lanes"
    assert action["next_call"]["mcp"]["arguments"] == {
        "view": "adopt",
        "lane": "orphan-lane",
        "as_agent": "controller",
    }


@pytest.mark.parametrize("surface", ["cli", "mcp"])
def test_park_action_executes_against_its_real_item(repo, surface):
    from ddflow.config import Config
    from ddflow.services.dispatch.actions import Rest, contract
    from ddflow.surfaces.mcp import Server

    assert run_cli(repo, "task", "add", "PARKME", "--title", "park this item")[0] == 0
    code, out, err = run_cli(repo, "claim", "PARKME", agent="own-lane")
    assert code == 0, out + err
    action = contract(
        Config.load(repo),
        [],
        rest=Rest(
            moves=[Move("YIELD", "own-lane", "over capacity")],
            lanes={"own-lane": {"item": "PARKME", "owner": "controller"}},
            owners={"own-lane": "controller"},
        ),
        controller="controller",
    )["actions"][0]
    assert action["verb"] == "park" and action["mode"] == "ask"
    assert action["next_call"]["mcp"]["arguments"]["lane"] == "PARKME"

    if surface == "cli":
        code, out, error = run_cli(repo, *shlex.split(action["next_call"]["cli"])[1:])
        assert code == 0, out + error
        assert "PARKME parked" in out
    else:
        response = Server(repo, agent="controller").handle(
            {
                "jsonrpc": "2.0",
                "id": "park",
                "method": "tools/call",
                "params": {
                    "name": "ddflow_lanes",
                    "arguments": action["next_call"]["mcp"]["arguments"],
                },
            }
        )
        assert "result" in response, response
        payload = json.loads(response["result"]["content"][0]["text"])
        assert "PARKME parked" in payload["text"]

    from ddflow.core.model import fold
    from ddflow.services import parking as parking_service

    parked = parking_service.parked_of(fold(EventLog(repo).read_all(), strict=False))
    assert "PARKME" in parked


@pytest.mark.parametrize("surface", ["cli", "mcp"])
def test_adoption_routes_execute_with_observed_epoch(repo, monkeypatch, tmp_path, sleeper, surface):
    from test_lane_owner_epoch import _controller
    from test_orchestrator_monitor import _init_repo

    import ddflow.surfaces.cli  # noqa: F401
    from ddflow.surfaces.mcp import Server

    lane = "adoption-fixture"
    _init_repo(repo)
    assert run_cli(repo, "task", "add", "ORPHAN", "--title", "orphan")[0] == 0
    old = sleeper("s-old")
    _controller(monkeypatch, tmp_path, "s-old", old.pid)
    code, out, err = run_cli(repo, "claim", "ORPHAN", agent=lane)
    assert code == 0, out + err
    from ddflow.config import Config
    from ddflow.infra.log import EventLog
    from ddflow.services.lanes import owner as owner_adapter

    cfg = Config.load(repo)
    fixture_owner = owner_adapter.current_instance(cfg)
    assert fixture_owner is not None
    owner_adapter.record_claim(EventLog(repo, "fixture-old"), cfg, lane, fixture_owner)
    os.kill(old.pid, 9)
    time.sleep(0.3)
    _controller(monkeypatch, tmp_path, "s-new", os.getpid())
    monkeypatch.setattr(
        "ddflow.api.dispatch.PLAN.steer",
        lambda _view: [Move("RESUME", lane, "fixture controller died")],
    )

    result = dispatch(repo, agent="controller", briefs=False)
    action = next(a for a in result.data["actions"] if a["lane"] == lane)
    assert action["verb"] == "resume" and action["mode"] == "ask"
    assert action["next_call"]["mcp"]["tool"] == "ddflow_lanes"
    assert action["next_call"]["mcp"]["arguments"]["epoch"] == 1

    if surface == "cli":
        code, out, error = run_cli(repo, *shlex.split(action["next_call"]["cli"])[1:])
        assert code == 0, out + error
        assert lane in out and "epoch 2" in out
    else:
        response = Server(repo, agent="controller").handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "ddflow_lanes",
                    "arguments": action["next_call"]["mcp"]["arguments"],
                },
            }
        )
        assert "result" in response, response
        payload = json.loads(response["result"]["content"][0]["text"])
        assert payload["owner"]["epoch"] == 2
        assert payload["owner"]["lane"] == lane


def test_peer_name_collision_never_grants_ownership(cfg):
    from ddflow.services.dispatch.actions import Rest, contract

    out = contract(
        cfg,
        [],
        rest=Rest(
            moves=[Move("RESUME", "controller", "foreign session has same lane name")],
            lanes={"controller": {"item": "PEER"}},
            owners={"controller": "another-live-session"},
        ),
        controller="controller",
    )
    assert [row["lane"] for row in out["peers"]] == ["controller"]
    assert not any(a["lane"] == "controller" for a in out["actions"])


def test_same_name_orphan_requires_epoch_checked_adoption(cfg):
    from ddflow.services.dispatch.actions import Rest, contract

    out = contract(
        cfg,
        [],
        rest=Rest(
            moves=[Move("RESUME", "controller", "orphaned earlier controller")],
            lanes={"controller": {"item": "ORPHAN"}},
            owners={"controller": "adoptable:orphan"},
            epochs={"controller": 1},
        ),
        controller="controller",
    )
    action = next(a for a in out["actions"] if a["lane"] == "controller")
    assert action["verb"] == "resume" and action["mode"] == "ask"
    assert action["next_call"]["mcp"]["arguments"] == {
        "view": "adopt",
        "lane": "controller",
        "epoch": 1,
        "as_agent": "controller",
    }


@pytest.mark.parametrize("verb", ["recover", "resume"])
def test_ask_mode_removes_executable_agent_action(cfg, verb):
    from ddflow.services.dispatch.actions import contract

    cfg.dispatch.act = {**cfg.dispatch.act, verb: "ask"}
    row = action_row(cfg, Act(verb, "ITEM", "holder recovery"), owner="controller", now=100)
    assert row["agent_action"]
    action = contract(cfg, [row], controller="controller")["actions"][0]
    assert "agent_action" not in action
    assert action["mode"] == "ask" and action["owner"] == "operator"
    assert action["next_call"] == row["next_call"]


@pytest.mark.parametrize("owner_kind", ["peer", "orphan"])
def test_same_name_unsafe_control_lane_withholds_auto_refill(repo, monkeypatch, owner_kind):
    from test_orchestrator_monitor import _init_repo

    _init_repo(repo)
    assert run_cli(repo, "task", "add", "READY", "--title", "ready")[0] == 0
    monkeypatch.setattr(
        "ddflow.api.dispatch.OW.view",
        lambda *args, **kwargs: {
            "rows": [
                {
                    "lane": "controller",
                    "class": owner_kind,
                    "session": "other-session",
                    "items": ["READY"],
                    "epoch": 1,
                }
            ]
        },
    )

    result = dispatch(repo, agent="controller", briefs=True)
    refill = next(a for a in result.data["actions"] if a["verb"] == "refill")
    call = refill["next_call"]

    assert refill["mode"] == "ask" and refill["owner"] == "operator"
    assert refill["state"] == "waiting_operator"
    assert refill["blocker"]["kind"] == "launch_ownership"
    assert refill["requested_lane"] == "controller"
    assert refill["lane"] == ""
    assert "agent_action" not in refill and "send" not in refill
    assert result.data["starts"] == []
    assert "ddflow claim READY" not in result.data["text"]
    if owner_kind == "peer":
        assert "lanes owners" in call["cli"]
        assert call["mcp"]["arguments"]["view"] == "owners"
    else:
        assert "lanes adopt controller --epoch 1" in call["cli"]
        assert call["mcp"]["arguments"] == {
            "view": "adopt",
            "lane": "controller",
            "epoch": 1,
            "as_agent": "controller",
        }


def test_ownerless_label_does_not_block_fresh_independent_refill(repo, monkeypatch):
    from test_orchestrator_monitor import _init_repo

    _init_repo(repo)
    assert run_cli(repo, "task", "add", "OTHER", "--title", "independent")[0] == 0
    monkeypatch.setattr(
        "ddflow.api.dispatch.OW.view",
        lambda *args, **kwargs: {
            "rows": [
                {
                    "lane": "controller",
                    "class": "unowned",
                    "session": "",
                    "items": ["OLDER"],
                    "epoch": 0,
                }
            ]
        },
    )
    result = dispatch(repo, agent="controller", briefs=False)
    refill = next(a for a in result.data["actions"] if a["item"] == "OTHER")
    assert refill["verb"] == "refill" and refill["state"] == "actionable"
    assert refill["next_call"]["mcp"]["arguments"]["as_agent"] == "controller"


def test_owned_template_survives_unsafe_control_lane(repo, monkeypatch):
    from test_orchestrator_monitor import _init_repo

    from ddflow.services.dispatch.plan import Start as LaunchStart
    from ddflow.services.dispatch.plan import fill as launch_fill

    _init_repo(repo)
    assert run_cli(repo, "task", "add", "READY", "--title", "ready")[0] == 0
    real_fill = launch_fill

    def candidate_starts(*args, **kwargs):
        _starts, world = real_fill(*args, **kwargs)
        return [LaunchStart("READY", "owned-lane")], world

    monkeypatch.setattr("ddflow.api.dispatch.PLAN.fill", candidate_starts)
    monkeypatch.setattr(
        "ddflow.api.dispatch.OW.view",
        lambda *args, **kwargs: {
            "rows": [
                {
                    "lane": "controller",
                    "class": "peer",
                    "session": "other-session",
                    "items": ["OTHER"],
                    "epoch": 1,
                },
                {
                    "lane": "owned-lane",
                    "class": "mine",
                    "session": "controller-session",
                    "items": ["READY"],
                    "epoch": 1,
                },
            ]
        },
    )
    monkeypatch.setattr(
        "ddflow.api.dispatch._brief_text", lambda _repo, _item, recipient, _agent: recipient
    )

    result = dispatch(repo, agent="controller", briefs=True)
    refill = next(a for a in result.data["actions"] if a["verb"] == "refill")

    assert refill["item"] == "READY"
    assert refill["lane"] == "owned-lane"
    assert refill["state"] == "actionable" and refill["mode"] == "auto"
    assert refill["next_call"]["mcp"]["arguments"]["as_agent"] == "owned-lane"
    assert "owned-lane" in refill["send"]["text"]
    assert [row["lane"] for row in result.data["starts"]] == ["owned-lane"]


def test_legacy_monitor_mcp_key_is_normalized_without_rewriting_route(cfg):
    from ddflow.services.dispatch.actions import contract

    row = {
        "verb": "recover",
        "item": "ITEM",
        "owner": "controller",
        "state": "actionable",
        "next_call": {
            "cli": "ddflow recover ITEM --adopt --agent controller --repo /work/tree",
            "mcp": {
                "m": "claim",
                "a": {"id": "ITEM", "adopt": True},
                "expected_outcome": "owner adopted",
            },
            "instruction": "run this in the owning session",
        },
    }
    action = contract(cfg, [row], controller="controller")["actions"][0]
    assert action["next_call"]["cli"] == row["next_call"]["cli"]
    assert action["next_call"]["instruction"] == "run this in the owning session"
    assert action["next_call"]["mcp"] == {
        "tool": "claim",
        "arguments": {"id": "ITEM", "adopt": True},
        "expected_outcome": "owner adopted",
    }
    assert "m" not in action["next_call"]["mcp"]


def test_legacy_monitor_mcp_with_no_arguments_is_normalized(cfg):
    from ddflow.services.dispatch.actions import contract

    row = {
        "verb": "recover",
        "item": "ITEM",
        "state": "actionable",
        "next_call": {
            "cli": "ddflow recover ITEM --adopt --agent controller",
            "mcp": {"tool": "claim"},
        },
    }
    action = contract(cfg, [row], controller="controller")["actions"][0]
    assert action["next_call"] == {
        "cli": "ddflow recover ITEM --adopt --agent controller",
        "mcp": {"tool": "claim", "arguments": {}},
    }


def test_legacy_string_mcp_preserves_its_actual_arguments(cfg):
    from ddflow.services.dispatch.actions import contract

    arguments = {"id": "ITEM", "adopt": True}
    row = {
        "verb": "recover",
        "item": "ITEM",
        "state": "actionable",
        "next_call": {
            "cli": "ddflow recover ITEM --adopt --agent controller",
            "mcp": f"ddflow_claim {json.dumps(arguments)}",
            "instruction": "use the existing adoption route",
        },
    }
    action = contract(cfg, [row], controller="controller")["actions"][0]
    assert action["next_call"] == {
        "cli": "ddflow recover ITEM --adopt --agent controller",
        "mcp": {"tool": "ddflow_claim", "arguments": arguments},
        "instruction": "use the existing adoption route",
    }


@pytest.mark.parametrize("mcp", ['ddflow_claim {"id":', {"tool": 42}])
def test_malformed_legacy_monitor_mcp_degrades_instead_of_aborting(cfg, mcp):
    from ddflow.services.dispatch.actions import contract

    row = {
        "verb": "recover",
        "item": "ITEM",
        "state": "actionable",
        "next_call": {
            "cli": "legacy monitor invocation",
            "mcp": mcp,
        },
    }
    action = contract(cfg, [row], controller="controller")["actions"][0]
    assert action["next_call"]["mcp"]["tool"] == "ddflow_claim"
    assert action["next_call"]["mcp"]["arguments"]["id"] == "ITEM"
    assert action["next_call"]["mcp"]["arguments"]["as_agent"] == "controller"


def test_peer_owned_launch_template_is_never_a_refill_target(repo, monkeypatch):
    from test_orchestrator_monitor import _init_repo

    from ddflow.services.dispatch.plan import Start as LaunchStart
    from ddflow.services.dispatch.plan import fill as launch_fill

    _init_repo(repo)
    assert run_cli(repo, "task", "add", "READY", "--title", "ready")[0] == 0
    real_fill = launch_fill

    def candidate_starts(*args, **kwargs):
        _starts, world = real_fill(*args, **kwargs)
        return [
            LaunchStart("READY", "peer-lane"),
            LaunchStart("READY", "owned-lane"),
        ], world

    monkeypatch.setattr("ddflow.api.dispatch.PLAN.fill", candidate_starts)
    monkeypatch.setattr(
        "ddflow.api.dispatch.OW.view",
        lambda *args, **kwargs: {
            "rows": [
                {
                    "lane": "peer-lane",
                    "class": "peer",
                    "session": "other-session",
                    "items": ["PEER"],
                    "epoch": 1,
                },
                {
                    "lane": "owned-lane",
                    "class": "mine",
                    "session": "controller-session",
                    "items": ["READY"],
                    "epoch": 1,
                },
            ]
        },
    )
    monkeypatch.setattr(
        "ddflow.api.dispatch._brief_text", lambda _repo, _item, recipient, _agent: recipient
    )

    result = dispatch(repo, agent="controller", briefs=True)
    refill = next(a for a in result.data["actions"] if a["verb"] == "refill")

    assert refill["lane"] == "owned-lane"
    assert refill["next_call"]["mcp"]["arguments"]["as_agent"] == "owned-lane"
    assert "owned-lane" in refill["send"]["text"]
    assert "peer-lane" not in refill["send"]["text"]
    assert [row["lane"] for row in result.data["starts"]] == ["owned-lane"]
    assert any(row["lane"] == "peer-lane" and row["read_only"] for row in result.data["peers"])
    assert "peer-lane" not in result.data["text"]


def test_recent_completion_produces_real_verify_action(repo):
    import ddflow.surfaces.cli  # noqa: F401

    run_cli(repo, "task", "add", "DONE", "--title", "completed")
    EventLog(repo, "fixture").append("item.completed", "DONE", {"kind": "task"})

    result = dispatch(repo, agent="controller", briefs=False)
    action = next(a for a in result.data["actions"] if a["verb"] == "verify")

    assert action["item"] == "DONE" and action["mode"] == "auto"
    assert action["verification"]["item"] == "DONE"
    assert action["next_call"]["mcp"]["tool"] == "ddflow_verify"
    assert action["next_call"]["cli"].startswith("ddflow verify DONE")
    code, out, err = run_cli(repo, *shlex.split(action["next_call"]["cli"])[1:])
    assert code in {1, 2}, out + err
    assert out or err
    again = dispatch(repo, agent="controller", briefs=False, since=result.data["fingerprint"])
    assert again.data["unchanged"] is True
    assert again.data["actions"] == []

    code, out, err = run_cli(repo, "config", "dispatch.verify_window_s", "0")
    assert code == 0, out + err
    disabled = dispatch(repo, agent="controller", briefs=False)
    assert not any(a["verb"] == "verify" for a in disabled.data["actions"])


def test_umbrella_scope_verifies_children_and_repo_is_pinned(repo, tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    from test_orchestrator_monitor import _init_repo

    _init_repo(repo)
    assert run_cli(repo, "phase", "add", "P1", "--title", "parent phase")[0] == 0
    assert run_cli(repo, "task", "add", "CHILD", "--parent", "P1", "--title", "child")[0] == 0
    EventLog(repo, "fixture").append("item.completed", "CHILD", {"kind": "task"})

    result = dispatch(repo, agent="controller", item="P1", briefs=False)
    action = next(a for a in result.data["actions"] if a["verb"] == "verify")

    assert action["item"] == "CHILD"
    args = [sys.executable, "-m", "ddflow", *shlex.split(action["next_call"]["cli"])[1:]]
    assert "--repo" in args and str(repo) in args
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    proc = subprocess.run(
        args,
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode in {1, 2}, proc.stdout + proc.stderr
    assert f"no such item {action['item']!r}" not in proc.stdout + proc.stderr


def test_fallback_launch_handles_dictionary_backed_owned_facts(log, cfg):
    from ddflow.api.dispatch import _launches
    from ddflow.services.dispatch.actions import _monitor_action

    read = SimpleNamespace(
        cfg=cfg,
        monitored=[],
        remaining={},
        recovery_blocks={},
        monitored_rows=[
            {"verb": "fill", "state": "actionable", "item": "READY", "lane": "controller"}
        ],
        rows=[],
        me="controller",
        briefs=False,
        templates={},
        repo=log.root,
    )
    launch = _launches(
        read,
        {"controller": {"item": "READY"}},
        owners={"controller": "controller"},
        epochs={"controller": 1},
    )["READY"]
    assert launch["harness"] is None
    action = _monitor_action(
        cfg,
        {"verb": "fill", "item": "READY", "state": "actionable"},
        controller="controller",
        repo=log.root,
        launch=launch,
        send_max_chars=4000,
    )
    assert action["verb"] == "refill" and action["mode"] == "auto"
    assert action["state"] == "actionable"
    assert action["next_call"]["mcp"]["arguments"]["as_agent"] == "controller"
    assert "harness" not in action


def test_fallback_launch_preserves_action_lane_and_declared_harness(log, cfg, monkeypatch):
    from ddflow.api.dispatch import _launches
    from ddflow.services.dispatch.actions import _monitor_action
    from ddflow.services.harnessreg import default_id, get, ids

    default = default_id()
    harness_id = next(h for h in ids() if h != default and get(h) is not None)
    assert harness_id != default
    read = SimpleNamespace(
        cfg=cfg,
        monitored=[],
        remaining={},
        recovery_blocks={},
        monitored_rows=[{"verb": "fill", "state": "actionable", "item": "READY", "lane": "lane-b"}],
        rows=[],
        me="ctl",
        briefs=True,
        templates={},
        repo=log.root,
    )
    participants = {}

    def brief(repo, item, for_agent, agent):
        participants.update(for_agent=for_agent, agent=agent, item=item)
        return f"for-agent:{for_agent}; requested-by:{agent}"

    monkeypatch.setattr("ddflow.api.dispatch._brief_text", brief)
    lane_facts = {"lane-b": SimpleNamespace(harness=harness_id), "ctl": None}

    launch = _launches(read, lane_facts)["READY"]

    assert launch["lane"] == "lane-b"
    assert launch["harness"].id == harness_id
    assert participants == {"for_agent": "lane-b", "agent": "ctl", "item": "READY"}
    assert (
        "for-agent:lane-b"
        in _monitor_action(
            cfg,
            {"verb": "fill", "item": "READY", "state": "actionable", "next_call": {}},
            controller="ctl",
            repo=log.root,
            launch=launch,
            send_max_chars=4000,
        )["send"]["text"]
    )


def test_send_cap_includes_long_identifiers_and_never_fakes_a_bound():
    from ddflow.services.dispatch.actions import bounded_send

    event = Event(
        kind="session.note",
        subject="an exceptionally long item identifier whose descriptive subject fills a fence",
        agent="a-long-controller-identity-from-a-different-host",
        data={"text": "halt"},
    )
    for maximum in (64, 128, 300):
        sent = bounded_send("x" * 400, event=event, max_chars=maximum)
        assert sent["chars"] <= maximum
        assert len(sent["text"]) <= maximum
        assert sent["bounded"] is (sent["chars"] <= maximum and bool(sent["text"]))
        assert sent["text"].endswith("</ddflow-record>")
    rejected = bounded_send("x", event=event, max_chars=20)
    assert rejected["chars"] == 0
    assert rejected["text"] == ""
    assert rejected["bounded"] is False
    assert rejected["truncated"] is True


def test_generic_approval_relay_requires_full_identity_and_expiry(cfg):
    from ddflow.services.dispatch.actions import _monitor_evidence, mechanical_action

    with pytest.raises(ValueError, match="id, digest and expires_at"):
        mechanical_action(cfg, "approve-relay", item="ITEM")
    approval = {"id": "ap-7", "digest": "ab12" * 8, "expires_at": "2026-11-30T10:00:00Z"}
    action = mechanical_action(
        cfg,
        "approve-relay",
        item="ITEM",
        approval=approval,
        why="a person must choose whether to continue",
    )
    assert action["approval"] == approval
    assert action["question"].startswith("Pending approval ap-7")
    assert approval["expires_at"] in action["question"] and "ab12" in action["question"]
    assert action["next_call"]["cli"] == "ddflow approvals ask ap-7"
    assert action["next_call"]["mcp"]["tool"] == "ddflow_digest"
    assert action["next_call"]["mcp"]["arguments"]["ask"] == "approval:ap-7"
    assert (
        _monitor_evidence({"approval": approval}, "why")[1]["expires_at"] == approval["expires_at"]
    )
    with pytest.raises(ValueError, match="id, digest and expires_at"):
        _monitor_evidence({"approval": {"id": "ap-7", "digest": ""}}, "why")
    for malformed in ({}, {"id": "ap-7", "digest": approval["digest"]}):
        with pytest.raises(ValueError, match="id, digest and expires_at"):
            mechanical_action(cfg, "approve-relay", item="ITEM", approval=malformed)


def test_pending_approval_relay_executes_real_cli_and_mcp_read_routes(repo):
    from test_orchestrator_monitor import _committed_paused_worktree, _request_paused_approval

    _committed_paused_worktree(repo)
    _request_paused_approval(repo)
    out = dispatch(repo, agent="controller", briefs=False)
    action = next(a for a in out.data["actions"] if a["verb"] == "approve-relay")
    approval = action["approval"]
    ident, digest, expiry = approval["id"], approval["digest"], approval["expires_at"]
    assert all((ident, digest, expiry))
    assert ident in action["question"] and digest in action["question"]
    assert expiry in action["question"]

    code, cli, error = run_cli(repo, *shlex.split(action["next_call"]["cli"])[1:])
    assert code == 0, cli + error
    # The existing harness resolves, renders and expiry-checks the pending id from state;
    # the action/question above carries the full digest for the courier's exact relay.
    assert ident in cli and "AskUserQuestion" in cli

    import ddflow.surfaces.cli  # noqa: F401
    from ddflow.surfaces.mcp import Server

    response = Server(repo, agent="controller").handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ddflow_digest",
                "arguments": action["next_call"]["mcp"]["arguments"],
            },
        }
    )
    payload = response["result"]["content"][0]["text"]
    assert "result" in response
    assert f"gate_skip:{ident}" in payload
    assert action["next_call"]["mcp"]["tool"] == "ddflow_digest"


def test_person_adoptions_survive_and_wait_rows_share_auto_cap(cfg):
    from ddflow.services.dispatch.actions import Rest, contract

    cfg.dispatch.actions_max = 2
    moves = [
        Move("RESUME", "orphan-a", "adopt a"),
        Move("RESUME", "orphan-b", "adopt b"),
        *[Move("NUDGE", f"own-{n}", "nudge") for n in range(3)],
    ]
    lanes = {
        "orphan-a": {"item": "A", "owner": ""},
        "orphan-b": {"item": "B", "owner": ""},
        **{f"own-{n}": {"item": f"I{n}", "owner": "controller"} for n in range(3)},
    }
    out = contract(cfg, [], rest=Rest(moves=moves, lanes=lanes), controller="controller")
    resumes = [a for a in out["actions"] if a["verb"] == "resume"]
    assert [a["lane"] for a in resumes] == ["orphan-a", "orphan-b"]
    assert not [a for a in out["actions"] if a["verb"] == "wait"]

    out = contract(
        cfg,
        _rows(cfg)[:1],
        rest=Rest(moves=moves[2:], lanes=lanes),
        controller="controller",
    )
    automatic = [a for a in out["actions"] if a.get("mode") == "auto"]
    assert len(automatic) == 2
    assert out["actions_omitted"] == 2


@pytest.mark.parametrize("verb", ["verify", "wait"])
def test_mechanical_verb_calls_have_cli_and_mcp_routes(cfg, verb):
    from ddflow.services.dispatch.actions import mechanical_action

    action = mechanical_action(cfg, verb, item="ITEM", lane="lane", controller="controller")
    assert action["id"] == f"{verb}:lane:ITEM"
    assert action["next_call"]["cli"].startswith("ddflow ")
    assert action["next_call"]["mcp"]["tool"].startswith("ddflow_")
