"""AD-tick-contract: the bounded, idempotent ``dispatch@2`` control-session stream.

These tests first run against the pre-contract tree: it has ``dispatch_action@1`` monitor
rows, but no versioned envelope, steering/park rows, cursor, pause/kill semantics or
fingerprint-collapsed ``dispatch.acted`` audit event.
"""

from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from conftest import run_cli
from test_orchestrator_monitor import _state

from ddflow.api.dispatch import dispatch
from ddflow.core.events import Event
from ddflow.infra.log import EventLog
from ddflow.services.dispatch.plan import Move
from ddflow.services.orchestrator import Act, action_row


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
        assert action["next_call"]["mcp"]["tool"].startswith("ddflow_")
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


def test_pause_drains_and_resume_reopens_without_native_session_assumption(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "READY", "--title", "ready")
    paused = dispatch(repo, agent="controller", briefs=False, pause=True)
    assert paused.data["state"] == "paused"
    assert not [a for a in paused.data["actions"] if a["verb"] in {"refill", "resume"}]
    assert paused.data["actions"][-1]["verb"] == "wait"
    assert paused.data["actor"] == {
        "kind": "control_session",
        "native_session_resume": "not_assumed",
        "daemon_scheduling": "not_assumed",
    }
    resumed = dispatch(repo, agent="controller", briefs=False, pause=False)
    assert resumed.data["state"] == "work"
    assert any(a["verb"] == "refill" for a in resumed.data["actions"])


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
    assert parked["next_call"]["cli"].startswith("ddflow lanes park stopped-lane ")
    assert parked["next_call"]["mcp"]["tool"] == "ddflow_lanes"
    assert parked["next_call"]["mcp"]["arguments"]["lane"] == "stopped-lane"
    assert parked["next_call"]["mcp"]["arguments"]["item"] == "STOPPED"


def test_resume_merging_requires_nonempty_item_and_one_lane_identity():
    from ddflow.services.dispatch.actions import _merge_resume

    refill = {"verb": "refill", "item": "", "lane": "controller", "evidence": []}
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
    assert action["next_call"]["cli"].endswith("lanes adopt --sid orphan-lane --agent controller")
    assert action["next_call"]["mcp"]["tool"] == "ddflow_lanes"
    assert action["next_call"]["mcp"]["arguments"] == {
        "view": "adopt",
        "sid": "orphan-lane",
        "as_agent": "controller",
    }


@pytest.mark.parametrize("verb", ["verify", "approve-relay", "wait"])
def test_mechanical_verb_calls_have_cli_and_mcp_routes(cfg, verb):
    from ddflow.services.dispatch.actions import mechanical_action

    action = mechanical_action(cfg, verb, item="ITEM", lane="lane", controller="controller")
    assert action["id"] == f"{verb}:lane:ITEM"
    assert action["next_call"]["cli"].startswith("ddflow ")
    assert action["next_call"]["mcp"]["tool"].startswith("ddflow_")
