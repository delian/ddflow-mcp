"""The pre_tool guard answers each hook dialect with its own deny reply (B45a30e9b94).

NONE of these replies was observed to block a live client. Each shape is read from the vendor's
hook documentation (2026-12-01; the descriptor's `[facts."hooks.emitter"]` names the page),
so what is pinned here is what ddflow PRINTS, not what an agent does with it.
"""

from __future__ import annotations

import json

import pytest

from ddflow.api import harness as H
from ddflow.api import setup as AS
from ddflow.services import harnessreg as HR
from ddflow.services import hookio
from ddflow.services.swarm import lanehooks_check as CK


def _hook_specific(reason):
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def _decision_deny(reason):
    return {"decision": "deny", "reason": reason}


def _decision_block(reason):
    return {"decision": "block", "reason": reason}


def _permission(reason):
    return {"permissionDecision": "deny", "permissionDecisionReason": reason}


def _cursor(reason):
    return {"permission": "deny", "user_message": reason, "agent_message": reason}


def _json_context(reason):
    return {**_decision_deny(reason), **_hook_specific(reason)}


#: harness -> the reply its documentation asks for.
REPLIES = {
    "claude": _hook_specific,
    "codex": _hook_specific,
    "qwen": _hook_specific,
    "kimi": _hook_specific,
    "dsh": _hook_specific,
    "gemini": _json_context,
    "tabnine": _json_context,
    "vscode": _json_context,
    "grok": _decision_deny,
    "openhands": _decision_deny,
    "goose": _decision_block,
    # Devin and Vibe name their reply in the descriptor (`[hooks] deny`), not by the emitter.
    "devin": _decision_block,
    "vibe": _decision_deny,
    "antigravity": _decision_deny,
    "hermes": _decision_block,
    "copilot": _permission,
    "cursor": _cursor,
    "cline": lambda r: {"cancel": True, "errorMessage": r},
}
#: A hook ddflow can run but sends no deny reply for, and says so (`[hooks] deny = "none"`): no
#: reply found in the documentation (none now), no door reads stdout (kilo, opencode: a plugin).
UNENFORCED = {"kilo", "opencode"}
#: Refused by exit code 2, not by a reply (`[hooks] deny = "exit2"`): see test_hook_cline_windsurf_deny.
EXIT_ROUTE = {"windsurf"}


def test_every_hooked_agent_with_a_pre_tool_door_states_its_deny_dialect():
    """No silent gap: a descriptor names the deny reply it takes, or states `none`."""
    for h in HR.load():
        if hookio.plan_for(h.id) and "pre_tool" in h.hooks.events:
            dialect = h.hooks.deny or h.hooks.emitter
            assert dialect == "none" or dialect in hookio.DENY_REPLIES, h.id
            if h.id in UNENFORCED:
                assert h.hooks.deny == "none", h.id


def test_every_hooked_agent_is_either_answered_or_listed_as_unenforced():
    hooked = {h.id for h in HR.load() if hookio.plan_for(h.id) and "pre_tool" in h.hooks.events}
    assert hooked == set(REPLIES) | UNENFORCED | EXIT_ROUTE


def _expected(harness, reason):
    """The reply of ``harness``, with the nested block naming the agent's own pre-tool event."""
    expected = REPLIES[harness](reason)
    if "hookSpecificOutput" in expected:
        name = hookio.plan_for(harness).events["pre_tool"]
        expected["hookSpecificOutput"]["hookEventName"] = name
    return expected


@pytest.mark.parametrize("harness", sorted(REPLIES))
def test_the_deny_reply_has_the_documented_shape(harness):
    plan = hookio.plan_for(harness)
    out = hookio.emit_deny(plan, "pre_tool", "why")
    assert out is not None, f"{harness}: no deny reply"
    assert json.loads(out) == _expected(harness, "why")


@pytest.mark.parametrize("harness", sorted(UNENFORCED))
def test_an_agent_without_a_known_reply_is_not_claimed_blocked(harness):
    assert hookio.emit_deny(hookio.plan_for(harness), "pre_tool", "why") is None


#: harness -> a refused shell call in ITS payload shape (only those whose shell call is read).
PUSH = {
    "gemini": {"tool_name": "run_shell_command", "tool_input": {"command": "git push"}},
    "tabnine": {"tool_name": "run_shell_command", "tool_input": {"command": "git push"}},
    "copilot": {"toolName": "bash", "toolArgs": json.dumps({"command": "git push"})},
    "cursor": {"tool_name": "Shell", "tool_input": {"command": "git push"}},
}


def _run(repo, harness, payload):
    return AS.hooks(
        repo,
        action="run",
        event="pre_tool",
        harness=harness,
        agent="lane-1",
        stdin=json.dumps({"cwd": str(repo), "workspace_roots": [str(repo)], **payload}),
    ).data


@pytest.mark.parametrize("harness", sorted(PUSH))
def test_a_forbidden_command_gets_the_deny_reply_end_to_end(repo, harness):
    data = _run(repo, harness, PUSH[harness])
    assert data["result"] == "denied"
    reply = json.loads(data["stdout"])
    assert reply == _expected(harness, data["note"])


