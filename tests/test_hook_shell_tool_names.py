"""The `hooks run pre_tool` command guard judges the shell tools every descriptor declares and
`[hooks].shell_tools` names, not a fixed trio (B-hook-shell-tool-names)."""

from __future__ import annotations

import json

import pytest

from ddflow.api import setup as AS
from ddflow.services import harnessreg as HR

#: (harness, the tool name its shell tool carries): Hermes and OpenHands `terminal`, Vibe
#: `file_system.bash`. Goose, Devin and VS Code names are not verified, so none is declared.
SHELL_TOOLS = (("hermes", "terminal"), ("openhands", "terminal"), ("vibe", "file_system.bash"))


def _run(repo, harness, tool, command):
    stdin = {"cwd": str(repo), "tool_name": tool, "tool_input": {"command": command}}
    return AS.hooks(
        repo,
        action="run",
        event="pre_tool",
        harness=harness,
        agent="lane-1",
        stdin=json.dumps(stdin),
    ).data


@pytest.mark.parametrize(("harness", "tool"), SHELL_TOOLS)
def test_a_forbidden_command_through_the_agents_own_shell_tool_is_denied(repo, harness, tool):
    assert _run(repo, harness, tool, "git push origin main")["result"] == "denied"
    assert _run(repo, harness, tool, "git status")["result"] == "allowed"


@pytest.mark.parametrize(("harness", "tool"), SHELL_TOOLS)
def test_the_descriptor_declares_the_shell_tool(harness, tool):
    assert tool in HR.get(harness).hooks.shell_tools


def test_the_project_knob_names_a_shell_tool_the_hook_judges(repo):
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text('[hooks]\nshell_tools = ["Exec_It"]\n')
    assert _run(repo, "hermes", "exec_it", "git push origin main")["result"] == "denied"


def test_an_undeclared_tool_name_is_not_judged_as_a_shell(repo):
    assert _run(repo, "hermes", "exec_it", "git push origin main")["result"] == "allowed"


@pytest.mark.parametrize("harness", ["hermes", "openhands", "vibe", "goose", "devin", "vscode"])
@pytest.mark.parametrize("tool", ["bash", "Bash", "shell", "run_shell_command"])
def test_the_built_in_shell_tool_names_are_still_judged_for_every_harness(repo, harness, tool):
    assert _run(repo, harness, tool, "git push origin main")["result"] == "denied"
