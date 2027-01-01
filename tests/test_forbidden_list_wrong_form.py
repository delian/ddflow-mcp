"""A `[hooks]` command list written in the wrong form keeps the guard on and says so
(B-forbidden-commands-table-disables-guard).

A TOML table loaded as it stood: `{}` had no entry, so nothing was forbidden, and a table of
`allowed_commands` exempted its keys. Both loaded in silence. The wrong list is now read as the
built-in one; the rest of the config, the lease check included, stays as the project set it.
"""

from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _templates import installed_project

from ddflow.api import setup as AS
from ddflow.services import forbidden as FB
from ddflow.services.swarm import lanehooks_check as CK

WRONG = [
    "forbidden_commands = {}",
    "forbidden_commands = { git = true }",
    "forbidden_commands = 5",
    "forbidden_commands = [1]",
    'allowed_commands = { "pkill" = true }',
]


def _config(repo: Path, hooks: str) -> None:
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text(f"[hooks]\n{hooks}\n")


def _hook(repo: Path, tool: str, args: dict) -> tuple[str, str]:
    """What the Claude `pre_tool` hook answers: its verdict, and all it says."""
    payload = {"session_id": "s", "tool_name": tool, "tool_input": args, "cwd": str(repo)}
    out = AS.hooks(
        repo,
        action="run",
        event="pre_tool",
        harness="claude",
        agent="nobody",
        stdin=json.dumps(payload),
    )
    return out.data["result"], json.dumps(out.data)


@pytest.mark.parametrize("hooks", WRONG)
def test_a_list_in_the_wrong_form_keeps_the_guard_on(repo, hooks):
    _config(repo, hooks)

    cfg, why = FB.load_config(repo)

    assert why is not None and hooks.split()[0] in str(why), why
    assert FB.check("pkill -f x", cfg, cwd=repo) is not None


def test_only_the_wrong_list_is_replaced(repo):
    _config(repo, 'forbidden_commands = {}\nallowed_commands = ["pkill"]\nshell_tools = ["Run"]')

    cfg, why = FB.load_config(repo)

    assert why is not None
    assert cfg.hooks.shell_tools == ["Run"] and cfg.hooks.allowed_commands == ["pkill"]


@pytest.mark.parametrize("hooks", ["forbidden_commands = []", 'forbidden_commands = "killall"'])
def test_a_list_or_the_comma_form_is_read_as_written(repo, hooks):
    _config(repo, hooks)

    cfg, why = FB.load_config(repo)

    assert why is None
    assert FB.check("pkill -f x", cfg, cwd=repo) is None


def test_the_hook_says_so_and_still_checks_the_lease(repo):
    installed_project(repo)
    edit = ("Edit", {"file_path": str(repo / "README.md"), "old_string": "a", "new_string": "b"})
    _config(repo, "forbidden_commands = {}")

    _result, said = _hook(repo, *edit)
    ran, note = _hook(repo, "Bash", {"command": "echo ok"})
    refused, why = _hook(repo, "Bash", {"command": "pkill -f x"})

    # the lease guard ran and answered; a config it may not use would be "could not check"
    assert "lease" in said and "could not check" not in said, said
    assert ran == "allowed" and "forbidden_commands" in note, note
    assert refused == "denied" and "built-in" in why, why


def test_the_lane_plugin_check_says_so_and_still_refuses(repo, monkeypatch, capsys):
    installed_project(repo)
    _config(repo, "forbidden_commands = {}")

    def check(command: str) -> tuple[int, str]:
        payload = {"tool_name": "bash", "tool_input": {"command": command}, "cwd": str(repo)}
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        code = CK.main(["--repo", str(repo), "--agent", "lane-x"])
        return code, capsys.readouterr().err

    refused, why = check("pkill -f x")
    ran, note = check("echo ok")

    assert refused == CK.REFUSE and "wrong form" in why, why
    assert ran == 0 and "wrong form" in note and "could not check" not in note, note
