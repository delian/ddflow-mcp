"""B-hook-deny-plugin-kilo-opencode: a lane's pre-tool guard (the check the kilo/opencode plugin
runs, exit 2 = throw) also refuses a shell command that breaks `[hooks].forbidden_commands`."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from ddflow.services.swarm import lanehooks_check as CK


def run(tmp_path, monkeypatch, capsys, payload, *extra):
    monkeypatch.setattr("sys.stdin", SimpleNamespace(read=lambda: json.dumps(payload)))
    code = CK.main(["--repo", str(tmp_path), "--agent", "lane-x", *extra])
    return code, capsys.readouterr().err


@pytest.fixture(autouse=True)
def _no_lift(monkeypatch):
    for k in ("DDFLOW_ALLOW_FORBIDDEN", "DDFLOW_LIFT_FORBIDDEN"):
        monkeypatch.delenv(k, raising=False)


@pytest.mark.parametrize(
    "tool", ["bash", "Bash", "run_shell_command", "shell", "run_commands", "run_command"]
)
def test_a_forbidden_command_is_refused_with_exit_2(tmp_path, monkeypatch, capsys, tool):
    code, err = run(
        tmp_path, monkeypatch, capsys,
        {"tool_name": tool, "tool_input": {"command": "git push origin main"}, "cwd": str(tmp_path)},
    )  # fmt: skip
    assert code == CK.REFUSE and "git push" in err


def test_an_allowed_or_ordinary_command_passes(tmp_path, monkeypatch, capsys):
    for cmd in ("ls -la", "ddflow review --force --reason x"):
        code, err = run(
            tmp_path, monkeypatch, capsys,
            {"tool_name": "bash", "tool_input": {"command": cmd}, "cwd": str(tmp_path)},
        )  # fmt: skip
        assert code == 0 and not err, (cmd, err)


def test_a_command_key_on_a_non_shell_tool_is_not_judged(tmp_path, monkeypatch, capsys):
    code, _err = run(
        tmp_path, monkeypatch, capsys,
        {"tool_name": "read", "tool_input": {"command": "git push"}, "cwd": str(tmp_path)},
    )  # fmt: skip
    assert code == 0


def test_the_repo_config_decides_what_is_forbidden(tmp_path, monkeypatch, capsys):
    (tmp_path / ".ddflow").mkdir()
    (tmp_path / ".ddflow" / "config.toml").write_text('[hooks]\nforbidden_commands = ["rm -rf"]\n')
    other = tmp_path / "elsewhere"
    other.mkdir()
    refused = {"tool_name": "bash", "tool_input": {"command": "rm -rf x"}, "cwd": str(other)}
    assert run(tmp_path, monkeypatch, capsys, refused)[0] == CK.REFUSE
    pushed = {"tool_name": "bash", "tool_input": {"command": "git push"}, "cwd": str(other)}
    assert run(tmp_path, monkeypatch, capsys, pushed)[0] == 0  # not in this repo's list
