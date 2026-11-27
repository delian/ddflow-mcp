"""Scratch projects and filed bugs shared by the obsolete-baseline-red caller tests."""

from __future__ import annotations

import sys
from pathlib import Path

from conftest import run_cli
from helpers import git as _git

from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import baseline_summary as BS

RED_ID = "tests/test_red.py::test_red"
GREEN_ID = "tests/test_red.py::test_green"
#: The header pytest prints before its short test summary (`-rA`); only what follows it counts.
SUMMARY = "=========================== short test summary info ============================\n"


def _project(repo: Path) -> str:
    """An initialised project whose unit_tests gate runs pytest; one red and one green test on
    main. Returns main's sha."""
    run_cli(repo, "init")
    cmd = f"{sys.executable} -m pytest -q -p no:cacheprovider"
    code, _out, err = run_cli(repo, "config", "--set", "gate.unit_tests.command", cmd)
    assert code == 0, err
    tests = repo / "tests"
    tests.mkdir(exist_ok=True)
    (tests / "test_red.py").write_text(
        "def test_red():\n    assert False\n\n\ndef test_green():\n    assert True\n"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "tests")
    return _git(repo, "rev-parse", "HEAD")


def _state(repo: Path):
    return fold(EventLog(repo, "probe").read_all(), strict=False)


def _file_red_bug(repo: Path, ids: list[str], bug_id: str = "B-red") -> str:
    from ddflow.api.knowledge.bugs import bug_found

    out = bug_found(
        repo,
        id=bug_id,
        agent="probe",
        severity="high",
        tags="baseline-red",
        globs=["tests/test_red.py"],
        summary=BS.summary_text("main", _git(repo, "rev-parse", "HEAD"), ids, "T", "ci"),
    )
    assert out.exit == 0, out.reason
    return str(out.data.get("fix_task") or _state(repo).bugs[bug_id].fix_task)
