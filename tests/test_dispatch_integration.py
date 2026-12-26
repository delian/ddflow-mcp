"""Dispatch transport, generic adapter and approval integration regressions."""

from __future__ import annotations

import json
import shlex
import time
from types import SimpleNamespace

import pytest
from conftest import run_cli

from ddflow.adapters import proc as PROC
from ddflow.adapters.env import DEFAULT as ENV
from ddflow.api.dispatch import dispatch
from ddflow.core.events import Event
from ddflow.infra.log import EventLog
from ddflow.services.dispatch.plan import Move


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
    from ddflow.surfaces.mcp import Server

    run_cli(repo, "task", "add", "DONE", "--title", "completed")
    EventLog(repo, "fixture").append("item.completed", "DONE", {"kind": "task"})

    now = time.time()  # one instant: the fingerprint names the lease window (B03dca7936a)
    result = dispatch(repo, agent="controller", briefs=False, now=now)
    action = next(a for a in result.data["actions"] if a["verb"] == "verify")

    assert action["item"] == "DONE" and action["mode"] == "auto"
    assert action["verification"]["item"] == "DONE"
    call = action["next_call"]
    code, out, err = run_cli(repo, "--json", *shlex.split(call["cli"])[1:])
    assert code == 1, out + err
    verified = json.loads(out)
    assert verified["schema"] == "verify@1" and verified["item"] == "DONE"
    mcp = Server(repo, agent="controller").handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": call["mcp"]["tool"], "arguments": call["mcp"]["arguments"]},
        }
    )["result"]
    assert mcp["_meta"]["exit"] == code
    assert json.loads(mcp["content"][0]["text"]) == verified
    cursor = result.data["fingerprint"]
    again = dispatch(repo, agent="controller", briefs=False, since=cursor, now=now)
    assert again.data["unchanged"] is True
    assert again.data["actions"] == []

    code, out, err = run_cli(repo, "config", "dispatch.verify_window_s", "0")
    assert code == 0, out + err
    disabled = dispatch(repo, agent="controller", briefs=False)
    assert not any(a["verb"] == "verify" for a in disabled.data["actions"])


def test_verify_off_does_not_invoke_verifier(repo, monkeypatch):
    run_cli(repo, "task", "add", "DONE", "--title", "completed")
    EventLog(repo, "fixture").append("item.completed", "DONE", {"kind": "task"})
    code, out, err = run_cli(repo, "config", "dispatch.act.verify", "off")
    assert code == 0, out + err

    def forbidden(*args, **kwargs):
        raise AssertionError("verify=off invoked git-backed VERIFY.check")

    monkeypatch.setattr("ddflow.api.dispatch_projection.VERIFY.check", forbidden)
    result = dispatch(repo, agent="controller", briefs=False)
    assert result.exit == 0
    assert not [action for action in result.data["actions"] if action["verb"] == "verify"]


