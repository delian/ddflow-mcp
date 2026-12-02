"""Wire the write-time lease check into the project hook (LK-write-hook-wire).

The project door's pre-tool hook used to register `matcher = "Bash"` only, so it fired
for no file write: an Edit or Write on a file another agent's lease covers slipped through
to the commit-time check. The matcher must name the write tools, and the refusal must name
the holder and the options (wait, open a task) a D-lock-lifecycle-answers
refusal promises. The check is turned by `[locks].mode = enforce|log|off`.
"""

from __future__ import annotations

import json
import re

from ddflow.api import setup as AS
from ddflow.services import claudehooks as CH
from ddflow.services.swarm import lanehooks as LH
from ddflow.services.swarm import lanehooks_check as CK


def test_claude_pretool_matcher_covers_the_write_tools():
    """The pre-tool hook must fire for Edit/Write/MultiEdit/NotebookEdit, not just Bash."""
    matcher = CH.spec("claude", "pre-tool").matcher
    for tool in ("Bash", "Edit", "Write", "MultiEdit", "NotebookEdit"):
        assert tool in matcher.split("|"), matcher


def test_configured_writer_reaches_both_claude_matchers(repo, tmp_path, monkeypatch):
    monkeypatch.setenv("DDFLOW_LOCKS_WRITE_TOOLS", '["Fixture.Save"]')
    spec = CH.spec("claude", "pre-tool")
    CH.install_spec(repo, spec)
    project = json.loads((repo / spec.file).read_text(encoding="utf-8"))
    lane = LH.prepare(repo, repo, tmp_path / "lane-home", "claude", "lane-1", git_fallback=False)
    assert isinstance(lane, LH.Prepared)
    private = json.loads(lane.files[0].read_text(encoding="utf-8"))

    for settings in (project, private):
        matcher = settings["hooks"]["PreToolUse"][0]["matcher"]
        assert re.fullmatch(matcher, "Edit")
        assert re.fullmatch(matcher, "Fixture.Save")
        assert not re.fullmatch(matcher, "FixtureXSave")
        assert not re.search(matcher, "OtherFixture.Save")


def test_verdict_names_the_holder_and_the_options(repo, monkeypatch):
    monkeypatch.setattr(CK, "_mine", lambda repo, agent: (["src/a.py"], []))
    monkeypatch.setattr(CK, "_holder", lambda repo, agent, rel: "agent-2")
    code, msg = CK.verdict(repo, "lane-1", ["src/b.py"], repo)
    assert code == CK.REFUSE
    assert "agent-2" in msg
    assert "ddflow wait" in msg
    assert "ddflow task add" in msg


def _write_stdin(repo, path="src/b.py"):
    return json.dumps({"tool_name": "Edit", "tool_input": {"file_path": path}, "cwd": str(repo)})


def test_mode_enforce_refuses_a_write_outside_the_lease(repo, monkeypatch):
    monkeypatch.setenv("DDFLOW_LOCKS_MODE", "enforce")
    monkeypatch.setattr(CK, "_mine", lambda repo, agent: (["src/a.py"], []))
    out = AS.hooks(
        repo,
        action="run",
        event="pre_tool",
        harness="claude",
        agent="lane-1",
        stdin=_write_stdin(repo),
    )
    assert out.data["result"] == "denied"
    assert "outside the item's lease globs" in out.data["stdout"]


def test_mode_log_allows_but_notes_the_refusal(repo, monkeypatch):
    monkeypatch.setenv("DDFLOW_LOCKS_MODE", "log")
    monkeypatch.setattr(CK, "_mine", lambda repo, agent: (["src/a.py"], []))
    out = AS.hooks(
        repo,
        action="run",
        event="pre_tool",
        harness="claude",
        agent="lane-1",
        stdin=_write_stdin(repo),
    )
    assert out.data["result"] == "logged"
    assert out.data["stdout"] == ""
    assert "outside the item's lease globs" in out.data["note"]


def test_mode_off_skips_the_lease_check(repo, monkeypatch):
    monkeypatch.setenv("DDFLOW_LOCKS_MODE", "off")
    monkeypatch.setattr(CK, "_mine", lambda repo, agent: (["src/a.py"], []))
    out = AS.hooks(
        repo,
        action="run",
        event="pre_tool",
        harness="claude",
        agent="lane-1",
        stdin=_write_stdin(repo),
    )
    assert out.data["result"] == "allowed"


def test_mode_log_still_refuses_a_forbidden_bash_command(repo, monkeypatch):
    """`[locks].mode` only tempers the lease-glob check: the independent
    `[hooks].forbidden_commands` refusal must still hold in `log` mode."""
    monkeypatch.setenv("DDFLOW_LOCKS_MODE", "log")
    out = AS.hooks(
        repo,
        action="run",
        event="pre_tool",
        harness="claude",
        agent="lane-1",
        stdin=json.dumps(
            {"tool_name": "Bash", "tool_input": {"command": "git stash"}, "cwd": str(repo)}
        ),
    )
    assert out.data["result"] == "denied"
    assert out.data["stdout"] != ""
