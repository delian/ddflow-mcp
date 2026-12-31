"""A claim and a lane's brief name the command that runs one test in the new worktree (B0fcfc61197).

The `.venv` ddflow gives a worktree of a uv project is empty until the first `uv run`: a lane that ran
`.venv/bin/python -m pytest` got "No module named pytest", and nothing it had read named another way.
"""

from __future__ import annotations

import json

import pytest
from _templates import installed_project
from conftest import run_cli
from helpers import git

from ddflow.config import Config
from ddflow.services import testrun as T

UV = "uv run pytest tests/ -q --timeout=420 -n {workers}"
UV_ONE = "uv run pytest -q --timeout=420 -m '' TEST_FILE.py::TEST_NAME"


def _project(repo, command: str, files: dict[str, str] | None = None) -> Config:
    for name, text in (files or {}).items():
        (repo / name).write_text(text)
    for folder in ("tests", ".ddflow"):
        (repo / folder).mkdir(exist_ok=True)
    told = f"[gate.unit_tests]\ncommand = {json.dumps(command)}\n" if command else ""
    (repo / ".ddflow" / "config.toml").write_text(told)
    return Config.load(repo)


@pytest.mark.parametrize(
    ("command", "files", "one"),
    [
        (UV, {}, UV_ONE),
        ("python -m pytest -q", {}, "python -m pytest -q -m '' TEST_FILE.py::TEST_NAME"),
        ("go test ./...", {"go.mod": "module x\n"}, "go test ./... -run '^(TEST_NAME)$'"),
        ("npx jest", {"package.json": "{}"}, "npx jest -t '^(TEST_NAME)$'"),
        ("make check", {}, ""),  # no way known to run one test: nothing is made up
        ("make check", {"pytest.ini": "[pytest]\n"}, ""),  # nor pytest's own way round it
        ("pytest a && pytest b", {}, ""),
        ("", {}, ""),
        ("", {"pytest.ini": "[pytest]\n"}, "pytest -q -m '' TEST_FILE.py::TEST_NAME"),
    ],
)
def test_the_command_for_one_test_is_the_projects_own(repo, command, files, one):
    assert T.one_test(repo, _project(repo, command, files), repo) == one


def _claim(repo, *args):
    """A claim of a new task in a project whose files are committed, so its worktree has them."""
    (repo / "tests" / "test_a.py").write_text("def test_a(): pass\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "files")
    run_cli(repo, "phase", "add", "P1", "--title", "P1 fixture", "--globs", "pkg/**")
    code, out, err = run_cli(
        repo, "task", "add", "T1", "--title", "one", "--phase", "P1", "--globs", "pkg/**"
    )
    assert code == 0, out + err
    code, out, err = run_cli(repo, *args, "claim", "T1")
    assert code == 0, out + err
    return out


def test_a_claim_names_it_beside_the_worktree(repo):
    installed_project(repo)
    _project(repo, UV)
    lines = _claim(repo).splitlines()
    (at,) = [n for n, line in enumerate(lines) if UV_ONE in line]
    (tree,) = [n for n, line in enumerate(lines) if line.startswith("  worktree:")]
    assert 0 < at - tree <= 5 and ".venv is empty until" in lines[at]
    assert lines[at].startswith("  test by name: "), "a name may stand for more than one test"
    code, again, err = run_cli(repo, "claim", "T1")
    assert code == 0 and UV_ONE in again, "also for a claim that finds the item's own tree: " + err


def test_a_project_without_uv_is_told_nothing_of_a_venv(repo):
    installed_project(repo)
    _project(repo, "python -m pytest -q")
    (line,) = [one for one in _claim(repo).splitlines() if "TEST_FILE.py" in one]
    assert ".venv" not in line


def test_a_claim_that_knows_no_such_command_says_nothing(repo):
    installed_project(repo)
    _project(repo, "make check")
    assert "test by name:" not in _claim(repo)


def test_a_script_reads_it_from_the_claims_data(repo):
    installed_project(repo)
    _project(repo, UV)
    assert json.loads(_claim(repo, "--json"))["one_test"] == UV_ONE


@pytest.mark.parametrize("lean", [False, True])
def test_a_lanes_brief_names_it_in_both_forms(repo, lean):
    """The launcher claims for a lane: its model reads the brief, not the claim's answer."""
    installed_project(repo)
    _project(repo, UV)
    _claim(repo)
    with (repo / ".ddflow" / "config.toml").open("a") as config:
        config.write(f"[session]\nagent_brief_lean_chars = {1_000_000 if lean else 0}\n")
    code, out, err = run_cli(repo, "brief", "--for-agent", "a1", "--item", "T1")
    assert code == 0, out + err
    assert ("Lean brief" in out) is lean
    assert out.count(UV_ONE) == 1 and ".venv` is empty until" in out
