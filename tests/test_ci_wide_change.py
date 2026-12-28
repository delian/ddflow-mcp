"""CI-wide-change-full-run: a change too wide for a partial run needs ONE whole-suite run before
it merges.

A change to the managed-files consent reached far more than the tests a partial run takes; ci
deferred the whole suite, the item merged, and main went red with 45 failures. Wide is: a changed
path in `[ci].wide_change_paths`, or `[ci].wide_change_cut` or more reached test files past the
budget (a change to a hub reaches every one). Both are off unless the project sets them. `ci` keeps
its normal selection (the operator wants few full runs, Qc7f55c410e); `merge` asks for the one full
run on the commit it lands.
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
from ddflow.services.ci import wide_change as WC

BOTH = {"pkg/mod.py": "A = 2\n", "pkg/other.py": "B = 2\n"}  # reaches two test files
ONE_BUDGET = "[gates]\nunit_tests_max_files = 1\n"  # so one of the two is cut


def _config(repo: Path, text: str) -> None:
    text += '\n[gate.unit_tests]\ncommand = "pytest -q tests"\n'  # what a deferral is owed to
    (repo / ".ddflow" / "config.toml").write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "cfg")


def _why(repo: Path, config: str, files: dict[str, str]) -> str:
    _config(repo, config)
    _branch(repo, files)
    return WC.why_wide(Config.load(repo), repo, "main")


def test_off_by_default_nothing_is_wide(project):  # noqa: F811
    assert _why(project, ONE_BUDGET, BOTH) == ""


def test_a_changed_path_in_the_list_is_wide(project):  # noqa: F811
    why = _why(project, '[ci]\nwide_change_paths = ["pkg/mo*.py"]\n', BOTH)
    assert "pkg/mod.py" in why and "wide_change_paths" in why


@pytest.mark.parametrize(("from_cut", "wide"), [(1, True), (2, False), (0, False)])
def test_that_many_reached_tests_past_the_budget_are_wide(project, from_cut, wide):  # noqa: F811
    why = _why(project, f"{ONE_BUDGET}\n[ci]\nwide_change_cut = {from_cut}\n", BOTH)
    assert bool(why) is wide, why


@pytest.mark.parametrize(("from_cut", "wide"), [(500, True), (0, False)])
def test_a_hub_reaches_every_test_so_it_is_wide_once_the_measure_is_on(project, from_cut, wide):  # noqa: F811
    config = f"[gates]\nunit_tests_hub_importers = 1\n\n[ci]\nwide_change_cut = {from_cut}\n"
    assert bool(_why(project, config, {"pkg/mod.py": "A = 2\n"})) is wide


def test_ci_keeps_its_normal_selection_for_a_wide_change(project, stubs):  # noqa: F811
    """One full run, asked for at merge: every `ci` run of a wide item must not take the suite."""
    _config(project, '[ci]\nwide_change_paths = ["pkg/mod.py"]\n')
    _branch(project, {"pkg/mod.py": "A = 2\n"})
    res = CI.run(project, Config.load(project), base="main", for_item=True)
    assert res.ok and res.scope["scope"] == "selected", res.scope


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
    assert code == 3 and "wide change" in said and "ddflow gate run T1 ci --full" in said, said
    A.run(project, ref="T1")  # a plain ci run is the selection: still held
    code, said = _merge(project)
    assert code == 3, said
    A.run(project, ref="T1", full=True)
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
    assert code == 3 and "ddflow gate run T1 ci --full" in said, said
    A.run(project, ref="T1", full=True)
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
