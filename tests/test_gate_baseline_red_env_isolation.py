"""DX-baseline-red-env-isolation: a base measurement made in an environment that names the
BRANCH as the tree to import proves nothing about the base.

`on_base` runs the failing ids again in a fresh detached worktree of the base. When the
environment the run inherits carries ``PYTHONPATH`` or ``DDFLOW_LAUNCH_ROOT`` pointing at the
branch checkout, that run imports the branch's code, not the base's, so an id it reports
failing there fails for the branch's reason. The comparer must detect that leak and decline
the measurement instead of calling it baseline-red.
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from ddflow.services.gates import baseline_red as BR

ID = "tests/test_x.py::test_a"


@pytest.fixture
def branch(tmp_path: Path) -> Path:
    path = tmp_path / "branch"
    path.mkdir()
    return path


def test_leaked_by_env_is_empty_when_nothing_names_the_branch(branch: Path) -> None:
    assert BR.leaked_by_env(branch, {}) == []


def test_an_empty_pythonpath_entry_names_no_tree(branch: Path) -> None:
    # an agent shell exports PYTHONPATH=':' (cwd first); '' is the SUBPROCESS's cwd, so it
    # proves a leak about no tree.
    assert BR.leaked_by_env(branch, {"PYTHONPATH": ":"}) == []
    assert BR.leaked_by_env(branch, {"PYTHONPATH": ""}) == []


def test_a_pythonpath_entry_naming_the_branch_leaks(branch: Path) -> None:
    assert BR.leaked_by_env(branch, {"PYTHONPATH": str(branch)}) == [f"PYTHONPATH={branch}"]
    other = branch / ".." / "branch"
    assert BR.leaked_by_env(branch, {"PYTHONPATH": str(other)}) == [f"PYTHONPATH={other}"]


def test_a_launch_root_naming_the_branch_leaks(branch: Path) -> None:
    assert BR.leaked_by_env(branch, {"DDFLOW_LAUNCH_ROOT": str(branch)}) == [
        f"DDFLOW_LAUNCH_ROOT={branch}"
    ]


def test_a_pythonpath_entry_naming_another_tree_does_not_leak(branch: Path) -> None:
    assert BR.leaked_by_env(branch, {"PYTHONPATH": str(branch / "elsewhere")}) == []


def test_on_base_declines_when_the_environment_leaks_the_branch(branch: Path) -> None:
    """A run that would report the id failing on the base proves nothing when the inherited
    environment names the branch: the id is left unmeasured and the verdict is not red."""

    def run(g, c=None):
        return ("failed", {"exit": 1, "failed_tests": [ID], "summary": ["1 failed in 0.1s"]})

    found = BR.on_base(
        branch,
        "main",
        None,
        [ID],
        run,
        tree=branch,
        env={"PYTHONPATH": str(branch)},
    )
    assert found["red"] is False
    assert found["leaked"] == [f"PYTHONPATH={branch}"]
    assert found["unmeasured"] == [ID]
    assert "the base run would run the branch's code" in found["why"]


def test_gate_apply_names_the_leak_and_is_not_baseline_red(repo, monkeypatch) -> None:
    """Before this fix the leaked base run agreed with the branch and the gate was recorded
    partial/baseline-red; now the leak is detected and the gate is unavailable, never
    auto-accepted."""
    from gate_baseline_red_support import _project

    from ddflow.api import gate_baseline as GB
    from ddflow.services.gates.defs import GateDef

    _project(repo)  # the base fails test_a: so would the (leaked) branch
    monkeypatch.setattr(os, "environ", {**os.environ, "PYTHONPATH": str(repo)})
    cfg = SimpleNamespace(gates=SimpleNamespace(baseline_cache_ttl_s=0, baseline_red_auto="on"))
    ev: dict = {"failed_tests": [ID]}
    gdef = GateDef(id="unit_tests", command="pytest -q tests/")
    it = SimpleNamespace(id="T1", base="main")

    def run(g, where=None):
        return ("failed", {"exit": 1, "failed_tests": [ID], "summary": ["1 failed in 0.1s"]})

    outcome, why = GB.apply(repo, cfg, "worker", it, "unit_tests", gdef, "failed", ev, run, False)
    assert outcome == "unavailable", why
    assert ev["baseline"]["leaked"] == [f"PYTHONPATH={repo}"]
    assert ev["baseline"]["red"] is False
    assert "the base run would run the branch's code" in why