def test_umbrella_scope_verifies_children_and_repo_is_pinned(repo, tmp_path):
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
    cli = shlex.split(action["next_call"]["cli"])
    assert cli[:3] == ["ddflow", "verify", "CHILD"]
    assert action["next_call"]["mcp"]["tool"] == "ddflow_verify"
    assert action["next_call"]["mcp"]["arguments"]["id"] == "CHILD"
    args = [sys.executable, "-m", "ddflow", *cli[1:]]
    assert "--repo" in args and str(repo) in args
    env = {**ENV.snapshot(), "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    proc = PROC.run(
        args,
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode in {1, 2}, proc.stdout + proc.stderr
    output = proc.stdout + proc.stderr
    assert f"no such item {action['item']!r}" not in output
    assert all(
        token not in output
        for token in (
            "ModuleNotFoundError",
            "ImportError",
            "unrecognized arguments",
            "invalid choice",
        )
    )


def test_ownerless_template_candidate_matches_refill_admission(log, cfg):
    from ddflow.api.dispatch import _launches

    read = SimpleNamespace(
        cfg=cfg,
        monitored=[],
        remaining={},
        recovery_blocks={},
        monitored_rows=[
            {"verb": "resume", "state": "actionable", "item": "READY", "lane": "lane-b"}
        ],
        rows=[
            {
                "item": "READY",
                "lane": "lane-b",
                "brief": "template brief",
            }
        ],
        me="controller",
        briefs=False,
        templates={},
        repo=log.root,
    )
    launch = _launches(
        read,
        {"lane-b": {"item": "READY", "harness": None}},
        owners={"lane-b": "unowned"},
    )["READY"]
    assert launch["lane"] == "lane-b"
    assert launch["brief"] == "template brief"


def test_withheld_fill_cannot_reappear_as_fallback_launch(log, cfg):
    from ddflow.api.dispatch import _launches
    from ddflow.services.orchestrator import Act

    cfg.dispatch.actions_max = 0
    read = SimpleNamespace(
        cfg=cfg,
        monitored=[Act("fill", "READY", "ready")],
        remaining={},
        recovery_blocks={},
        monitored_rows=[{"verb": "fill", "state": "actionable", "item": "READY", "lane": "lane-b"}],
        rows=[],
        me="controller",
        briefs=False,
        templates={},
        readiness={},
        repo=log.root,
    )
    assert _launches(read, {"lane-b": {"item": "READY"}}) == {}


def test_escaping_heavy_send_keeps_the_largest_bounded_payload():
    from ddflow.core import provenance as PV
    from ddflow.services.dispatch.actions import bounded_send

    raw = "&lt;" * 1000
    sent = bounded_send(
        raw, event=Event(kind="session.note", subject="EXPAND", data={}), max_chars=4000
    )
    origin = PV.Origin(PV.AGENT, by="dispatch")
    fitting = max(
        size
        for size in range(len(raw) + 1)
        if len(PV.fence("dispatch-send", "EXPAND", raw[:size], origin)) <= 4000
    )
    assert fitting > 100
    assert sent["bounded"] is True and sent["truncated"] is True
    assert sent["text"] == PV.fence("dispatch-send", "EXPAND", raw[:fitting], origin)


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
    cfg.dispatch.act = {**cfg.dispatch.act, "wait": "auto"}
    moves = [
        *[Move("NUDGE", f"own-{n}", "nudge") for n in range(3)],
        Move("RESUME", "orphan-a", "adopt a"),
        Move("RESUME", "orphan-b", "adopt b"),
        Move("RESUME", "orphan-c", "adopt c"),
    ]
    lanes = {
        "orphan-a": {"item": "A", "owner": ""},
        "orphan-b": {"item": "B", "owner": ""},
        "orphan-c": {"item": "C", "owner": ""},
        **{f"own-{n}": {"item": f"I{n}", "owner": "controller"} for n in range(3)},
    }

    out = contract(cfg, [], rest=Rest(moves=moves, lanes=lanes), controller="controller")

    resumes = [a for a in out["actions"] if a["verb"] == "resume"]
    assert [a["lane"] for a in resumes] == ["orphan-a", "orphan-b", "orphan-c"]
    automatic = [a for a in out["actions"] if a.get("mode") == "auto"]
    assert automatic == []  # Person questions already carry this pass's visible route.

    out = contract(
        cfg,
        [],
        rest=Rest(moves=moves[:3], lanes=lanes),
        controller="controller",
    )
    automatic = [a for a in out["actions"] if a.get("mode") == "auto"]
    assert len(automatic) == 2
    assert {a["verb"] for a in automatic} == {"wait"}


@pytest.mark.parametrize("verb", ["verify", "wait"])
def test_mechanical_verb_calls_have_cli_and_mcp_routes(cfg, verb):
    from ddflow.services.dispatch.actions import mechanical_action

    action = mechanical_action(cfg, verb, item="ITEM", lane="lane", controller="controller")
    assert action["id"] == f"{verb}:lane:ITEM"
    assert action["next_call"]["cli"].startswith("ddflow ")
    assert action["next_call"]["mcp"]["tool"].startswith("ddflow_")
