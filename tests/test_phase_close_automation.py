"""`ddflow phase close ID` for a WORKED phase (CO-phase-close): sha ancestry, the evidence
summary, and `--dry-run` (which changes nothing)."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli
from helpers import state as _state

from ddflow.core.model import DONE, OPEN, fold
from ddflow.infra.log import EventLog
from ddflow.services import phase_close as PC


def _log(repo: Path, kind: str, subject: str, data: dict) -> None:
    EventLog(repo, "operator").append(kind, subject, data)


def _head(repo: Path) -> str:
    r = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    )
    return r.stdout.strip()


def _worked_phase(repo: Path) -> Path:
    (repo / "docs").mkdir(exist_ok=True)
    run_cli(repo, "init")
    run_cli(repo, "phase", "add", "P1", "--title", "The phase")
    run_cli(repo, "task", "add", "T1", "--title", "one", "--phase", "P1", "--globs", "a.py")
    run_cli(repo, "task", "add", "T2", "--title", "two", "--phase", "P1", "--globs", "b.py")
    _log(repo, "item.completed", "T1", {"kind": "task", "sha": _head(repo), "evidence": "did it"})
    _log(repo, "item.completed", "T2", {"kind": "task", "sha": _head(repo), "evidence": "did it"})
    return repo


def _close(repo: Path, phase: str, *, dry_run: bool = False):
    st = fold(EventLog(repo).read_all(), strict=False)
    return PC.close_worked(
        EventLog(repo, "agent-test"), st, repo, phase, base="main", dry_run=dry_run
    )


def test_a_phase_with_a_non_ancestor_sha_and_no_equivalent_refuses_naming_it(repo):
    _worked_phase(repo)
    _log(repo, "item.completed", "T1", {"kind": "task", "sha": "feed" * 10, "evidence": "did it"})
    out = _close(repo, "P1")
    assert out.exit != 0, out
    assert "T1" in out.reason, out.reason


def test_all_green_closes_with_one_event_carrying_the_evidence_summary(repo):
    _worked_phase(repo)
    out = _close(repo, "P1")
    assert out.exit == 0, (out.exit, out.reason)
    st = _state(repo)
    assert st.items["P1"].state == DONE
    assert "every DONE task's landing is reflected in main" in st.items["P1"].completion_evidence


def test_dry_run_changes_nothing(repo):
    _worked_phase(repo)
    base_before = _state(repo).items["P1"].state
    out = _close(repo, "P1", dry_run=True)
    assert out.exit == 0, (out.exit, out.reason)
    assert _state(repo).items["P1"].state == base_before == OPEN
    # dry-run writes nothing: no completion event for the phase.
    events = EventLog(repo).read_all()
    assert not [e for e in events if e.subject == "P1" and e.kind == "phase.completed"], events


def test_all_green_appends_exactly_one_completion_event(repo):
    _worked_phase(repo)
    out = _close(repo, "P1")
    assert out.exit == 0, (out.exit, out.reason)
    completions = [
        e for e in EventLog(repo).read_all() if e.subject == "P1" and e.kind == "phase.completed"
    ]
    assert len(completions) == 1, completions
    assert "every DONE task's landing is reflected in main" in completions[0].data["evidence"]
