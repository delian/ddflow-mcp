"""The pre_tool guard reads Copilot's camelCase tool call (B58701daed4).

Copilot's `preToolUse` names the tool `toolName` and its arguments `toolArgs`, not
`tool_input`, so the lease-glob and forbidden-command checks saw no path and no command.

NO RECORDED PAYLOAD EXISTS: every payload here is built from GitHub's documentation. The hooks
reference types `toolArgs` as `unknown`; the "Copilot CLI hooks" tutorial calls it a JSON string
(and reads `command` from it); the local-test example of "use hooks" passes an object. Both are
covered. The argument key of the file tools (`path`) is not documented. The tool names `bash`,
`view`, `create`, `edit`, `grep`, `glob` were recorded offered by the CLI
(`probes/agents/copilot/out/p20-offered-tools.json`).
"""

from __future__ import annotations

import io
import json

import pytest

from ddflow.api import setup as AS
from ddflow.services.swarm import lanehooks_check as CK

SHAPES = {"object": lambda args: args, "json_string": json.dumps}


@pytest.fixture(params=sorted(SHAPES))
def shape(request):
    return SHAPES[request.param]


def _payload(tool, args, cwd="/x"):
    return {"sessionId": "s", "timestamp": 1, "cwd": cwd, "toolName": tool, "toolArgs": args}


def _run(repo, tool, args):
    return AS.hooks(
        repo,
        action="run",
        event="pre_tool",
        harness="copilot",
        agent="lane-1",
        stdin=json.dumps(_payload(tool, args, str(repo))),
    ).data


@pytest.mark.parametrize("tool", ["create", "edit", "str_replace_editor"])
def test_a_write_tool_names_its_path(shape, tool):
    assert CK.paths_of(_payload(tool, shape({"path": "src/b.py"}))) == ["src/b.py"]


@pytest.mark.parametrize("tool", ["view", "grep", "glob", "some-server-tool"])
def test_a_tool_that_does_not_write_names_no_path(shape, tool):
    """A flat-list hook has no matcher, so every call arrives: judging a read would refuse it,
    and under a lazy lease would lock the file it only read. A tool not known to write is not
    judged either, as under Claude's write matcher (`claudehooks.WRITE_MATCHER`)."""
    assert CK.paths_of(_payload(tool, shape({"path": "src/b.py"}))) == []


def test_the_editor_view_command_is_a_read(shape):
    args = shape({"command": "view", "path": "src/b.py"})
    assert CK.paths_of(_payload("str_replace_editor", args)) == []


PATCH = """*** Begin Patch
*** Add File: new.py
+x
*** Update File: src/b.py
*** Move to: src/c.py
@@
-*** Update File: not/a/header.py
*** Delete File: old.py
*** End Patch
"""
NAMED = ["new.py", "src/b.py", "src/c.py", "old.py"]


@pytest.mark.parametrize(
    "args",
    [PATCH, {"input": PATCH}, json.dumps({"patch": PATCH}), PATCH.replace("\n", "\r\n")],
    ids=["text", "object", "json_string", "crlf"],
)
def test_apply_patch_names_the_files_of_its_headers(args):
    """The patch grammar and the argument shape are NOT documented by GitHub and not recorded."""
    assert CK.paths_of(_payload("apply_patch", args)) == NAMED


def test_patch_text_outside_apply_patch_names_nothing():
    assert CK.paths_of(_payload("edit", PATCH)) == []


@pytest.mark.parametrize(
    "args",
    ["not a patch", "[1]", '"x"', "", None, 7, [], "[" * 100_000],
    ids=["text", "list", "string", "empty", "none", "number", "array", "deep"],
)
def test_unreadable_arguments_name_nothing(args):
    assert CK.paths_of(_payload("edit", args)) == []


def test_the_door_judges_a_write_outside_the_lease(repo, monkeypatch, shape):
    """Copilot has no deny reply yet (B45a30e9b94), so the verdict reaches only the note."""
    monkeypatch.setattr(CK, "_mine", lambda repo, agent: (["src/a.py"], []))
    data = _run(repo, "edit", shape({"path": str(repo / "src/b.py")}))
    assert data["result"] in ("denied", "not enforceable")
    assert "outside the item's lease globs" in data["note"]


def test_the_door_allows_a_write_inside_the_lease(repo, monkeypatch, shape):
    monkeypatch.setattr(CK, "_mine", lambda repo, agent: (["src/a.py"], []))
    data = _run(repo, "edit", shape({"path": str(repo / "src/a.py")}))
    assert data["result"] == "allowed"


def test_configured_writer_reaches_project_lease_check(repo, monkeypatch, shape):
    monkeypatch.setenv("DDFLOW_LOCKS_WRITE_TOOLS", '["FixtureWriter"]')
    checked = []

    def verdict(repo, agent, paths, cwd, **kwargs):
        checked.extend(paths)
        return 0, ""

    monkeypatch.setattr(CK, "verdict", verdict)
    data = _run(repo, "FixtureWriter", shape({"path": "fixtures/sample.txt"}))

    assert data["result"] == "allowed"
    assert checked == ["fixtures/sample.txt"]


