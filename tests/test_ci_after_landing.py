"""A run after the landing that has nothing of the change in it never passes
(B-ci-after-landing-passes-testing-nothing).

Trial 19: the lane claimed its landed item again, synced the branch onto main and ran `ci`: it
passed with base_sha == tested_sha and no test selected, and `unit_tests` passed after it.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from conftest import run_cli
from helpers import git, requires_no_check
from test_ci_selected_scope import _calls, _write, project, stubs  # noqa: F401 - fixtures

from ddflow.services import testscope as TSC
from ddflow.services import unit_scope as US


def _run(repo: Path, *argv: str) -> tuple[int, str]:
    code, out, err = run_cli(repo, *argv, agent="lane")
    return code, out + err


def _gate(repo: Path, gate: str) -> dict:
    code, out = _run(repo, "--json", "show", "T1")
    assert code == 0, out
    return (json.loads(out).get("gates") or {}).get(gate) or {}


@pytest.fixture
def reclaimed(project, monkeypatch) -> tuple[Path, Path]:  # noqa: F811
    """T1 worked, merged, claimed again and synced onto main: the branch adds nothing."""
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    (project / ".ddflow" / "config.toml").write_text(
        '[gates]\ntask_pipeline = ["implement", "ci", "unit_tests", "merge"]\n'
        '\n[gate.unit_tests]\ncommand = "pytest -q tests"\n'
        '\n[ci]\nalways_tests = ["tests/test_other.py"]\n'  # a guard, as a real project has
    )
    requires_no_check(project)
    git(project, "add", "-A")
    git(project, "commit", "-qm", "cfg")
    assert _run(project, "task", "add", "T1", "--title", "t", "--globs", "pkg/**")[0] == 0
    code, out = _run(project, "--json", "claim", "T1")
    assert code == 0, out
    _write(Path(json.loads(out)["worktree"]), {"pkg/mod.py": "A = 2\n"})
    code, out = _run(project, "merge", "T1")
    assert code == 0, out
    code, out = _run(project, "--json", "claim", "T1")
    assert code == 0, out
    tree = Path(json.loads(out)["worktree"])
    git(tree, "merge", "-q", "--no-edit", "main")
    return project, tree


def test_ci_after_the_landing_is_unavailable_and_says_why(reclaimed, stubs):  # noqa: F811
    repo, _tree = reclaimed

    code, out = _run(repo, "gate", "run", "T1", "ci")

    assert code == 2 and _gate(repo, "ci")["outcome"] == "unavailable", out
    assert "nothing of the change" in out and "--full" in out, out
    assert _calls(stubs, "pytest") in ([], ["--version"]), "no test stage runs"


def test_unit_tests_after_the_landing_does_not_pass(reclaimed, stubs):  # noqa: F811
    repo, _tree = reclaimed
    _run(repo, "gate", "run", "T1", "ci")

    code, out = _run(repo, "gate", "run", "T1", "unit_tests")

    assert code == 3 and "nothing of the change" in out and "--force" in out, out
    assert _gate(repo, "unit_tests").get("outcome") != "passed"


def test_the_whole_suite_still_runs_and_passes_after_the_landing(reclaimed, stubs):  # noqa: F811
    repo, _tree = reclaimed

    code, out = _run(repo, "gate", "run", "T1", "ci", "--full")

    assert code == 0 and _gate(repo, "ci")["outcome"] == "passed", out
    assert "tests" not in _calls(stubs, "precommit")[-1], "the tests hook was skipped"


def test_a_whole_suite_unit_tests_run_is_kept_after_the_landing(tmp_path, monkeypatch):
    cfg = NS(gates=NS(unit_tests_scope="selected"), worktree=NS(base_ref="main"))
    it = NS(merged_sha="a" * 40, reopened_merge="", kind="task", promote_to="", base="main")
    monkeypatch.setattr(US, "nothing_since_landing", lambda *a: "nothing of the change")
    monkeypatch.setattr(US.W, "rev", lambda *a: "b" * 40)
    whole, unready = TSC.Scope("full", "w"), TSC.Scope("full", "u", needs_ci=True)

    assert TSC.unless_nothing_left(cfg, it, tmp_path, whole) is whole
    assert TSC.unless_nothing_left(cfg, it, tmp_path, unready).scope == "nothing"


def test_new_work_after_the_landing_is_selected_and_passes(reclaimed, stubs):  # noqa: F811
    repo, tree = reclaimed
    _write(tree, {"pkg/mod.py": "A = 3\n"})

    code, out = _run(repo, "gate", "run", "T1", "ci")

    assert code == 0 and _gate(repo, "ci")["outcome"] == "passed", out
    assert "tests/test_mod.py" in " ".join(_calls(stubs, "pytest"))
