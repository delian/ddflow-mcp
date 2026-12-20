"""One table of harness hooks (B-uni-hooks.1-table).

The session-start, pre-compact and prompt hooks were described three times: `hooks
install/uninstall --claude/--gemini` (api/setup), `adopt` (prompt hooks only) and
`launchers.check_settings` (which markers count as ddflow's), and each re-derived the
event, marker, settings file, matcher and refresh flag by hand. `claudehooks.HOOKS` is the
one table they all read now.

The pins below were written against the code BEFORE the table and must stay true after
it: the exact command each hook writes, where it goes, the install/uninstall messages and
the status lines. The one difference is bug Ba0febd9946: the PreCompact install message
said "every operator prompt is recorded".
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from hook_support import recorded_paths

from ddflow.api import setup as API
from ddflow.services import adopt as A
from ddflow.services import claudehooks as CH
from ddflow.services import enforce as E
from ddflow.services import harnessreg as HR
from ddflow.services import launchers as LA

CLAUDE = ".claude/settings.json"
GEMINI = ".gemini/settings.json"
GUARD = (
    "commands an agent is told never to run (pkill, git stash, git push, force flags) are "
    "refused before they run, and a file write outside its lease ([hooks].forbidden_commands "
    "and [locks].mode)"
)


def _old_lines() -> dict[str, str]:
    """The command lines the table installs: the shared `hooks run <event> --harness <id>`
    (the per-event subcommands they replaced stay as aliases; see test_hook_lines_migrate)."""
    return {
        "session-start": E.command_line(
            "hooks run session_start --harness claude", refresh="ddflow hooks install --claude"
        ),
        "pre-compact": E.command_line(
            "hooks run pre_compact --harness claude", refresh="ddflow hooks install --claude"
        )
        + " || true",
        "prompt-claude": E.command_line(
            "hooks run prompt --harness claude", refresh="ddflow hooks install --claude"
        )
        + " || true",
        "pre-tool": E.command_line(
            "hooks run pre_tool --harness claude", refresh="ddflow hooks install --claude"
        )
        + " || true",
        "stop": E.command_line(
            "hooks run stop --harness claude", refresh="ddflow hooks install --claude"
        )
        + " || true",
        "session-end": E.command_line(
            "hooks run session_end --harness claude", refresh="ddflow hooks install --claude"
        )
        + " || true",
        "pre-compact-gemini": E.command_line(
            "hooks run pre_compact --harness gemini", refresh="ddflow hooks install --gemini"
        )
        + " || true",
        "session-end-gemini": E.command_line(
            "hooks run session_end --harness gemini", refresh="ddflow hooks install --gemini"
        )
        + " || true",
        "pre-tool-gemini": E.command_line(
            "hooks run pre_tool --harness gemini", refresh="ddflow hooks install --gemini"
        )
        + " || true",
        "prompt-gemini": E.command_line(
            "hooks run prompt --harness gemini", refresh="ddflow hooks install --gemini"
        )
        + " || true",
    }


def _expected_files() -> dict[str, dict]:
    old = _old_lines()

    def cmd(c: str) -> dict:
        return {"type": "command", "command": c}

    return {
        CLAUDE: {
            "hooks": {
                "SessionStart": [
                    {
                        "matcher": "startup|resume|clear|compact",
                        "hooks": [cmd(old["session-start"])],
                    }
                ],
                "PreCompact": [{"hooks": [cmd(old["pre-compact"])]}],
                # synchronous since P-agent-parity.continuation: its block reply must reach Claude
                "Stop": [{"hooks": [cmd(old["stop"])]}],
                "SessionEnd": [{"hooks": [{**cmd(old["session-end"]), "timeout": 30}]}],
                "UserPromptSubmit": [{"hooks": [cmd(old["prompt-claude"])]}],
                "PreToolUse": [{"matcher": CH.PRETOOL_MATCHER, "hooks": [cmd(old["pre-tool"])]}],
            }
        },
        GEMINI: {
            "hooks": {
                "BeforeAgent": [{"hooks": [cmd(old["prompt-gemini"])]}],
                "PreCompress": [{"hooks": [cmd(old["pre-compact-gemini"])]}],
                "BeforeTool": [
                    {"matcher": CH.GEMINI_PRETOOL_MATCHER, "hooks": [cmd(old["pre-tool-gemini"])]}
                ],
                "SessionEnd": [{"hooks": [{**cmd(old["session-end-gemini"]), "timeout": 30_000}]}],
            }
        },
    }


def _unstamped(command: str) -> str:
    """The command line inside the stamped region every ddflow hook command is written as
    (B-uni-compat-artifacts.4): the stamp is asserted here, the pins below are about the line."""
    lines = command.rstrip("\n").split("\n")
    assert lines[0].startswith("# ddflow:begin hooks/") and " fmt=" in lines[0], command
    assert lines[-1].startswith("# ddflow:end hooks/"), command
    return "\n".join(lines[1:-1])


def _read(repo: Path, rel: str) -> dict:
    data = json.loads((repo / rel).read_text("utf-8"))
    for groups in data.get("hooks", {}).values():
        for group in groups:
            for hook in group["hooks"]:
                if "# ddflow:begin" in hook["command"]:
                    hook["command"] = _unstamped(hook["command"])
    return data


def test_install_writes_the_pinned_commands_events_and_matchers(repo: Path) -> None:
    out = API.hooks(repo, action="install", claude=True, gemini=True)
    assert out.exit == 0, out.data
    for rel, want in _expected_files().items():
        assert _read(repo, rel) == want, rel


def test_install_and_uninstall_messages_are_pinned(repo: Path) -> None:
    c, g = repo / CLAUDE, repo / GEMINI
    note = E.redirect_note(_old_lines()["session-start"])
    want = [
        f"added a SessionStart hook to {c}: every session starts with the ddflow brief",
        *([note] if note else []),
        # Ba0febd9946: this line used to say "every operator prompt is recorded".
        f"added a PreCompact hook to {c}: the session's state is recorded before every compaction",
        f"added a Stop hook to {c}: what the session is doing is recorded after each turn, "
        "and ddflow decides whether it continues ([continuation])",
        f"added a SessionEnd hook to {c}: the session's end is recorded with what it was doing",
        f"added a UserPromptSubmit hook to {c}: every operator prompt is recorded",
        f"added a PreToolUse hook to {c}: {GUARD}",
        f"added a BeforeAgent hook to {g}: every operator prompt is recorded",
        f"added a PreCompress hook to {g}: the session's state is recorded before every compaction",
        f"added a BeforeTool hook to {g}: {GUARD}",
        f"added a SessionEnd hook to {g}: the session's end is recorded with what it was doing",
    ]
    assert API.hooks(repo, action="install", claude=True, gemini=True).data["message"] == "\n".join(
        want
    )
    again = [
        f"the ddflow SessionStart hook is already in {c}",
        *([note] if note else []),
        f"the ddflow PreCompact hook is already in {c}",
        f"the ddflow Stop hook is already in {c}",
        f"the ddflow SessionEnd hook is already in {c}",
        f"the ddflow UserPromptSubmit hook is already in {c}",
        f"the ddflow PreToolUse hook is already in {c}",
        f"the ddflow BeforeAgent hook is already in {g}",
        f"the ddflow PreCompress hook is already in {g}",
        f"the ddflow BeforeTool hook is already in {g}",
        f"the ddflow SessionEnd hook is already in {g}",
    ]
    assert API.hooks(repo, action="install", claude=True, gemini=True).data["message"] == "\n".join(
        again
    )
    gone = [
        f"removed the ddflow SessionStart hook from {c}",
        f"removed the ddflow PreCompact hook from {c}",
        f"removed the ddflow Stop hook from {c}",
        f"removed the ddflow SessionEnd hook from {c}",
        f"removed the ddflow UserPromptSubmit hook from {c}",
        f"removed the ddflow PreToolUse hook from {c}",
        f"removed the ddflow BeforeAgent hook from {g}",
        f"removed the ddflow PreCompress hook from {g}",
        f"removed the ddflow BeforeTool hook from {g}",
        f"removed the ddflow SessionEnd hook from {g}",
    ]
    assert API.hooks(repo, action="uninstall", claude=True, gemini=True).data[
        "message"
    ] == "\n".join(gone)
    assert _read(repo, CLAUDE) == {} and _read(repo, GEMINI) == {}
    none = [
        f"no ddflow SessionStart hook in {c}",
        f"no ddflow PreCompact hook in {c}",
        f"no ddflow Stop hook in {c}",
        f"no ddflow SessionEnd hook in {c}",
        f"no ddflow UserPromptSubmit hook in {c}",
        f"no ddflow PreToolUse hook in {c}",
        f"no ddflow BeforeAgent hook in {g}",
        f"no ddflow PreCompress hook in {g}",
        f"no ddflow BeforeTool hook in {g}",
        f"no ddflow SessionEnd hook in {g}",
    ]
    assert API.hooks(repo, action="uninstall", claude=True, gemini=True).data[
        "message"
    ] == "\n".join(none)


def test_only_the_named_harness_is_touched(repo: Path) -> None:
    API.hooks(repo, action="install", gemini=True)
    assert not (repo / CLAUDE).exists()
    assert _read(repo, GEMINI) == _expected_files()[GEMINI]
    API.hooks(repo, action="install", claude=True)
    assert _read(repo, CLAUDE) == _expected_files()[CLAUDE]


def test_status_lines_are_pinned(repo: Path) -> None:
    before = API.hooks(repo, action="status").data["message"]
    assert (
        "Claude Code SessionStart hook: not installed (`ddflow hooks install --claude` puts "
        "the brief in every session)\n"
        "Claude Code PreCompact hook: not installed (`ddflow hooks install --claude`)\n"
        "Claude Code PreToolUse hook: not installed (`ddflow hooks install --claude` refuses "
        "pkill, git stash, git push and force flags before they run)\n"
        "prompt capture hook: Claude Code: not installed; Gemini CLI: not installed"
    ) in before
    API.hooks(repo, action="install", claude=True, gemini=True)
    after = API.hooks(repo, action="status")
    assert (
        "Claude Code SessionStart hook: installed\n"
        "Claude Code PreCompact hook: installed\n"
        "Claude Code PreToolUse hook: installed\n"
        "prompt capture hook: Claude Code: installed; Gemini CLI: installed"
    ) in after.data["message"]
    assert after.data["session_hook"] is True


def test_status_says_unknown_for_a_settings_file_it_cannot_parse(repo: Path) -> None:
    (repo / ".claude").mkdir()
    (repo / CLAUDE).write_text("{not json", "utf-8")
    msg = API.hooks(repo, action="status").data["message"]
    assert "Claude Code SessionStart hook: UNKNOWN -- " in msg
    assert "Claude Code PreCompact hook: UNKNOWN -- " in msg
    assert "prompt capture hook: Claude Code: UNKNOWN -- " in msg
    assert "Gemini CLI: not installed" in msg


def test_status_label_follows_the_default_harness(repo: Path, monkeypatch) -> None:
    """Bug B-setup-hooks-status-claude-label: the SessionStart/PreCompact/PreToolUse label
    follows `HR.default_id()` rather than hard-coding 'Claude Code', and a non-claude
    default harness neither crashes (no KeyError for hooks it lacks) nor shows Claude's
    name."""
    monkeypatch.setattr(HR, "default_id", lambda: "gemini")
    msg = API.hooks(repo, action="status").data["message"]
    assert "Gemini CLI SessionStart hook: " in msg
    assert "Gemini CLI PreCompact hook: " in msg
    assert "Gemini CLI PreToolUse hook: " in msg
    assert "Claude Code SessionStart hook" not in msg
    assert "Claude Code PreCompact hook" not in msg
    assert "Claude Code PreToolUse hook" not in msg


def test_adopt_writes_the_same_prompt_hooks_as_hooks_install(repo: Path) -> None:
    msgs = A._install_prompt_hooks(repo, ["claude", "gemini"])
    assert msgs == [
        f"added a UserPromptSubmit hook to {repo / CLAUDE}: every operator prompt is recorded",
        f"added a BeforeAgent hook to {repo / GEMINI}: every operator prompt is recorded",
    ]
    files = _expected_files()
    assert _read(repo, CLAUDE) == {
        "hooks": {"UserPromptSubmit": files[CLAUDE]["hooks"]["UserPromptSubmit"]}
    }
    assert _read(repo, GEMINI) == {"hooks": {"BeforeAgent": files[GEMINI]["hooks"]["BeforeAgent"]}}
    # an agent with a hook WRITER but no table row gets its prompt hook too
    # (B-cursor-adopt-skips-hooks): only the prompt event, nothing else ddflow can write
    codex = A._install_prompt_hooks(repo, ["codex"])
    assert len(codex) == 1 and "prompt" in codex[0]
    assert A._install_prompt_hooks(repo, ["no-such-agent"]) == []


def test_adopt_reports_an_unparseable_settings_file_and_goes_on(repo: Path) -> None:
    (repo / ".claude").mkdir()
    (repo / CLAUDE).write_text("{not json", "utf-8")
    msgs = A._install_prompt_hooks(repo, ["claude", "gemini"])
    assert msgs[0].startswith("prompt hook not installed: ")
    assert (
        msgs[1] == f"added a BeforeAgent hook to {repo / GEMINI}: every operator prompt is recorded"
    )


# --- the table itself ------------------------------------------------------------------


def test_the_table_names_every_harness_hook_once() -> None:
    keys = [(h.agent, h.name) for h in CH.HOOKS]
    assert keys == [
        ("claude", "session-start"),
        ("claude", "pre-compact"),
        ("claude", "stop"),
        ("claude", "session-end"),
        ("claude", "prompt"),
        ("claude", "pre-tool"),
        ("gemini", "prompt"),
        ("gemini", "pre-compact"),
        ("gemini", "pre-tool"),
        ("gemini", "session-end"),
    ]
    assert len({(h.file, h.event) for h in CH.HOOKS}) == len(CH.HOOKS)
    for h in CH.HOOKS:
        # The marker is the subcommand the hook runs: `ddflow hooks <name>`.
        assert h.marker == f"hooks {h.name}"
        assert CH.spec(h.agent, h.name) is h
    assert CH.MARKER == CH.spec("claude", "session-start").marker
    assert CH.PRECOMPACT_MARKER == CH.spec("claude", "pre-compact").marker
    assert CH.PROMPT_MARKER == CH.spec("claude", "prompt").marker
    assert CH.GEMINI_SETTINGS == CH.spec("gemini", "prompt").file


def test_an_unknown_hook_timeout_unit_is_rejected() -> None:
    with pytest.raises(HR.DescriptorError, match="timeout_unit"):
        HR._validate_hooks(HR.Hooks("gemini", timeout_unit="minutes"), "test")


@pytest.mark.parametrize("h", CH.HOOKS, ids=lambda h: f"{h.agent}-{h.name}")
def test_launchers_recognise_every_table_hook_with_a_dead_launcher(repo: Path, h) -> None:
    line = CH.command(h)
    for p in recorded_paths(line):
        line = line.replace(p, "/nonexistent-ddflow-venv" + p)
    assert recorded_paths(line), "the line records no launcher, so this proves nothing"
    CH.install(repo, line, event=h.event, marker=h.marker, matcher=h.matcher, rel=h.file)
    found = LA.check_settings(repo)
    assert len(found) == 1, found
    assert h.file in found[0].where


def test_gemini_before_tool_matcher_is_the_documented_tool_names(repo: Path) -> None:
    """Gemini's built-in shell and file-writing tools (tools reference); its BeforeTool matcher
    is a regex on the tool name (hooks reference). A literal, not the constant under test."""
    API.hooks(repo, action="install", gemini=True)
    groups = _read(repo, GEMINI)["hooks"]["BeforeTool"]
    assert [g["matcher"] for g in groups] == ["run_shell_command|write_file|replace"]
    assert "timeout" not in groups[0]["hooks"][0]  # Gemini's default (60000 ms) applies
    assert "hooks run pre_tool --harness gemini" in groups[0]["hooks"][0]["command"]


def _gemini_pre_tool(repo: Path, tool: str, tool_input: dict) -> tuple[int, dict]:
    import os
    import subprocess
    import sys

    root = str(Path(__file__).resolve().parents[1])
    p = subprocess.run(
        [
            sys.executable,
            "-m",
            "ddflow",
            "--repo",
            str(repo),
            "hooks",
            "run",
            "pre_tool",
            "--harness",
            "gemini",
        ],
        input=json.dumps({"session_id": "s", "tool_name": tool, "tool_input": tool_input}),
        capture_output=True,
        text=True,
        cwd=repo,
        timeout=120,
        env={**os.environ, "PYTHONPATH": root, "DDFLOW_HOOKS_ALLOW": ""},
    )
    return p.returncode, json.loads(p.stdout.strip().splitlines()[-1])


def test_gemini_pre_tool_hook_denies_a_forbidden_shell_command_in_geminis_reply_shape(
    repo: Path,
) -> None:
    """The installed BeforeTool hook runs this handler; a deny is exit 0 plus the documented
    {"decision": "deny", "reason"} on stdout, so the hook line's `|| true` cannot swallow it.
    Handler behaviour only: a real Gemini honouring it was NOT observed."""
    code, reply = _gemini_pre_tool(repo, "run_shell_command", {"command": "git stash"})
    assert code == 0
    assert reply["decision"] == "deny" and "git stash" in reply["reason"]