def test_configured_writer_reaches_lane_lease_check(repo, monkeypatch):
    monkeypatch.setenv("DDFLOW_LOCKS_WRITE_TOOLS", '["FixtureWriter"]')
    checked = []

    def verdict(root, agent, paths, cwd, worktree):
        checked.extend(paths)
        return 0, ""

    monkeypatch.setattr(CK, "verdict", verdict)
    payload = _payload("FixtureWriter", {"path": "fixtures/sample.txt"}, str(repo))
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))

    assert CK.main(["--repo", str(repo), "--agent", "lane-1"]) == 0
    assert checked == ["fixtures/sample.txt"]


def test_the_door_judges_a_forbidden_command(repo, shape):
    data = _run(repo, "bash", shape({"command": "git push origin main"}))
    assert data["result"] in ("denied", "not enforceable")
    assert "git push" in data["note"]


def test_the_door_allows_an_ordinary_command(repo, shape):
    assert _run(repo, "bash", shape({"command": "git status"}))["result"] == "allowed"


def test_the_lane_check_refuses_a_camel_case_write(repo, monkeypatch, capsys, shape):
    monkeypatch.setattr(CK, "_mine", lambda repo, agent: (["src/a.py"], []))
    stdin = json.dumps(_payload("create", shape({"path": "src/b.py"}), str(repo)))
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    assert CK.main(["--repo", str(repo), "--agent", "lane-1"]) == CK.REFUSE
    assert "outside the item's lease globs" in capsys.readouterr().err


def _grok_payload(tool, tool_input, cwd="/x"):
    return {
        "hookEventName": "PreToolUse",
        "sessionId": "s-1",
        "cwd": cwd,
        "workspaceRoot": cwd,
        "toolName": tool,
        "toolInput": tool_input,
    }


def _run_grok(repo, tool, tool_input):
    return AS.hooks(
        repo,
        action="run",
        event="pre_tool",
        harness="grok",
        agent="lane-1",
        stdin=json.dumps(_grok_payload(tool, tool_input, str(repo))),
    ).data


@pytest.mark.parametrize("tool", ["Write", "Edit", "create_file"])
def test_grok_write_tool_names_its_path(tool):
    assert CK.paths_of(_grok_payload(tool, {"file_path": "src/b.py"})) == ["src/b.py"]


@pytest.mark.parametrize("tool", ["Read", "View", "Grep", "Glob", "read_file"])
def test_grok_read_tool_names_no_path(tool):
    assert CK.paths_of(_grok_payload(tool, {"file_path": "src/b.py"})) == []


def test_grok_door_refuses_write_outside_the_lease(repo, monkeypatch):
    monkeypatch.setattr(CK, "_mine", lambda repo, agent: (["src/a.py"], []))
    data = _run_grok(repo, "Write", {"file_path": str(repo / "src/b.py")})
    assert data["result"] == "denied"
    assert "outside the item's lease globs" in data["note"]
    assert json.loads(data["stdout"]) == {"decision": "deny", "reason": data["note"]}


def test_grok_door_allows_write_inside_the_lease(repo, monkeypatch):
    monkeypatch.setattr(CK, "_mine", lambda repo, agent: (["src/a.py"], []))
    data = _run_grok(repo, "Write", {"file_path": str(repo / "src/a.py")})
    assert data["result"] == "allowed"


def test_grok_door_refuses_forbidden_command(repo):
    data = _run_grok(repo, "Bash", {"command": "git push origin main"})
    assert data["result"] == "denied"
    assert "git push" in data["note"]
    assert json.loads(data["stdout"]) == {"decision": "deny", "reason": data["note"]}


def test_grok_door_allows_ordinary_command(repo):
    assert _run_grok(repo, "Bash", {"command": "git status"})["result"] == "allowed"


def test_grok_lane_check_refuses_tool_input_write(repo, monkeypatch, capsys):
    monkeypatch.setattr(CK, "_mine", lambda repo, agent: (["src/a.py"], []))
    stdin = json.dumps(_grok_payload("Edit", {"file_path": "src/b.py"}, str(repo)))
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    assert CK.main(["--repo", str(repo), "--agent", "lane-1"]) == CK.REFUSE
    assert "outside the item's lease globs" in capsys.readouterr().err


def test_write_tool_cannot_bypass_with_command_view():
    assert CK.paths_of(_grok_payload("Write", {"file_path": "src/b.py", "command": "view"})) == [
        "src/b.py"
    ]
    assert CK.paths_of(
        {"tool_name": "Write", "tool_input": {"file_path": "src/b.py", "command": "view"}}
    ) == ["src/b.py"]
