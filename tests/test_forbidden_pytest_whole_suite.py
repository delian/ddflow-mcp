"""A pytest with no file, directory or node-id target is refused by the command hook
(Bb1af01a9a1; D-agent-test-etiquette).

Two lanes ran the WHOLE suite by accident: `pytest "${files[@]}"` with an empty array, and a
`-k` with no path. An explicit target (`tests/`, the gate runner's own command; a file; a
node id) is never refused, and neither is a run that collects or prints without running.
"""

from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ddflow.config import Config
from ddflow.services import forbidden as FB


def _check(cmd: str, env: dict[str, str] | None = None):
    return FB.check(cmd, Config(), cwd=Path.cwd(), env=env if env is not None else {})


WHOLE = [
    "pytest",
    "pytest -q -n 16",
    "pytest -x --timeout=420",
    "uv run pytest -q",
    "uv run --with pytest-xdist pytest -n 48",
    "uv run -- pytest",
    "uvx pytest",
    "poetry run pytest",
    "python -m pytest -x",
    "python3 -m pytest",
    "uv run python -m pytest -q",
    ".venv/bin/pytest -q",
    "env -u PYTHONPATH uv run pytest -n 4",
    "timeout 600 pytest -q",
    "setsid nohup pytest -q",
    'pytest "${files[@]}"',
    "pytest -n 4 $FILES",
    'pytest -q "$f"',
    'pytest -n 16 "${files[@]}" --timeout=60',
    "pytest -k foo",
    'pytest -m "not slow"',
    "pytest -p no:cacheprovider -q",
    "pytest .",
    "pytest ./",
    "cd sub && pytest -q",
    "git status; uv run pytest",
    "bash -c 'pytest -q'",
    "echo hi | xargs pytest",
    "echo hi | xargs pytest -r",
    "ls | xargs -n 1 pytest -q",
    "pytest ../",
    "pytest ../..",
    "pytest /",
    "pytest $(git diff --name-only | grep tests/)",
    'pytest -q "$(git diff --name-only HEAD~1 -- tests/)"',
    "pytest `git diff --name-only`",
    "pytest <(echo tests/x.py)",
    'pytest "`git diff --name-only`"',
    'pytest -q "<(echo tests/x.py)"',
    "pytest ./ ../",
]

ALLOWED = [
    "pytest tests/",
    "pytest tests",
    "uv run pytest tests/ -q --timeout=420 -n 16",
    "uv run --with pytest-xdist pytest -n 48 tests/",
    "python -m pytest tests/ -q",
    "pytest tests/test_a.py",
    "pytest tests/test_a.py::test_b -k x",
    "pytest -n 4 tests/test_a.py tests/test_b.py",
    "pytest -k foo tests/test_a.py",
    "pytest -p no:cacheprovider tests/test_a.py",
    "pytest -m 'not slow' tests/",
    "pytest -n 4 $DIR/tests/test_a.py",
    "pytest -q -- tests/test_a.py",
    "pytest tests/test_*.py",
    "pytest --collect-only -q",
    "pytest --co -q",
    "pytest --version",
    "pytest --help",
    "pytest --fixtures",
    "echo pytest",
    'git commit -m "run pytest"',
    "grep -rn pytest pyproject.toml",
    "uv pip install pytest",
    "uv run ruff check .",
    "ddflow gate record T1 unit_tests --outcome passed --command pytest",
    "ls tests | xargs -r pytest",
    "ls tests | xargs -r -n 1 pytest -q",
    "pytest ../tests/test_a.py",
    "pytest ...",
    "pytest ./...",
    "pytest ././...",
    "pytest $(pwd)/tests/test_a.py",
]


@pytest.mark.parametrize("cmd", WHOLE)
def test_a_pytest_with_no_target_is_refused(cmd):
    r = _check(cmd)
    assert r is not None, f"{cmd!r} would run the whole suite and was let through"
    msg = r.message()
    assert "whole suite" in msg.lower() and "ddflow tests --item" in msg and "gate run" in msg, msg
    # nor how to run it all the same: a lane read that as leave to (Bccb3adbd24)
    assert "DDFLOW_HOOKS_ALLOW" not in msg and "pytest tests/" not in msg, msg


@pytest.mark.parametrize("cmd", ALLOWED)
def test_an_explicit_target_or_a_non_running_pytest_is_allowed(cmd):
    assert _check(cmd) is None, f"{cmd!r} names its target and must not be refused"


@pytest.mark.parametrize("lift", ["pytest", "all", "git stash,pytest"])
def test_the_session_lift_lets_a_whole_suite_run_through(lift):
    assert _check("uv run pytest -q", {FB.ENV_ALLOW: lift}) is None


def test_the_gate_runners_own_command_is_not_refused():
    """The configured unit_tests gate command passes `tests/` itself (its `{workers}` filled)."""
    raw = tomllib.loads(
        (Path(__file__).resolve().parents[1] / ".ddflow/config.toml").read_text("utf-8")
    )
    cmd = raw["gate"]["unit_tests"]["command"]
    assert "pytest" in cmd, cmd
    assert _check(cmd.replace("{workers}", "16")) is None, cmd
    assert _check("uv run pytest tests/ -q --timeout=420 -n 16") is None


def test_the_pre_tool_hook_denies_a_target_less_pytest_and_lets_an_explicit_one_through(tmp_path):
    from test_forbidden_commands import _hook, _repo

    repo = _repo(tmp_path)

    def verdict(cmd: str) -> dict:
        payload = {"session_id": "s1", "tool_name": "Bash", "tool_input": {"command": cmd}}
        out = _hook(repo, payload)
        return json.loads(out)["hookSpecificOutput"] if out.strip() else {}

    denied = verdict('pytest "${files[@]}"')
    assert denied["permissionDecision"] == "deny", denied
    assert "ddflow tests --item" in denied["permissionDecisionReason"], denied
    assert verdict("uv run pytest tests/ -q -n 4").get("permissionDecision") != "deny"
