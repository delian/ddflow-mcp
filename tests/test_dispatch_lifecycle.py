"""Steering, ownership, adoption and launch lifecycle regressions."""

from __future__ import annotations

import json
import shlex
import time
from types import SimpleNamespace

import pytest
from conftest import run_cli

from ddflow.adapters import proc as PROC
from ddflow.api.dispatch import dispatch
from ddflow.core.events import Event
from ddflow.infra.log import EventLog
from ddflow.services.dispatch.plan import Move
from ddflow.services.orchestrator import Act, action_row

pytest_plugins = "test_lane_owner_epoch"


def _steering_fixture(repo, monkeypatch, owner_kind, resume_mode):
    run_cli(repo, "init")
    run_cli(repo, "config", "dispatch.act.resume", resume_mode)
    monkeypatch.setattr(
        "ddflow.api.dispatch.OW.view",
        lambda *args, **kwargs: {
            "rows": [
                {
                    "lane": "own-lane",
                    "items": ["PAUSED"],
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


def test_advisor_resume_honors_lanes_auto_resume_off(repo, monkeypatch):
    _steering_fixture(repo, monkeypatch, "mine", "auto")
    assert run_cli(repo, "config", "--set", "lanes.auto_resume", "off")[0] == 0

    result = dispatch(repo, agent="controller", briefs=False)

    action = next(a for a in result.data["actions"] if a["verb"] == "resume")
    assert action["mode"] == "ask"
    assert action["state"] == "waiting_operator"
    assert action["owner"] == "operator"
    assert action["attempt_budget"] == 1
    assert action["retry_after_s"] == result.data["next_in_s"]
    assert action["blocker"]["kind"] == "auto_resume_off"
    assert "lanes.auto_resume=off" in action["why"]
    assert "ddflow lanes resume own-lane" in action["question"]
    assert "ddflow lanes resume own-lane" in action["next_call"]["cli"]
    assert result.data["moves"] == []
    assert "steer RESUME" not in result.data["text"]


@pytest.mark.parametrize(("cap", "remaining"), [(0, {}), (2, {"PAUSED": 0})])
def test_advisor_resume_honors_the_shared_resume_budget(repo, monkeypatch, cap, remaining):
    _steering_fixture(repo, monkeypatch, "mine", "auto")
    assert run_cli(repo, "config", "--set", "dispatch.resume_per_lane_h", str(cap))[0] == 0
    monkeypatch.setattr(
        "ddflow.api.dispatch.ORCH.remaining_resume_attempts", lambda *_args: remaining
    )

    result = dispatch(repo, agent="controller", briefs=False)

    action = next(a for a in result.data["actions"] if a["verb"] == "resume")
    assert action["item"] == "PAUSED"
    assert action["mode"] == "ask" and action["state"] == "waiting_operator"
    assert action["owner"] == "operator" and action["attempt_budget"] == 0
    assert action["blocker"]["kind"] == "resume_budget"
    assert "ddflow lanes resume own-lane" in action["next_call"]["cli"]
    assert "agent_action" not in action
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
    assert result.data["peers"] == []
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
    plain_code, plain_out, plain_err = run_cli(repo, "--json", "dispatch", agent="controller")
    assert plain_code == 0, plain_out + plain_err
    plain_body = json.loads(plain_out)

    def stable(payload):
        return {
            key: value
            for key, value in {
                **payload,
                "actions": [
                    {k: v for k, v in action.items() if k != "deadline_at"}
                    for action in payload["actions"]
                ],
            }.items()
            if key not in {"text", "retry_at"}
        }

    assert plain_body.keys() == body.keys()
    assert stable(plain_body) == stable(body)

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
    assert len(mcp["actions"]) == len(body["actions"]) > 0
    for cli_action, mcp_action in zip(body["actions"], mcp["actions"], strict=True):
        for field in ("id", "mode", "lane", "item", "why", "evidence", "next_call"):
            assert cli_action[field] == mcp_action[field]


def test_conflicting_pause_flags_do_not_record_a_transition(repo):
    from ddflow.surfaces.mcp import Server

    assert run_cli(repo, "init")[0] == 0
    code, out, err = run_cli(repo, "dispatch", "--pause", "--resume", agent="controller")
    response = Server(repo, agent="controller").handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "ddflow_view",
                "arguments": {"action": "dispatch", "pause": True, "resume": True},
            },
        }
    )

    assert code == 3
    assert "Choose either pause or resume" in out + err
    result = response["result"]
    assert result["_meta"]["exit"] == 3
    assert "Choose either pause or resume" in result["content"][0]["text"]
    assert not [event for event in EventLog(repo).read_all() if event.kind == "dispatch.paused"]
    plain_code, plain_out, plain_err = run_cli(repo, "--json", "dispatch", agent="controller")
    assert plain_code == 0, plain_out + plain_err
    assert json.loads(plain_out)["state"] != "paused"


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
    assert out["actions"][0]["next_call"]["cli"].startswith("ddflow lanes park OWN")
    assert out["actions"][0]["next_call"]["mcp"]["arguments"]["lane"] == "OWN"
    assert out["actions"][0]["next_call"]["mcp"]["arguments"]["item"] == "OWN"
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
    assert sent["text"].count("</ddflow-record>") == 1
    assert "brief</ddflow-record>" not in sent["text"]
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


def test_off_approval_relay_preserves_read_only_identity(repo):
    from test_orchestrator_monitor import _committed_paused_worktree, _request_paused_approval

    _committed_paused_worktree(repo)
    _request_paused_approval(repo)
    assert run_cli(repo, "config", "dispatch.act.approve-relay", "off")[0] == 0
    result = dispatch(repo, agent="controller", briefs=False)
    relay = next(row for row in result.data["actions"] if row["verb"] == "approve-relay")
    approval = relay["approval"]
    assert relay["mode"] == "off" and relay["owner"] == "operator"
    assert all(approval[key] for key in ("id", "digest", "expires_at"))
    assert approval["id"] in relay["question"] and approval["digest"] in relay["question"]
    assert approval["expires_at"] in relay["question"]
    assert relay["next_call"]["cli"].startswith(f"ddflow approvals ask {approval['id']}")
    assert relay["next_call"]["cli"].endswith(f" --repo {repo}")
    assert relay["next_call"]["mcp"]["tool"] == "ddflow_digest"
    assert "agent_action" not in relay


def test_resume_off_preserves_independent_recovery_and_omission(cfg, repo):
    from ddflow.services.dispatch.actions import Rest, _monitor_action, contract

    cfg.dispatch.act = {**cfg.dispatch.act, "recover": "auto", "resume": "off"}
    raw = action_row(cfg, Act("recover", "ORPHAN", "interrupted"), owner="controller", now=100)
    row = _monitor_action(
        cfg,
        raw,
        controller="controller",
        repo=repo,
        launch={"lane": "orphan-lane"},
        send_max_chars=cfg.dispatch.send_max_chars,
    )
    result = contract(
        cfg,
        [row],
        rest=Rest(
            moves=[Move("RESUME", "orphan-lane", "stale controller")],
            lanes={"orphan-lane": {"item": "ORPHAN", "owner": ""}},
            owners={"orphan-lane": "adoptable:orphan"},
            epochs={"orphan-lane": 1},
        ),
        controller="controller",
        repo=repo,
    )

    recover = [action for action in result["actions"] if action["verb"] == "recover"]
    assert len(recover) == 1 and recover[0]["mode"] == "auto"
    assert recover[0]["state"] == "actionable"
    assert result["actions_omitted"] == 1
    assert not [action for action in result["actions"] if action["verb"] == "resume"]


def test_orphan_monitor_resume_requires_epoch_checked_adoption(cfg, repo):
    from ddflow.services.dispatch.actions import Rest, _monitor_action, contract

    raw = action_row(
        cfg, Act("resume", "ORPHAN", "clean pause"), owner="controller", now=100, remaining=1
    )
    row = _monitor_action(
        cfg,
        raw,
        controller="controller",
        repo=repo,
        launch={"lane": "orphan-lane"},
        send_max_chars=cfg.dispatch.send_max_chars,
    )
    assert row["mode"] == "auto"
    result = contract(
        cfg,
        [row],
        rest=Rest(
            moves=[Move("RESUME", "orphan-lane", "stale controller")],
            lanes={"orphan-lane": {"item": "ORPHAN", "owner": ""}},
            owners={"orphan-lane": "adoptable:orphan"},
            epochs={"orphan-lane": 1},
        ),
        controller="controller",
        repo=repo,
    )

    assert len(result["actions"]) == 1
    action = result["actions"][0]
    assert action["verb"] == "resume" and action["mode"] == "ask"
    assert action["owner"] == "operator" and action["state"] == "waiting_operator"
    assert "lanes adopt orphan-lane --epoch 1" in action["next_call"]["cli"]
    assert action["next_call"]["mcp"]["arguments"]["epoch"] == 1
    assert "agent_action" not in action
    assert not [
        a
        for a in result["actions"]
        if a["item"] == "ORPHAN" and a["mode"] == "auto" and a["state"] == "actionable"
    ]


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
    PROC.signal_pid(old.pid, 9)
    time.sleep(0.3)
    _controller(monkeypatch, tmp_path, "s-new", PROC.current_pid())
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
    assert not [row for row in result.data["peers"] if row["lane"] == "controller"]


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
    assert next(row for row in result.data["peers"] if row["lane"] == "controller")["read_only"]
    assert not [
        row
        for row in result.data["actions"]
        if row["lane"] == "controller" and row["state"] == "actionable" and row["mode"] == "auto"
    ]


def test_explicit_resume_and_its_claim_spend_one_attempt():
    """Roborev 7715: acquire, park, explicit resume, then the claim is one attempt."""
    from datetime import UTC, datetime

    from ddflow.config import Config
    from ddflow.services.orchestrator import remaining_resume_attempts

    cfg = Config()
    cfg.dispatch.resume_per_lane_h = 2
    now = 10_000.0

    def event(kind, at, **data):
        return Event(
            kind=kind,
            subject="X",
            data={"at": at, "ttl_s": 10, **data},
            ts=datetime.fromtimestamp(at, UTC).isoformat(),
        )

    events = [
        event("lease.acquired", now - 3000, holder="a"),
        event("lane.parked", now - 2000),
        event("lane.resumed", now - 1000),
        event("lease.acquired", now - 900, holder="b"),
    ]
    assert remaining_resume_attempts(events, cfg, now) == {"X": 1}