@pytest.mark.parametrize(
    ("harness", "neutral"), [("gemini", "{}"), ("copilot", ""), ("cursor", "{}")]
)
def test_an_ordinary_command_gets_the_neutral_reply(repo, harness, neutral):
    payload = json.loads(json.dumps(PUSH[harness]).replace("git push", "git status"))
    data = _run(repo, harness, payload)
    assert (data["result"], data["stdout"]) == ("allowed", neutral)


#: A read tool names a path too; where the hook has no matcher it arrives like a write.
READS = [
    ("gemini", "read_file", {"file_path": "src/b.py"}),
    ("gemini", "list_directory", {"path": "src"}),
    ("gemini", "grep_search", {"path": "src"}),
    ("cursor", "Read", {"file_path": "src/b.py"}),
    ("cursor", "Grep", {"path": "src"}),
    ("hermes", "search_files", {"path": "src"}),
]


@pytest.mark.parametrize(("harness", "tool", "args"), READS)
def test_a_read_outside_the_lease_is_not_refused(repo, monkeypatch, harness, tool, args):
    monkeypatch.setattr(CK, "_mine", lambda repo, agent: (["src/a.py"], []))
    data = _run(repo, harness, {"tool_name": tool, "tool_input": args})
    assert data["result"] == "allowed"


@pytest.mark.parametrize(
    ("harness", "tool"),
    [("gemini", "write_file"), ("gemini", "replace"), ("cursor", "Write"), ("cursor", "Delete")],
)
def test_a_write_outside_the_lease_is_refused(repo, monkeypatch, harness, tool):
    monkeypatch.setattr(CK, "_mine", lambda repo, agent: (["src/a.py"], []))
    args = {"file_path": str(repo / "src/b.py")}
    data = _run(repo, harness, {"tool_name": tool, "tool_input": args})
    assert data["result"] == "denied"
    assert "outside the item's lease globs" in data["stdout"]


def test_the_ladder_claims_no_blocking_that_was_not_shown():
    """A documented reply is not an observed refusal: the harness table does not upgrade."""
    for hid in ("gemini", "copilot", "cursor", "vscode", "grok", "openhands", "goose", "devin"):
        assert H.event_level(HR.get(hid), "pre_tool") != H.NATIVE, hid


@pytest.mark.parametrize(
    "harness", sorted(set(REPLIES) - {"claude", "codex", "qwen", "kimi", "dsh"})
)
def test_each_added_reply_is_recorded_as_not_shown_to_block(harness):
    fact = HR.get(harness).facts["hooks.emitter"]
    assert fact["s"] in ("documented", "unverified")
    assert "not observed" in fact["note"]


@pytest.mark.parametrize(
    ("harness", "recorded"),
    [("claude", True), ("copilot", False), ("devin", False), ("vibe", False)],
)
def test_only_a_reported_native_door_is_recorded_as_a_refusal(repo, monkeypatch, harness, recorded):
    """The session note says "Refused": not for a reply that was never shown to block."""
    from ddflow.services import forbidden as FB

    seen = []
    monkeypatch.setattr(FB, "record", lambda *a: seen.append(a))
    payload = PUSH.get(harness, {"tool_name": "Bash", "tool_input": {"command": "git push"}})
    assert _run(repo, harness, payload)["result"] == "denied"
    assert bool(seen) is recorded


def test_the_descriptor_deny_names_are_the_reply_table_and_none():
    assert HR.DENY_DIALECTS == set(hookio.DENY_REPLIES) | {"none"}


def test_a_misspelt_deny_dialect_is_refused_not_silently_unenforced():
    import dataclasses

    hk = dataclasses.replace(HR.get("devin").hooks, deny="decision_blok")
    with pytest.raises(HR.DescriptorError, match=r"hooks\.deny"):
        HR._validate_hooks(hk, "devin")


@pytest.mark.parametrize("harness", ["devin", "vibe"])
def test_a_named_harness_cannot_state_none(harness):
    assert HR.get(harness).hooks.deny not in ("", "none")


def test_a_stated_none_records_no_refusal_and_is_no_native_door(repo, monkeypatch):
    """The refusal record and the ladder read the effective dialect, as emit_deny does."""
    import dataclasses

    from ddflow.services import forbidden as FB

    base = HR.get("claude")
    copy = dataclasses.replace(base, hooks=dataclasses.replace(base.hooks, deny="none"))
    real = HR.get
    monkeypatch.setattr(HR, "get", lambda hid: copy if hid == "claude" else real(hid))
    seen = []
    monkeypatch.setattr(FB, "record", lambda *a: seen.append(a))
    payload = {"tool_name": "Bash", "tool_input": {"command": "git push"}}
    assert _run(repo, "claude", payload)["result"] == "not enforceable"
    assert seen == []
    assert H.event_level(copy, "pre_tool") != H.NATIVE
