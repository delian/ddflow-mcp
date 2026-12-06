"""B-hook-deny-plugin-kilo-opencode: a lane's pre-tool guard (the check the kilo/opencode plugin
runs, exit 2 = throw) also refuses a shell command that breaks `[hooks].forbidden_commands`."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from ddflow.infra.log import EventLog
from ddflow.services import forbidden as FB
from ddflow.services.swarm import lanehooks_check as CK


def run(tmp_path, monkeypatch, capsys, payload, *extra):
    monkeypatch.setattr("sys.stdin", SimpleNamespace(read=lambda: json.dumps(payload)))
    code = CK.main(["--repo", str(tmp_path), "--agent", "lane-x", *extra])
    return code, capsys.readouterr().err


@pytest.fixture(autouse=True)
def _no_lift(monkeypatch):
    for k in (FB.ENV_ALLOW, "DDFLOW_ALLOW_FORBIDDEN", "DDFLOW_LIFT_FORBIDDEN"):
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
    """The config is read from --repo, never from the call's cwd: the cwd is a sibling of the
    repo (outside it) and carries its own, different config."""
    repo, other = tmp_path / "repo", tmp_path / "elsewhere"
    for d, forbidden in ((repo, "rm -rf"), (other, "git push")):
        (d / ".ddflow").mkdir(parents=True)
        (d / ".ddflow" / "config.toml").write_text(
            f'[hooks]\nforbidden_commands = ["{forbidden}"]\n'
        )
    refused = {"tool_name": "bash", "tool_input": {"command": "rm -rf x"}, "cwd": str(other)}
    assert run(repo, monkeypatch, capsys, refused)[0] == CK.REFUSE
    pushed = {"tool_name": "bash", "tool_input": {"command": "git push"}, "cwd": str(other)}
    assert run(repo, monkeypatch, capsys, pushed)[0] == 0  # not in --repo's list


def test_a_refusal_is_recorded_as_a_session_note_and_a_log_failure_still_refuses(
    tmp_path, monkeypatch, capsys
):
    payload = {"tool_name": "bash", "tool_input": {"command": "git push"}, "cwd": str(tmp_path)}
    assert run(tmp_path, monkeypatch, capsys, payload)[0] == CK.REFUSE
    notes = [e for e in EventLog(tmp_path, "lane-x").read_all() if e.kind == "session.note"]
    assert any("forbidden-command" in str(e.data.get("source")) for e in notes), notes

    def boom(*a, **k):
        raise OSError("log is read-only")

    monkeypatch.setattr(FB, "record", boom)
    assert run(tmp_path, monkeypatch, capsys, payload)[0] == CK.REFUSE


def test_a_camel_case_payload_shape_is_judged_too(tmp_path, monkeypatch, capsys):
    shape = {"toolName": "bash", "toolArgs": {"command": "git push"}, "cwd": str(tmp_path)}
    assert run(tmp_path, monkeypatch, capsys, shape)[0] == CK.REFUSE
    ok = {"toolName": "bash", "toolArgs": {"command": "ls"}, "cwd": str(tmp_path)}
    assert run(tmp_path, monkeypatch, capsys, ok)[0] == 0


def test_the_configured_shell_tools_are_judged_and_default_to_none(tmp_path, monkeypatch, capsys):
    """B-lane-guard-shell-tools-no-knob: `[hooks].shell_tools` names extra shell tools."""
    call = {"tool_name": "terminal_exec", "tool_input": {"command": "git push"}}
    call["cwd"] = str(tmp_path)
    assert run(tmp_path, monkeypatch, capsys, call)[0] == 0  # default: not a shell tool
    (tmp_path / ".ddflow").mkdir()
    (tmp_path / ".ddflow" / "config.toml").write_text('[hooks]\nshell_tools = ["Terminal_Exec"]\n')
    code, err = run(tmp_path, monkeypatch, capsys, call)
    assert code == CK.REFUSE and "git push" in err
    built_in = {"tool_name": "bash", "tool_input": {"command": "git push"}, "cwd": str(tmp_path)}
    assert run(tmp_path, monkeypatch, capsys, built_in)[0] == CK.REFUSE  # built-ins stay


def test_the_default_shell_tools_knob_is_empty():
    from ddflow.config import Config

    assert Config().hooks.shell_tools == []
