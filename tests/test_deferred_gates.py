"""The item gates under the deferred whole-suite run (B-deferred-run-known-limits).

Where a change would take the WHOLE suite only because the selector cannot narrow it (test
infrastructure, suite configuration, an unknown file type, a hub), and the project has a deferred
run (`[ci].full_suite_interval_s` > 0), the item's `ci` runs the guards and the tests it can name,
records itself PARTIAL (awaiting the scheduled run, never passed) and leaves the whole suite to
that run. A partial of this kind is settled for completion while the deferral is on. Nothing here
assumes a language: the plan speaks of test files and the tests hook's runner.
"""

from __future__ import annotations

import dataclasses
import os
import stat

import pytest
from conftest import run_cli
from helpers import git as _git

from ddflow.config import Config
from ddflow.core.model import GateRecord, Item
from ddflow.services import ci_scope as CS
from ddflow.services.ci_marker import marker_line

HOOKS = """\
repos:
  - repo: local
    hooks:
      - id: tests
        name: tests
        entry: pytest tests/ -m "not slow" -q
        language: system
"""


@pytest.fixture
def stubs(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("pre-commit", "exit 0\n"), ("pytest", "echo 1 passed in 0.01s\n")):
        f = bin_dir / name
        f.write_text("#!/bin/sh\n" + body)
        f.chmod(f.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


def _write(repo, files):
    for path, text in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "fixture")


@pytest.fixture
def branch(repo, stubs):
    run_cli(repo, "init")
    _write(
        repo,
        {
            # the suite the scheduled run runs: with none nothing could be left to it
            ".ddflow/config.toml": "[gate.unit_tests]\ncommand = 'pytest -q'\n",
            ".pre-commit-config.yaml": HOOKS,
            "pkg/__init__.py": "",
            "pkg/mod.py": "A = 1\n",
            "tests/conftest.py": "",
            "tests/test_mod.py": "from pkg import mod\n\ndef test_a():\n    assert mod.A\n",
        },
    )
    _git(repo, "switch", "-q", "-c", "work")
    return repo


def _cfg(repo, *, interval=14400, guards=("tests/test_mod.py",)):
    cfg = Config.load(repo)
    ci = dataclasses.replace(
        cfg.ci, full_suite_interval_s=interval, always_tests=list(guards), command=""
    )
    return dataclasses.replace(cfg, ci=ci)


def _plan(repo, cfg, requested="selected"):
    return CS.plan(cfg, repo, "main", requested=requested)


# --- the plan --------------------------------------------------------------------------------


def test_test_infrastructure_is_deferred_when_a_guard_can_run(branch):
    _write(branch, {"tests/conftest.py": "X = 1\n"})
    plan = _plan(branch, _cfg(branch))
    assert plan.scope == "selected" and plan.deferred, plan.why
    assert plan.always_command and "deferred" in plan.why
    assert plan.evidence()["deferred"] is True


def test_an_unknown_file_type_is_deferred_too(branch):
    _write(branch, {"data/blob.xyz": "x\n"})
    plan = _plan(branch, _cfg(branch))
    assert plan.scope == "selected" and plan.deferred, plan.why


def test_the_whole_suite_stays_when_the_deferral_is_off(branch):
    _write(branch, {"tests/conftest.py": "X = 1\n"})
    plan = _plan(branch, _cfg(branch, interval=0))
    assert plan.scope == "full" and not plan.deferred


def test_the_whole_suite_stays_when_nothing_can_run_in_its_place(branch):
    _write(branch, {"tests/conftest.py": "X = 1\n"})
    plan = _plan(branch, _cfg(branch, guards=()))
    assert plan.scope == "full" and not plan.deferred  # no guard, no covering test: not deferrable


def test_a_whole_suite_that_was_asked_for_is_never_deferred(branch):
    _write(branch, {"tests/conftest.py": "X = 1\n"})
    plan = _plan(branch, _cfg(branch), requested="full")
    assert plan.scope == "full" and not plan.deferred


def test_an_explicit_ci_command_is_never_deferred(branch):
    _write(branch, {"tests/conftest.py": "X = 1\n"})
    cfg = _cfg(branch)
    cfg = dataclasses.replace(cfg, ci=dataclasses.replace(cfg.ci, command="make check"))
    plan = _plan(branch, cfg)
    assert plan.scope == "full" and not plan.deferred


def test_an_ordinary_selected_change_is_not_marked_deferred(branch):
    _write(branch, {"pkg/mod.py": "A = 2\n"})
    plan = _plan(branch, _cfg(branch))
    assert plan.scope == "selected" and not plan.deferred
    assert "deferred" not in plan.evidence()


