"""The suite a gate leaves to the scheduled run, in projects of other kinds, through the real commands.

The independent review of 1ed05511ad found that the unit_tests gate left its suite to a scheduled
run that could never judge it (B3467436066): with `make check`, `npm test` or a pytest config that
ignores paths, no test ever ran and the item completed. The other findings of that review that
live beside it are here too: the owed run lost behind a baseline-red result (Bd169c036a9), a force
option that did nothing for the item's own holder (Bbd731962d3), and a leftover request that
rewrote a ci that had passed (B98716017cf).
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from conftest import run_cli
from helpers import git_quiet as _git

from ddflow.services.ci import deferred_run as DR

PYTEST = f"{sys.executable} -m pytest -q tests"
CONFTEST = "import pathlib, sys\nsys.path.insert(0, str(pathlib.Path(__file__).parent))\n"
#: Two tests reach x.py, which is a hub at one importer; `test_far` is reached by neither.
TESTS = {
    "conftest.py": CONFTEST,
    "tests/test_a.py": "import x\n\n\ndef test_a():\n    assert x.A\n",
    "tests/test_b.py": "import x\n\n\ndef test_b():\n    assert x.A\n",
    "tests/test_far.py": "def test_far():\n    assert True\n",
}
RED = {**TESTS, "tests/test_a.py": "import x\n\n\ndef test_a():\n    assert not x\n"}


@pytest.fixture
def project(repo, monkeypatch, tmp_path):
    """``project(command, ...)``: a repository whose item T1 changed x.py; its worktree."""
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "npm").write_text(
        f'#!/bin/sh\necho "npm $*" >> "{tmp_path}/ran"\nexit ${{NPM_EXIT:-0}}\n'
    )
    (bin_ / "npm").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_}{os.pathsep}{os.environ['PATH']}")

    def make(command, *, pipeline='["unit_tests", "merge"]', files=None, config="", worktree=True):
        run_cli(repo, "init")
        (repo / "Makefile").write_text(f"check:\n\t@echo make >> {tmp_path}/ran\n")
        for name, text in {"x.py": "A = 1\n", **(files or {})}.items():
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(text)
        (repo / ".ddflow" / "config.toml").write_text(
            f"[gates]\ntask_pipeline = {pipeline}\nunit_tests_hub_importers = 1\n"
            "[agent]\nreviewer_family_must_differ = false\n"
            f'[gate.unit_tests]\ncommand = "{command}"\n{config}'
        )
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "project")
        # a run that just started: the merge leaves its request and starts no run of its own
        DR.store_for(repo).note_start(time.time())
        run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "x.py")
        code, out, err = run_cli(repo, "claim", "T1")
        assert code == 0, out + err
        tree = Path(_show(repo).get("worktree") or repo) if worktree else repo
        tree = tree if tree.is_absolute() else repo / tree
        (tree / "x.py").write_text("A = 2\n")
        _git(tree, "add", "-A")
        _git(tree, "commit", "-qm", "x")
        return tree

    return make


def _show(repo) -> dict:
    return json.loads(run_cli(repo, "--json", "show", "T1")[1])


def _ran(tmp_path) -> list[str]:
    log = tmp_path / "ran"
    return log.read_text().splitlines() if log.exists() else []


def _requests(repo) -> list[str]:
    return [r.item for r in DR.store_for(repo).requests()]


def _land(repo) -> dict:
    """Merge and complete T1 as a lane does."""
    code, out, err = run_cli(repo, "merge", "T1")
    assert code == 0, out + err
    run_cli(repo, "complete", "T1", "--model", "claude-opus-5-6")
    return _show(repo)


# --- a suite the scheduled run cannot judge (B3467436066) ------------------------------------


@pytest.mark.parametrize("command", ["make check", "npm test"])
def test_a_suite_no_runner_reads_runs_in_the_gate(project, repo, tmp_path, command):
    project(command)
    code, out, err = run_cli(repo, "gate", "run", "T1", "unit_tests")
    assert code == 0, out + err
    assert _ran(tmp_path) == [command.split()[0] if "make" in command else command]
    done = _land(repo)
    assert done["state"] == "done" and done["gates"]["unit_tests"]["outcome"] == "passed"
    assert _requests(repo) == []  # nothing is owed: it ran


def test_its_failure_fails_the_gate(project, repo, tmp_path, monkeypatch):
    monkeypatch.setenv("NPM_EXIT", "1")
    project("npm test")
    assert run_cli(repo, "gate", "run", "T1", "unit_tests")[0] == 1
    assert _show(repo)["gates"]["unit_tests"]["outcome"] == "failed" and _ran(tmp_path)


def test_a_suite_whose_config_ignores_paths_runs_in_the_gate(project, repo):
    ini = '[tool.pytest.ini_options]\naddopts = "--ignore=tests/slow"\n'
    project(PYTEST, files={**TESTS, "pyproject.toml": ini})
    code, out, err = run_cli(repo, "gate", "run", "T1", "unit_tests")
    unit = _show(repo)["gates"]["unit_tests"]
    assert code == 0 and unit["outcome"] == "passed", out + err
    assert unit["evidence"]["scope"] == "full" and "3 passed" in str(unit["evidence"]["summary"])


def test_with_no_scheduled_run_the_suite_runs_in_the_gate(project, repo):
    project(PYTEST, files=TESTS, config="[ci]\nfull_suite_interval_s = 0\n")
    code, out, err = run_cli(repo, "gate", "run", "T1", "unit_tests")
    unit = _show(repo)["gates"]["unit_tests"]
    assert code == 0 and unit["outcome"] == "passed", out + err
    assert "3 passed" in str(unit["evidence"]["summary"])


def test_an_item_worked_in_the_primary_has_no_merge_to_request_the_run(project, repo):
    project(PYTEST, files=TESTS, config="[worktree]\nenabled = false\n", worktree=False)
    code, out, err = run_cli(repo, "gate", "run", "T1", "unit_tests")
    unit = _show(repo)["gates"]["unit_tests"]
    assert code == 0 and unit["outcome"] == "passed", out + err
    assert "3 passed" in str(unit["evidence"]["summary"])


def test_a_suite_the_run_can_judge_is_still_left_to_it_and_settled(project, repo):
    """The other side of the rule: a plain pytest project runs the reached tests, owes the rest,
    and the scheduled run settles exactly that gate."""
    from ddflow.api import cirun

    project(PYTEST, files=TESTS)
    assert run_cli(repo, "gate", "run", "T1", "unit_tests")[0] == 2
    unit = _show(repo)["gates"]["unit_tests"]
    assert unit["outcome"] == "partial" and "2 passed" in str(unit["evidence"]["summary"]), unit
    # merged, not completed: a completed item's gate cannot be settled yet (its own bug)
    assert run_cli(repo, "merge", "T1")[0] == 0 and _requests(repo) == ["T1"]
    ran = cirun.deferred(repo, run=True)
    assert ran.exit == 0, (ran.reason, ran.data)
    assert _show(repo)["gates"]["unit_tests"]["outcome"] == "passed" and _requests(repo) == []


@pytest.mark.parametrize("pipeline", ['["unit_tests"]', '["unit_tests", "merge"]'])
def test_an_item_merged_by_hand_completes_only_once_its_suite_ran(project, repo, pipeline):
    project(PYTEST, files=TESTS, pipeline=pipeline)
    run_cli(repo, "gate", "run", "T1", "unit_tests")
    _git(repo, "merge", "--no-ff", "-m", "by hand", "ddflow/T1")
    if "merge" in pipeline:
        run_cli(repo, "gate", "record", "T1", "merge", "--outcome", "passed", "--evidence", "x")
    code, _out, err = run_cli(repo, "complete", "T1", "--model", "claude-opus-5-6")
    assert code == 3 and "no landing of T1 is on record" in err, err
    forced = ["--force", "--reason", "merged by hand"]  # the way out the refusal names
    code, out, err = run_cli(repo, "gate", "run", "T1", "unit_tests", *forced)
    assert code == 0 and "3 passed" in str(_show(repo)["gates"]["unit_tests"]["evidence"]), (
        out + err
    )
    code, out, err = run_cli(repo, "complete", "T1", "--model", "claude-opus-5-6")
    assert code == 0, out + err


def test_the_scheduled_run_cannot_be_owed_by_a_refused_gate():
    """A review asked whether a gate that refuses until ci passed could also be left to the run as
    "ci left it": it cannot. The refusal needs a ci that is no deferred partial of this tree."""
    from ddflow.services import testscope as TSC

    ci = NS(outcome="partial", evidence={"tree_sha": "x+clean", "ci_scope": {"deferred": True}})
    it = NS(gates={"ci": ci}, id="T1")
    assert TSC._ci_excused(None, it, Path("."), False, True) == ("", False)


# --- the debt beside a baseline-red result (Bd169c036a9) --------------------------------------


def test_a_baseline_red_selection_still_owes_the_whole_suite(project, repo):
    project(PYTEST, files=RED)
    assert run_cli(repo, "gate", "run", "T1", "unit_tests")[0] == 2
    unit = _show(repo)["gates"]["unit_tests"]
    assert unit["outcome"] == "partial" and unit["reason"].startswith("baseline-red"), unit
    assert "scheduled" in unit["reason"]
    _land(repo)
    assert _requests(repo) == ["T1"]
    DR.store_for(repo).settle(
        DR.store_for(repo).requests()
    )  # a lost request comes back from the gate
    from ddflow.api._base import _load

    DR.rebuild_from_gates(DR.store_for(repo), _load(repo, "")[2].items, now=1.0)
    assert _requests(repo) == ["T1"]


def test_the_owed_run_accepts_no_baseline_red_by_itself(project, repo):
    """The debt is no acceptance: with the automatic one off, a person still decides."""
    project(PYTEST, files=RED)
    path = repo / ".ddflow" / "config.toml"
    path.write_text(path.read_text().replace("[agent]", 'baseline_red_auto = "off"\n[agent]', 1))
    _git(repo, "commit", "-qam", "off")
    assert run_cli(repo, "gate", "run", "T1", "unit_tests")[0] == 2
    code, _out, err = run_cli(repo, "merge", "T1")
    assert code == 3 and "only a person accepts" in err


# --- the holder's force (Bbd731962d3) ---------------------------------------------------------


def test_the_holders_force_runs_the_whole_suite(project, repo):
    project(PYTEST, files=TESTS)
    code, out, err = run_cli(
        repo, "gate", "run", "T1", "unit_tests", "--force", "--reason", "all of it"
    )
    unit = _show(repo)["gates"]["unit_tests"]
    assert code == 0 and unit["outcome"] == "passed", out + err
    assert unit["evidence"]["scope"] == "full" and "3 passed" in str(unit["evidence"]["summary"])
    assert "force" in unit["evidence"]["scope_why"] and "WHOLE suite" in err


def test_the_holders_force_also_passes_the_refusal_to_rerun_ci(project, repo):
    project(PYTEST, files=TESTS, pipeline='["ci", "unit_tests", "merge"]')
    assert run_cli(repo, "gate", "run", "T1", "unit_tests")[0] == 3
    code, out, err = run_cli(
        repo, "gate", "run", "T1", "unit_tests", "--force", "--reason", "all of it"
    )
    assert code == 0, out + err
    assert "3 passed" in str(_show(repo)["gates"]["unit_tests"]["evidence"]["summary"])


# --- a request nothing is owed for any more (B98716017cf) --------------------------------------


@pytest.mark.parametrize("state", ["passed", "failed"])
def test_a_leftover_request_does_not_rewrite_gates_that_passed(project, repo, state):
    from ddflow.api.cirun_deferred import record_deferred_outcome
    from ddflow.infra.log import EventLog

    project(PYTEST, files=TESTS, pipeline='["ci", "unit_tests", "merge"]')
    log = EventLog(repo)
    log.append("gate.passed", "T1", {"gate": "ci", "evidence": {"ci_scope": {"scope": "selected"}}})
    log.append("gate.passed", "T1", {"gate": "unit_tests", "evidence": {"scope": "covered"}})
    before = _show(repo)["gates"]
    record_deferred_outcome(repo, "T1", state, NS(why="found", failing=("t::x",), evidence={}))
    assert _show(repo)["gates"] == before
