"""Ba100810ada: the ci gate leaves its suite only to a scheduled run that can judge it.

With a unit_tests command no `[test_runner]` adapter reads (`make check`), or a pytest config that
ignores paths, ci was `partial`, the item completed on that, and every scheduled run ended
unavailable: nobody ever ran the suite. `services.suite_judge` answers for ci as for unit_tests.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import run_cli
from helpers import git as _git
from test_ci_selected_scope import _calls, _write, project, stubs  # noqa: F401 - fixtures

from ddflow.api import cirun as A
from ddflow.services.ci import deferred_run as DR

IGNORES = '[tool.pytest.ini_options]\naddopts = "--ignore=tests/slow"\n'


def _item(project, command: str, *, ini: str = "", config: str = "") -> dict:  # noqa: F811
    """T1 changes tests/conftest.py, which only the whole suite covers; its ci gate after a run."""
    if ini:
        (project / "pyproject.toml").write_text(ini)
    gate = f'[gate.unit_tests]\ncommand = "{command}"\n' if command else ""
    (project / ".ddflow" / "config.toml").write_text(
        '[gates]\ntask_pipeline = ["ci", "merge"]\n[agent]\nreviewer_family_must_differ = false\n'
        f'[ci]\nalways_tests = ["tests/test_mod.py"]\n{config}{gate}'
    )
    _git(project, "add", "-A")
    _git(project, "commit", "-qm", "cfg")
    run_cli(project, "task", "add", "T1", "--title", "t", "--globs", "tests/**")
    assert run_cli(project, "claim", "T1")[0] == 0
    tree = Path(json.loads(run_cli(project, "--json", "show", "T1")[1])["worktree"])
    _write(tree if tree.is_absolute() else project / tree, {"tests/conftest.py": "Y = 1\n"})
    A.run(project, ref="T1")
    return json.loads(run_cli(project, "--json", "show", "T1")[1])["gates"]["ci"]


@pytest.mark.parametrize(
    ("command", "ini", "said"),
    [
        ("make check", "", "no [test_runner] adapter"),
        ("npm test", "", "no [test_runner] adapter"),
        ("pytest -q tests", IGNORES, "leaves tests out"),
        ("", "", "no [gate.unit_tests] command"),
    ],
)
def test_ci_runs_a_suite_the_scheduled_run_cannot_judge(project, stubs, command, ini, said):  # noqa: F811
    ci = _item(project, command, ini=ini)
    scope = ci["evidence"]["ci_scope"]
    assert ci["outcome"] == "passed" and scope["scope"] == "full", ci
    assert said in scope["why"]
    assert _calls(stubs, "precommit")[-1] == "SKIP="  # its tests hook ran, not skipped
    assert run_cli(project, "merge", "T1")[0] == 0
    assert DR.store_for(project).requests() == []


def test_ci_still_leaves_a_suite_the_run_can_judge(project, stubs):  # noqa: F811
    ci = _item(project, "pytest -q tests")
    assert ci["outcome"] == "partial" and ci["evidence"]["ci_scope"]["deferred"] is True, ci
    assert _calls(stubs, "precommit")[-1] == "SKIP=tests,scenarios"


def test_with_the_scheduled_run_off_ci_runs_it(project, stubs):  # noqa: F811
    ci = _item(project, "pytest -q tests", config="full_suite_interval_s = 0\n")
    assert ci["outcome"] == "passed" and ci["evidence"]["ci_scope"]["scope"] == "full"
