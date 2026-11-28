"""Be259c1167a: `review triage --refuted --probe x` recorded a HIGH finding refuted on a probe that names
no test, no file, no commit and no run, while a full probe naming a test file by its stem was refused. A
refutation can pass a gate (passed on refutation), so its probe must be one that can be checked later: a
test, a file path, a commit sha or a described run -- the bar a flip to confirmed already had
(B9ce0128a19)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_review_triage_gate import _in_repo, _setup, _triaged  # noqa: F401

import ddflow.api.review as api

FAIL = 1


def _refute(repo, probe):
    return api.triage(repo, "T1", gate="critic", finding=1, verdict="refuted", probe=probe)


@pytest.mark.parametrize(
    "probe", ["x", "ok", "p", "not true", "x y", "ran it: x", "n/a", "? ?", "I read it"]
)
def test_a_refutation_on_an_uncheckable_probe_is_refused_and_records_nothing(repo, tmp_path, probe):
    _setup(repo, tmp_path, gates=("critic",))
    out = _refute(repo, probe)
    assert out.exit == FAIL, out
    assert "refut" in out.reason and "test" in out.reason, out.reason
    assert _triaged(repo) == []


@pytest.mark.parametrize(
    "probe",
    [
        "ran pytest tests/test_a.py -k one: it passes",
        "the function is in ddflow/api/review/triaging.py and never reaches that branch",
        "already fixed in 4f2a9c1",
        "make test passes",
        "./scripts/check.sh exits 0",
    ],
)
def test_a_checkable_refutation_is_recorded(repo, tmp_path, probe):
    _setup(repo, tmp_path, gates=("critic",))
    out = _refute(repo, probe)
    assert out.exit == 0, out.reason
    assert [e.data["verdict"] for e in _triaged(repo)] == ["refuted"]


@pytest.mark.parametrize(
    "probe",
    [
        "not a python problem",
        "make no difference",
        "make sure the nit is fine",
        "python is fine",
        "the git history is clean",
        "this is not a python 3.11 problem",
        "does not reproduce on python 3.12",
        "make v1.2 the default",
        "uv run it: green",
        "npm run it: green",
        "do not npm run",
        "ran no tests",
        "ran zero tests",
        "never ran the tests",
    ],
)
def test_a_tool_name_in_prose_is_not_a_command_that_ran(repo, tmp_path, probe):
    """A tool's name is a mention, not a run: the word needs an argument that looks like one."""
    _setup(repo, tmp_path, gates=("critic",))
    out = _refute(repo, probe)
    assert out.exit == FAIL, out
    assert "probe_commands" in out.reason, out.reason
    assert _triaged(repo) == []


@pytest.mark.parametrize(
    "probe",
    [
        "bazel test //svc:all",
        "mvn -q test",
        "git show HEAD shows the guard",
        "uv run pytest is green",
        "npm test is green",
        "npm run test:unit",
        "npm run lint is green",
        "npm run dev",
        "npm run serve exits 0",
        "git log has the fix",
        "git status is clean",
        "ruff check is clean",
        "python -m ddflow doctor",
    ],
)
def test_a_configured_command_with_its_argument_is_recorded(repo, tmp_path, probe):
    _setup(repo, tmp_path, gates=("critic",))
    out = _refute(repo, probe)
    assert out.exit == 0, out.reason


def test_the_recognised_commands_are_the_projects_to_set(repo, tmp_path, monkeypatch):
    _setup(repo, tmp_path, gates=("critic",))
    assert _refute(repo, "justx check is green").exit == FAIL
    monkeypatch.setenv("DDFLOW_REVIEW_PROBE_COMMANDS", "justx check")
    assert _refute(repo, "pytest -k one passes").exit == FAIL  # the list replaces the default
    assert _refute(repo, "justx check is green").exit == 0