# --- the gate ----------------------------------------------------------------------------------


def test_a_deferred_ci_pass_is_recorded_partial_never_passed():
    from ddflow.services.gates import deferred_outcome as DO

    scope = {"scope": "selected", "deferred": True}
    assert DO.settle_deferred("passed", scope) == ("partial", DO.REASON)
    assert DO.settle_deferred("failed", scope)[0] == "failed"  # a real failure is a failure
    assert DO.settle_deferred("unavailable", scope)[0] == "unavailable"
    assert DO.settle_deferred("passed", {"scope": "selected"}) == ("passed", "")
    assert DO.settle_deferred("passed", {}) == ("passed", "")


def test_the_marker_a_deferred_run_prints_carries_the_flag():
    from ddflow.services.ci_marker import parse_marker

    got = parse_marker(marker_line({"scope": "selected", "deferred": True}))
    assert got["deferred"] is True


def _item_with_ci(outcome: str, scope: dict | None) -> Item:
    evidence = {"ci_scope": scope} if scope is not None else {}
    it = Item(id="T1", kind="task", title="t")
    it.gates["ci"] = GateRecord(gate="ci", outcome=outcome, evidence=evidence)
    return it


def test_a_deferred_partial_ci_is_settled_for_completion_while_the_run_is_scheduled():
    from ddflow.services.completion.rules import _deferred_ci_settles

    on = _cfg_ns(14400)
    deferred = {"scope": "selected", "deferred": True}
    assert _deferred_ci_settles(on, _item_with_ci("partial", deferred), "ci")
    assert not _deferred_ci_settles(on, _item_with_ci("partial", {"scope": "selected"}), "ci")
    assert not _deferred_ci_settles(on, _item_with_ci("partial", None), "ci")
    assert not _deferred_ci_settles(on, _item_with_ci("failed", deferred), "ci")
    assert not _deferred_ci_settles(on, _item_with_ci("partial", deferred), "unit_tests")


def test_with_the_deferral_off_nothing_would_settle_it_so_it_does_not_count():
    from ddflow.services.completion.rules import _deferred_ci_settles

    deferred = {"scope": "selected", "deferred": True}
    assert not _deferred_ci_settles(_cfg_ns(0), _item_with_ci("partial", deferred), "ci")


def _cfg_ns(interval):
    from types import SimpleNamespace as NS

    return NS(ci=NS(full_suite_interval_s=interval))


def test_the_item_itself_never_calls_a_deferred_partial_satisfied():
    deferred = {"scope": "selected", "deferred": True}
    assert not _item_with_ci("partial", deferred).gate_satisfied("ci", True)


# --- the request after a merge ---------------------------------------------------------------


def test_only_a_deferred_partial_requests_a_run_after_its_merge(branch):
    from ddflow.services.ci import deferred_run as DR
    from ddflow.services.gates import deferred_outcome as DO

    assert DO.awaits_deferred_run(_item_with_ci("partial", {"deferred": True}))
    assert not DO.awaits_deferred_run(_item_with_ci("passed", {"deferred": True}))
    assert not DO.awaits_deferred_run(_item_with_ci("partial", {"scope": "selected"}))
    cfg = _cfg(branch)
    (branch / ".ddflow" / "config.toml").write_text(
        "[gate.unit_tests]\ncommand = 'pytest -q'\n[ci]\nfull_suite_interval_s = 60\n", "utf-8"
    )
    cfg = Config.load(branch)
    assert DR.request_after_merge(branch, cfg, "T1", "a" * 40, 1.0, awaiting=False) is False
    assert DR.request_after_merge(branch, cfg, "T1", "a" * 40, 1.0, awaiting=True) is True


def test_a_ci_record_of_a_deferred_run_is_partial_through_the_shared_record(branch, monkeypatch):
    """`ddflow ci run` records through `record`: its deferred pass must not read as passed."""
    from ddflow.api.gates import Evidence, record
    from ddflow.services.gates.handrecord import CI_RUN

    run_cli(branch, "task", "add", "T1", "--title", "T1")
    out = record(
        branch,
        "T1",
        "ci",
        outcome="passed",
        evidence=Evidence(
            note="n", ran_by=CI_RUN, ci_scope={"scope": "selected", "deferred": True}
        ),
    )
    assert out.exit != 1, out.reason
    from ddflow.api._base import _load

    _log, _unused, st = _load(branch, "")
    assert st.items["T1"].gates["ci"].outcome == "partial"  # recorded, and not as passed
