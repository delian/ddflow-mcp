"""What the pre-tool guard answers when one of its checks cannot run (B-pretool-checks-fail-open).

Three checks refuse then (operator decision Q31d6f6fff5): with an unreadable config the built-in
forbidden list applies; a checkout git cannot name counts as the primary; a failed look for live
gate runs refuses `kill`. Every other check still lets the call through, and says it did not run.
Forbidden commands are hook INPUT here: nothing runs them.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest
from test_pretool_refusal_holds import (  # noqa: F401  (the fixtures are used by name)
    BREAKER,
    ROOT,
    _denied,
    _hook,
    proj,
    tree,
)

from ddflow.config import Config
from ddflow.services import forbidden as FB
from ddflow.services import gate_kill_guard as GK
from ddflow.services.swarm import lanehooks_check as CK

UNREADABLE = {
    "not TOML": "not [toml\n",
    "a merge conflict": "<<<<<<< HEAD\n[hooks]\n=======\n>>>>>>> other\n",
    "a list of no words": "[hooks]\nforbidden_commands = [3]\n",
}


def _config(repo, text: str) -> None:
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text(text)


@pytest.fixture
def broken_checkout(tmp_path):
    """A directory git fails in: its `.git` file names a repository that is gone."""
    d = tmp_path / "broken"
    d.mkdir()
    (d / ".git").write_text("gitdir: /nonexistent/gone\n")
    return d


def _lane(repo, monkeypatch, capsys, cwd, args, raw=None):
    payload = {"tool_name": "bash", "tool_input": args, "cwd": str(cwd)}
    monkeypatch.delenv(FB.ENV_ALLOW, raising=False)
    text = json.dumps(payload) if raw is None else raw
    monkeypatch.setattr("sys.stdin", SimpleNamespace(read=lambda: text))
    code = CK.main(["--repo", str(repo), "--agent", "lane-x"])
    return code, capsys.readouterr().err


# -- 1. the config cannot be read ------------------------------------------------------------


@pytest.mark.parametrize("why", UNREADABLE)
def test_an_unreadable_config_leaves_the_built_in_list(proj, why):  # noqa: F811
    _config(proj, UNREADABLE[why])
    _code, out, err = _hook(proj, proj, "Bash", {"command": "git push"})
    assert "git push" in _denied(out) and "built-in list" in _denied(out), out + err


def test_an_unreadable_config_still_lets_an_ordinary_command_through(proj):  # noqa: F811
    _config(proj, UNREADABLE["not TOML"])
    _code, out, err = _hook(proj, proj, "Bash", {"command": "ls"})
    assert not out and err.strip(), out + err


@pytest.mark.parametrize("why", UNREADABLE)
def test_the_lane_door_uses_the_built_in_list_too(tmp_path, monkeypatch, capsys, why):
    _config(tmp_path, UNREADABLE[why])
    code, err = _lane(tmp_path, monkeypatch, capsys, tmp_path, {"command": "git push"})
    assert code == CK.REFUSE and "built-in list" in err, err
    code, err = _lane(tmp_path, monkeypatch, capsys, tmp_path, {"command": "ls"})
    assert code == 0, err


def test_an_empty_list_the_project_chose_is_not_an_unreadable_one(proj):  # noqa: F811
    _config(proj, "[hooks]\nforbidden_commands = []\n")
    assert _hook(proj, proj, "Bash", {"command": "git push"}) == (0, "", "")


# -- 2. git cannot name the checkout ---------------------------------------------------------


def test_a_checkout_git_cannot_name_counts_as_the_primary(proj, broken_checkout):  # noqa: F811
    _code, out, err = _hook(proj, broken_checkout, "Bash", {"command": "git reset --hard"})
    assert "git reset --hard" in _denied(out), out + err


def test_no_repository_and_a_linked_worktree_are_not_the_primary(proj, tree, tmp_path):  # noqa: F811
    outside = tmp_path / "plain"
    outside.mkdir()
    for cwd in (outside, tree):
        assert _hook(proj, cwd, "Bash", {"command": "git reset --hard"}) == (0, "", ""), cwd


# -- 3. the look for live gate runs fails ----------------------------------------------------


def test_a_failed_look_for_live_gate_runs_refuses_kill(proj):  # noqa: F811
    for command in ("kill 1", "/bin/kill -TERM -1234"):
        _code, out, err = _hook(proj, proj, "Bash", {"command": command}, broken="gate-kill")
        assert "could not be checked" in _denied(out), out + err


@pytest.mark.parametrize("command", ["ls", "kill -0 1", "kill $PID", "echo kill 1"])
def test_a_failed_look_refuses_nothing_else(monkeypatch, tmp_path, command):
    def broken(*_a, **_k):
        raise ValueError("no registry")

    monkeypatch.setattr(GK, "live_target", broken)
    assert FB.check(command, Config(), cwd=tmp_path, env={}) is None


def test_a_kill_from_a_checkout_git_cannot_name_is_refused(proj, broken_checkout):  # noqa: F811
    """The registries of the other trees cannot be found from there: no answer, not "none"."""
    _code, out, err = _hook(proj, broken_checkout, "Bash", {"command": "kill 1"})
    assert "could not be checked" in _denied(out), out + err


# -- the rest lets the call through, and says so ----------------------------------------------


@pytest.mark.parametrize(
    ("command", "said"),
    [
        ("git checkout -- .", "discard"),
        ("uv pip install -e .", "shared .venv"),
    ],
)
def test_a_guard_git_fails_under_says_it_did_not_run(proj, broken_checkout, command, said):  # noqa: F811
    code, out, err = _hook(proj, broken_checkout, "Bash", {"command": command})
    assert (code, out) == (0, ""), out + err
    assert "not checked" in err and said in err, err


@pytest.mark.parametrize("command", ["git checkout -- .", "uv pip install -e .", "kill 1", "ls"])
def test_outside_any_repository_there_is_nothing_to_say(proj, tmp_path, command):  # noqa: F811
    outside = tmp_path / "plain"
    outside.mkdir()
    assert _hook(proj, outside, "Bash", {"command": command}) == (0, "", "")


@pytest.mark.parametrize("stdin", ["", "not json", "[1]"])
def test_input_that_cannot_be_read_is_said(proj, stdin):  # noqa: F811
    env = {k: v for k, v in os.environ.items() if k not in ("DDFLOW_AGENT", FB.ENV_ALLOW)}
    p = subprocess.run(
        [sys.executable, "-c", BREAKER, "--repo", str(proj),
         "hooks", "run", "pre_tool", "--harness", "claude"],
        capture_output=True, text=True, cwd=proj, env={**env, "PYTHONPATH": str(ROOT)},
        input=stdin, timeout=300,
    )  # fmt: skip
    assert (p.returncode, p.stdout) == (0, "") and "not checked" in p.stderr, p.stdout + p.stderr


@pytest.mark.parametrize("stdin", ["", "[1]"])
def test_the_lane_door_says_it_read_no_input(tmp_path, monkeypatch, capsys, stdin):
    code, err = _lane(tmp_path, monkeypatch, capsys, tmp_path, {}, raw=stdin)
    assert code == 0 and "not checked" in err


def test_the_lane_door_says_what_git_left_unchecked(tmp_path, monkeypatch, capsys, broken_checkout):
    args = {"command": "uv pip install -e ."}
    code, err = _lane(tmp_path, monkeypatch, capsys, broken_checkout, args)
    assert code == 0 and "not checked" in err and "shared .venv" in err
