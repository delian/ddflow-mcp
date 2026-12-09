"""The Antigravity pre-tool guard reads `toolCall.args` and answers a refusal (B-hook-deny-antigravity-payload).

The payload shape (`toolCall.name`, `toolCall.args`, the `CommandLine` key of `run_command`) and
the reply field (`decision` = "deny", `reason`) are read from https://antigravity.google/docs/hooks
(2026-12-04). The page shows no deny example and no exit-code rule, and nothing here observed a
live client refusing: the descriptor marks the reply unverified, so only what ddflow PRINTS is pinned.
Every mapping is descriptor data (`[hooks.fields] args/command`, `[hooks] shell_tools`).
"""

from __future__ import annotations

import json
from pathlib import Path

from ddflow.api import setup as AS
from ddflow.services import harnessreg as HR
from ddflow.services import hookio

PUSH = {
    "conversationId": "c1",
    "hookEventName": "PreToolUse",
    "toolCall": {"id": "t1", "name": "run_command", "args": {"CommandLine": "git push"}},
}


def _run(repo, payload):
    return AS.hooks(
        repo,
        action="run",
        event="pre_tool",
        harness="antigravity",
        agent="lane-1",
        stdin=json.dumps({"cwd": str(repo), **payload}),
    ).data


def test_a_forbidden_command_in_toolcall_args_is_denied_with_the_decision_reply(repo):
    data = _run(repo, PUSH)
    assert data["result"] == "denied"
    assert json.loads(data["stdout"]) == {"decision": "deny", "reason": data["note"]}


def test_an_ordinary_command_is_allowed(repo):
    payload = json.loads(json.dumps(PUSH).replace("git push", "git status"))
    assert _run(repo, payload)["result"] == "allowed"


def test_the_descriptor_states_the_reply_is_not_observed_to_block():
    h = HR.get("antigravity")
    assert h.hooks.deny == "decision_deny"
    assert h.hooks.fields["args"] == ("toolCall.args",)
    fact = h.facts["hooks.emitter"]
    assert fact["s"] == "unverified" and "not observed" in fact["note"]
    assert not hookio.native_door(hookio.plan_for("antigravity").deny_dialect, h.facts)


def test_a_nested_read_outside_the_lease_is_allowed_and_a_write_is_not(repo, monkeypatch):
    from ddflow.services.swarm import lanehooks_check as CK

    monkeypatch.setattr(CK, "_mine", lambda repo, agent: (["src/a.py"], []))
    args = {"path": str(repo / "src/b.py")}
    read = {"toolCall": {"name": "read_file", "args": args}}
    assert _run(repo, read)["result"] == "allowed"
    # The write tool names are undocumented; a name outside the descriptors read tools is judged like a write.
    write = {"toolCall": {"name": "write_to_file", "args": args}}
    assert _run(repo, write)["result"] == "denied"


def test_the_fieldmap_engine_accepts_the_antigravity_fields_table():
    from ddflow.services.engines import fieldmap

    fm = fieldmap.from_table(
        {k: list(v) for k, v in HR.get("antigravity").hooks.fields.items()}, "antigravity"
    )
    assert fm.args == ("toolCall.args",) and fm.command == ("CommandLine",)


FIXTURE = Path(__file__).parent / "fixtures/harness/antigravity-pre-tool-write-file.json"


def _recorded(repo):
    """The recorded PreToolUse payload of a file write (agy 1.5.13), its scratch root moved to `repo`.
    Nothing but the root is edited: the tool name and the path key stay as recorded."""
    text = json.dumps(json.loads(FIXTURE.read_text())["payload"])
    return json.loads(text.replace("/scratch/project", str(repo)))


