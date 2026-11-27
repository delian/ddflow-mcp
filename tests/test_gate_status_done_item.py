"""`gate status` on a finished item names no gate as due (B14bcc6e750).

A task `ddflow decide` completed (rules, implement, standards, dedupe skipped; merge passed;
state done) printed `next = implement` and the implement instruction, as if work were still
owed. A done or abandoned item is finished: the header says so, no gate is `current`, and no
gate instruction or guidance follows. The rows still show what ran and what was skipped.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.services import approval as AP


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


def _git(where: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(where), *args], check=True, capture_output=True)


@pytest.fixture
def decided(repo):
    run_cli(repo, "init")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "ddflow")
    code, _o, err = run_cli(
        repo, "task", "add", "X-decide", "--title", "x",
        "--globs", "docs/ddflow/decisions/x.md", "--tags", "decide",
    )  # fmt: skip
    assert code == 0, err
    run_cli(
        repo, "decision", "add", "--id", "D-x", "--title", "Pick x",
        "--decision", "Use x.", "--context", "Why.", "--new",
    )  # fmt: skip
    assert run_cli(repo, "chore", "approve")[0] == 0
    assert run_cli(repo, "claim", "X-decide")[0] == 0
    code, _o, err = run_cli(repo, "decide", "X-decide", "--decision-id", "D-x", "--model", "claude")
    assert code == 0, err
    return repo


def test_a_done_decide_task_names_no_next_gate(decided):
    code, out, err = run_cli(decided, "gate", "status", "X-decide")
    assert code == 0, err
    head = out.splitlines()[0]
    assert "next =" not in head and "DONE" in head, out
    assert "When you are done" not in out and "Guidance that governs" not in out, out


def test_the_json_status_has_no_current_gate(decided):
    code, out, err = run_cli(decided, "--json", "gate", "status", "X-decide")
    assert code == 0, err
    assert json.loads(out)["current"] == ""


def test_an_abandoned_item_names_no_next_gate(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T", "--title", "t", "--globs", "src/t.py")
    assert run_cli(repo, "abandon", "T", "--reason", "not needed")[0] == 0
    code, out, err = run_cli(repo, "gate", "status", "T")
    assert code == 0, err
    head = out.splitlines()[0]
    assert "next =" not in head and "ABANDONED" in head, out


def test_an_open_item_still_names_its_next_gate(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T", "--title", "t", "--globs", "src/t.py")
    _code, out, _err = run_cli(repo, "gate", "status", "T")
    assert out.splitlines()[0].startswith("T: next = "), out
