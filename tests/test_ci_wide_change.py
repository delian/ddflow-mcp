"""CI-wide-change-full-run: a change too wide for a partial run takes the whole suite, and merge
waits for it.

A change to the managed-files consent reached far more than the tests a partial run takes; ci
deferred the whole suite, the item merged, and main went red with 45 failures. Wide is: a changed
path in `[ci].wide_change_paths`, or `[ci].wide_change_cut` or more reached test files past the
budget (a change to a hub reaches every one). Both are off unless the project sets them.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import run_cli
from helpers import git as _git
from test_ci_selected_scope import _branch, _write, project, stubs  # noqa: F401 - fixtures

from ddflow.api import cirun as A
from ddflow.config import Config
from ddflow.services import ci as CI
from ddflow.services.approvals import config_guard as CG

BOTH = {"pkg/mod.py": "A = 2\n", "pkg/other.py": "B = 2\n"}  # reaches two test files
ONE_BUDGET = "[gates]\nunit_tests_max_files = 1\n"  # so one of the two is cut
#: A guard to run in place of a deferred suite: with none, nothing is ever deferred.
GUARD = '[ci]\nalways_tests = ["tests/test_other.py"]\n'


def _config(repo: Path, text: str) -> None:
    text += '\n[gate.unit_tests]\ncommand = "pytest -q tests"\n'  # what a deferral is owed to
    (repo / ".ddflow" / "config.toml").write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "cfg")


def _scope(repo: Path, config: str, files: dict[str, str]) -> dict:
    _config(repo, config)
    _branch(repo, files)
    res = CI.run(repo, Config.load(repo), base="main", for_item=True)
    assert res.ok, res.reason
    return res.scope


def test_off_by_default_a_cut_run_stays_a_deferred_selection(project, stubs):  # noqa: F811
    scope = _scope(project, ONE_BUDGET, BOTH)
    assert scope["scope"] == "selected" and scope["deferred"] is True


@pytest.mark.parametrize("changed", ["pkg/mod.py", "tests/conftest.py"])
def test_a_wide_path_takes_the_whole_suite_and_is_never_deferred(project, stubs, changed):  # noqa: F811
    """`tests/conftest.py` beside it would alone defer the suite: the wide path decides."""
    files = {"pkg/mod.py": "A = 2\n", changed: "X = 2\n"}
    scope = _scope(project, f'{GUARD}wide_change_paths = ["pkg/mo*.py"]\n', files)
    assert scope["scope"] == "full" and "deferred" not in scope, scope
    assert "pkg/mod.py" in scope["why"] and "wide_change_paths" in scope["why"]


@pytest.mark.parametrize(("from_cut", "whole"), [(1, True), (2, False)])
def test_that_many_reached_tests_past_the_budget_take_the_whole_suite(
    project,  # noqa: F811
    stubs,  # noqa: F811
    from_cut,
    whole,
):
    scope = _scope(project, f"{ONE_BUDGET}\n[ci]\nwide_change_cut = {from_cut}\n", BOTH)
    assert (scope["scope"] == "full") is whole, scope
    if whole:
        assert "wide_change_cut" in scope["why"]


@pytest.mark.parametrize(("from_cut", "whole"), [(500, True), (0, False)])
def test_a_hub_reaches_every_test_so_it_is_wide_once_the_measure_is_on(
    project,  # noqa: F811
    stubs,  # noqa: F811
    from_cut,
    whole,
):
    config = f"[gates]\nunit_tests_hub_importers = 1\n\n{GUARD}wide_change_cut = {from_cut}\n"
    scope = _scope(project, config, {"pkg/mod.py": "A = 2\n"})
    assert (scope["scope"] == "full") is whole, scope


# ---- merge --------------------------------------------------------------------------------------

MERGING = (
    '[gates]\ntask_pipeline = ["implement", "ci", "merge"]\n\n'
    '[ci]\nwide_change_paths = ["pkg/mod.py"]\n'
)


def _item(repo: Path, files: dict[str, str], config: str = MERGING) -> None:
    _config(repo, config)
    run_cli(repo, "phase", "add", "P1", "--title", "P1 fixture", "--globs", "pkg/**")
    run_cli(repo, "task", "add", "T1", "--title", "T1 fixture", "--phase", "P1",
            "--globs", "pkg/**")  # fmt: skip
    code, out, err = run_cli(repo, "claim", "T1")
    assert code == 0, out + err
    _, out, _ = run_cli(repo, "--json", "show", "T1")
    tree = Path(json.loads(out)["worktree"])
    _write(tree if tree.is_absolute() else repo / tree, files)


def _merge(repo: Path) -> tuple[int, str]:
    code, out, err = run_cli(repo, "merge", "T1")
    return code, out + err


def test_merge_waits_for_the_whole_suite_of_a_wide_change(project, stubs):  # noqa: F811
    _item(project, {"pkg/mod.py": "A = 2\n"})
    code, said = _merge(project)
    assert code == 3 and "wide change" in said and "ddflow gate run T1 ci" in said, said
    A.run(project, ref="T1")
    code, said = _merge(project)
    assert code == 0, said


def test_a_pipeline_without_a_ci_gate_waits_for_the_whole_suite_too(project, stubs):  # noqa: F811
    """The project opted in; a kind of item with no ci gate is no way round it."""
    _item(
        project,
        {"pkg/mod.py": "A = 2\n"},
        MERGING.replace('"implement", "ci", "merge"', '"implement", "merge"'),
    )
    code, said = _merge(project)
    assert code == 3 and "ddflow gate run T1 ci" in said, said
    A.run(project, ref="T1")
    code, said = _merge(project)
    assert code == 0, said


def test_a_change_that_is_not_wide_merges_as_before(project, stubs):  # noqa: F811
    _item(project, {"pkg/other.py": "B = 2\n"})
    code, said = _merge(project)
    assert code == 0, said


@pytest.mark.parametrize("name", ["DDFLOW_CI_WIDE_CHANGE_CUT", "DDFLOW_CI_WIDE_CHANGE_PATHS"])
def test_only_a_person_changes_what_is_wide(name):
    """Else an agent's environment would switch the merge refusal off."""
    key = "ci." + name.removeprefix("DDFLOW_CI_").lower()
    assert key in CG.APPROVAL_SENSITIVE_KEYS
