"""Cline and Windsurf pre-tool refusals (B-hook-deny-cline-windsurf-reply).

Cline: the SDK hooks README (https://github.com/cline/cline/tree/main/sdk/examples/hooks, read
2026-12-05) documents the PreToolUse stdin as `tool_call.{id,name,input}` and the refusal reply as
JSON `{"cancel": true, "errorMessage": ...}`; it states no exit-code rule.
Windsurf: the vendor page now defers to the Devin CLI hooks page, which documents exit code 2 as
the block (and stdout `decision: "block"`) for Devin CLI; the Windsurf (`pre_run_command`) payload
and its exit-2 rule were NOT re-read there. Both descriptors mark the reply unverified: only what
ddflow PRINTS and EXITS WITH is pinned, never that a live client refused.
"""

from __future__ import annotations

import json

from ddflow.api import setup as AS
from ddflow.services import harnessreg as HR
from ddflow.services import hookio
from ddflow.services.identity import AgentId


def _run(repo, harness, payload):
    return AS.hooks(
        repo,
        action="run",
        event="pre_tool",
        harness=harness,
        agent="lane-1",
        stdin=json.dumps({"workspaceRoots": [str(repo)], **payload}),
    ).data


CLINE_PUSH = {
    "hookName": "tool_call",
    "taskId": "t1",
    "tool_call": {"id": "c1", "name": "run_commands", "input": {"command": "git push"}},
}


def test_cline_refuses_with_the_documented_cancel_reply(repo):
    data = _run(repo, "cline", CLINE_PUSH)
    assert data["result"] == "denied"
    assert json.loads(data["stdout"]) == {"cancel": True, "errorMessage": data["note"]}


def test_cline_allows_an_ordinary_command(repo):
    payload = json.loads(json.dumps(CLINE_PUSH).replace("git push", "git status"))
    assert _run(repo, "cline", payload)["result"] == "allowed"


def test_cline_descriptor_marks_the_reply_unverified_and_reads_the_sdk_payload():
    h = HR.get("cline")
    assert h.hooks.deny == "cancel"
    assert h.hooks.fields["tool"][-1] == "tool_call.name"
    assert h.hooks.fields["args"] == ("tool_call.input",)
    fact = h.facts["hooks.emitter"]
    assert fact["s"] == "unverified" and "not observed" in fact["note"]
    assert not hookio.native_door(hookio.plan_for("cline").deny_dialect, h.facts)


WINDSURF_PUSH = {
    "agent_action_name": "pre_run_command",
    "trajectory_id": "tr1",
    "tool_info": {"command_line": "git push"},
}


def test_windsurf_refuses_with_exit_two_and_an_empty_stdout(repo):
    plan = hookio.plan_for("windsurf")
    assert hookio.deny_exit_code(plan) == 2
    data = _run(
        repo,
        "windsurf",
        {**WINDSURF_PUSH, "tool_info": {"command_line": "git push", "cwd": str(repo)}},
    )
    assert data["result"] == "denied"
    assert data["stdout"] == "" and data["note"]


def test_a_reply_dialect_has_no_exit_code():
    assert hookio.deny_exit_code(hookio.plan_for("antigravity")) == 0
    assert hookio.deny_exit_code(hookio.plan_for("cline")) == 0


def test_windsurf_descriptor_marks_the_exit_route_unverified():
    h = HR.get("windsurf")
    assert h.hooks.deny == "exit2"
    fact = h.facts["hooks.emitter"]
    assert fact["s"] == "unverified" and "not observed" in fact["note"]


def test_the_cli_exits_two_on_a_windsurf_denial_and_zero_otherwise(repo, monkeypatch, capsys):
    from ddflow.surfaces.commands import setup as S

    class A:
        hooks_cmd = "run"
        hook_event = "pre_tool"
        harness = "windsurf"
        dry_run = False

    class C:
        pass

    c = C()
    c.repo, c.json, c.requested_agent = repo, False, "lane-1"
    c.identity = AgentId("lane-1", "explicit")
    pay = {**WINDSURF_PUSH, "tool_info": {"command_line": "git push", "cwd": str(repo)}}
    monkeypatch.setattr(S, "_hook_stdin", lambda: json.dumps(pay))
    assert S.cmd_hooks(A, c) == 2
    assert "git push" in capsys.readouterr().err
    pay["tool_info"]["command_line"] = "git status"
    assert S.cmd_hooks(A, c) == 0


def test_the_exit_two_holds_under_json_output_too(repo, monkeypatch, capsys):
    """Output formatting must not turn a refusal into a success: --json keeps exit 2."""
    from ddflow.surfaces.commands import setup as S

    class A:
        hooks_cmd = "run"
        hook_event = "pre_tool"
        harness = "windsurf"
        dry_run = False

    emitted = []

    class C:
        json = True
        requested_agent = "lane-1"
        identity = AgentId("lane-1", "explicit")
        out = staticmethod(lambda text, data=None: emitted.append(data))

    C.repo = repo
    pay = {**WINDSURF_PUSH, "tool_info": {"command_line": "git push", "cwd": str(repo)}}
    monkeypatch.setattr(S, "_hook_stdin", lambda: json.dumps(pay))
    assert S.cmd_hooks(A, C) == 2
    assert emitted[0]["result"] == "denied"