def test_the_recorded_write_file_call_is_judged_by_its_path_key(repo, monkeypatch):
    """B-antigravity-write-path-keys: the recorded call is `write_file` with `args.Path` (capital P),
    a key outside `PATH_KEYS`; it must reach the lease check, not pass unjudged."""
    from ddflow.services.swarm import lanehooks_check as CK

    p = _recorded(repo)
    assert p["toolCall"]["name"] == "write_file"
    assert list(p["toolCall"]["args"]) == ["Content", "Path"]  # as recorded
    monkeypatch.setattr(CK, "_mine", lambda repo, agent: (["src/a.py"], []))
    assert _run(repo, p)["result"] == "denied"
    monkeypatch.setattr(CK, "_mine", lambda repo, agent: (["hello.txt"], []))
    assert _run(repo, p)["result"] == "allowed"


def test_the_write_tool_and_its_key_are_descriptor_data():
    assert HR.get("antigravity").hooks.write_paths == {"write_file": ("Path",)}


def test_the_guard_follows_the_descriptor_table(repo, monkeypatch):
    """Perturb the descriptor's table: with no entry the recorded call is not judged, and a
    table naming another key judges that key. The guard holds no tool or key of its own."""
    import dataclasses

    from ddflow.services.swarm import lanehooks_check as CK

    monkeypatch.setattr(CK, "_mine", lambda repo, agent: (["src/a.py"], []))
    real = hookio.plan_for("antigravity")
    p = _recorded(repo)

    def with_table(table):
        monkeypatch.setattr(
            hookio, "plan_for", lambda h: dataclasses.replace(real, write_paths=table)
        )

    with_table({})
    assert _run(repo, p)["result"] == "allowed"
    with_table({"write_file": ("Content",)})
    assert _run(repo, p)["result"] == "denied"  # "hi" is outside the lease
    with_table({"other_tool": ("Path",)})
    assert _run(repo, p)["result"] == "allowed"  # write_file is no longer in the table
    other = _recorded(repo)
    other["toolCall"]["name"] = "other_tool"
    assert _run(repo, other)["result"] == "denied"  # the table now names other_tool and its key
    with_table({"write_file": ("TargetFile",)})
    assert _run(repo, p)["result"] == "allowed"  # the recorded Path is no longer a path key


def test_a_descriptor_read_tool_is_not_judged_as_a_write(repo, monkeypatch):
    """`[hooks] read_tools` extends the common read-tool list: the recorded call, once its tool is
    declared a read tool, is allowed; the same call with no declaration is denied."""
    import dataclasses

    from ddflow.services.swarm import lanehooks_check as CK

    monkeypatch.setattr(CK, "_mine", lambda repo, agent: (["src/a.py"], []))
    real = hookio.plan_for("antigravity")
    assert real.read_tools == ()  # the recording names no Antigravity read tool: none is declared
    p = _recorded(repo)
    assert _run(repo, p)["result"] == "denied"
    monkeypatch.setattr(
        hookio, "plan_for", lambda h: dataclasses.replace(real, read_tools=("Write_File",))
    )
    assert _run(repo, p)["result"] == "allowed"


def test_the_loader_reads_read_tools_and_write_paths_from_a_descriptor():
    """The descriptor keys reach the parsed harness, so a misspelled or dropped key fails here."""
    text = (Path(HR.__file__).parent.parent / "harnesses/antigravity.toml").read_text()
    text = text.replace("[hooks.fields]", 'read_tools = ["peek_file"]\n\n[hooks.fields]', 1)
    text = text.replace('write_file = ["Path"]', 'write_file = ["Path"]\nsave = ["Target"]', 1)
    h = HR.parse(text, "antigravity")
    assert h.hooks.read_tools == ("peek_file",)
    assert h.hooks.write_paths == {"write_file": ("Path",), "save": ("Target",)}


def test_a_write_tool_is_matched_to_the_table_ignoring_case(repo, monkeypatch):
    """Read tools are matched case-insensitively; the write-path table must be too, or a tool
    named `Write_File` loses the guard (its `Path` key is outside the common keys)."""
    from ddflow.services.swarm import lanehooks_check as CK

    monkeypatch.setattr(CK, "_mine", lambda repo, agent: (["src/a.py"], []))
    p = _recorded(repo)
    p["toolCall"]["name"] = "Write_File"
    assert _run(repo, p)["result"] == "denied"
