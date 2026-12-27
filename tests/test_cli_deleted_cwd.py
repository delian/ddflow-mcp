"""A command run from a folder that is gone says so in one line, or works when it is told the project
(Beb9859882a): the shell of a lane whose worktree somebody cleaned up. Every command died in a
FileNotFoundError traceback, from `Path.cwd()`."""

from __future__ import annotations

import json
import os
import shlex
import sys
from pathlib import Path

import pytest
from conftest import run_cli

from ddflow.infra import proc as P

CODE = str(Path(__file__).resolve().parents[1])
COMMANDS = [("show", "T1"), ("status",), ("complete", "T1", "--check"), ("session", "note", "hi")]


@pytest.fixture
def proj(repo):
    run_cli(repo, "init")
    assert run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "a.py")[0] == 0
    return repo


def _from_deleted(proj, *argv, repo_env="", pwd=None):
    """Run the real CLI in a folder of the project that is deleted before ddflow starts."""
    gone = proj / "sub" / "gone"
    gone.mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if k != "DDFLOW_REPO"}
    env |= {"PYTHONPATH": CODE, "PWD": str(gone)}
    if repo_env:
        env["DDFLOW_REPO"] = repo_env
    say = "" if pwd is None else f"PWD={shlex.quote(pwd)}; export PWD; "
    script = f'rmdir "$PWD" && {say}exec "$@"'
    cmd = ["sh", "-c", script, "sh", sys.executable, "-P", "-m", "ddflow", "--agent", "bot", *argv]
    got = P.capture(cmd, cwd=gone, env=env, timeout=120)
    assert not gone.exists() and "Traceback" not in got.stderr, got.stderr[-1500:]
    return got


@pytest.mark.parametrize("argv", COMMANDS)
def test_without_a_project_it_says_what_to_do_in_one_line(proj, argv):
    got = _from_deleted(proj, *argv)
    assert got.returncode == 2 and not got.stdout, got
    (line,) = got.stderr.strip().splitlines()
    assert "no longer exists" in line and "DDFLOW_REPO" in line and f"--repo {proj}" in line, line


def test_the_refusal_has_a_json_body(proj):
    got = _from_deleted(proj, "--json", "status")
    body = json.loads(got.stdout)
    assert got.returncode == 2 and "no longer exists" in json.dumps(body), body


@pytest.mark.parametrize("argv", COMMANDS)
def test_with_the_project_named_the_command_works(proj, argv):
    got = _from_deleted(proj, "--repo", str(proj), *argv)
    assert got.returncode == run_cli(proj, *argv, agent="bot")[0], got
    assert "no longer exists" not in got.stderr


def test_the_project_can_come_from_the_environment(proj):
    got = _from_deleted(proj, "show", "T1", repo_env=str(proj))
    assert got.returncode == 0 and "T1" in got.stdout, got


def test_a_bad_command_line_has_its_json_body_here_too(proj):
    got = _from_deleted(proj, "--json", "--repo", str(proj), "not-a-command")
    assert got.returncode == 2 and "usage error" in json.dumps(json.loads(got.stdout)), got


def test_a_project_that_cannot_be_entered_is_refused_in_one_line(proj, tmp_path):
    got = _from_deleted(proj, "--repo", str(tmp_path / "gone-too"), "status")
    (line,) = got.stderr.strip().splitlines()
    assert got.returncode == 2 and "gone-too" in line and "No such file" in line, line


def test_the_named_commands_can_be_pasted_when_the_path_has_a_space(proj, tmp_path):
    spaced = tmp_path / "my project"
    proj.rename(spaced)
    got = _from_deleted(spaced, "status")
    assert f"cd '{spaced}'" in got.stderr and f"--repo '{spaced}'" in got.stderr, got.stderr


@pytest.mark.parametrize("pwd", ["/", "", "not/absolute", "/nowhere/at/all"])
def test_a_pwd_that_tells_nothing_names_no_project(proj, pwd):
    got = _from_deleted(proj, "status", pwd=pwd)
    (line,) = got.stderr.strip().splitlines()
    assert got.returncode == 2 and "--repo <project>" in line, line


def test_a_relative_project_cannot_be_found_from_nowhere(proj):
    got = _from_deleted(proj, "--repo", "..", "status")
    assert got.returncode == 2 and "no longer exists" in got.stderr, got


def test_the_process_moves_through_the_port():
    from ddflow.adapters.fakes.fs import FakeFs
    from ddflow.api import deleted_cwd

    fs = FakeFs({"/work/project/a.py": b""}, cwd_error=FileNotFoundError("gone"))
    assert deleted_cwd.leave("/work/project", fs) == "" and fs.cwd() == Path("/work/project")
    assert "cannot work in /work/other" in deleted_cwd.leave("/work/other", fs)


def test_a_folder_that_exists_is_left_alone(proj, monkeypatch):
    monkeypatch.chdir(proj / ".ddflow")
    assert run_cli(proj, "status")[0] == 0
    assert Path.cwd() == proj / ".ddflow"
