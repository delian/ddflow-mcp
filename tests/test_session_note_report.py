"""Regression tests for Bdbf20ea48e: final-report note deduplication uses structured
``final_report_run`` rather than text prefix."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.config import Config
from ddflow.infra.log import EventLog
from ddflow.services import session_note_report as FNR
from ddflow.services import sessions as S


def _notes(repo: Path, session: str, item: str):
    return [
        e
        for e in EventLog(repo).read_all()
        if e.kind == "session.note" and e.subject == session and (e.data or {}).get("item") == item
    ]


def test_ordinary_note_with_final_report_prefix_does_not_suppress_final_report(repo):
    """Bdbf20ea48e: an ordinary session.note starting with '[final-report] (run 1)' must
    not suppress the run's real final report."""
    run_cli(repo, "init")
    log = EventLog(repo, "alice")
    log.append("task.added", "T1", {"title": "t", "globs": "x.py"})
    log.append(
        "item.completed",
        "T1",
        {"kind": "task", "evidence": "did it", "author_model": "m"},
    )
    cfg = Config.load(repo)
    S.note(log, cfg, "S", "[final-report] (run 1) ordinary note", item="T1")

    out = FNR.record(repo, "T1", session="S", report_body="real final report")
    assert out.exit == 0, out.reason

    notes = _notes(repo, "S", "T1")
    assert len(notes) == 2
    report_notes = [n for n in notes if (n.data or {}).get("final_report_run") == 1]
    assert len(report_notes) == 1
    assert report_notes[0].data["text"].startswith("[final-report] (run 1) ")
    assert "real final report" in report_notes[0].data["text"]


def test_final_report_dedupes_by_structured_final_report_run_including_run_zero(repo):
    """Deduplicating on ``final_report_run`` works for run 0 as well as subsequent runs,
    while ignoring ordinary notes without ``final_report_run``."""
    run_cli(repo, "init")
    log = EventLog(repo, "alice")
    log.append("task.added", "T1", {"title": "t", "globs": "x.py"})
    cfg = Config.load(repo)
    S.note(log, cfg, "S", "[final-report] (run 0) ordinary note", item="T1")

    first = FNR.record(repo, "T1", session="S", report_body="run zero report")
    assert first.exit == 0, first.reason

    second = FNR.record(repo, "T1", session="S", report_body="run zero report")
    assert second.exit == 2, second

    report_notes = [
        n for n in _notes(repo, "S", "T1") if (n.data or {}).get("final_report_run") == 0
    ]
    assert len(report_notes) == 1


def test_legacy_final_report_without_structured_field_still_dedupes_exact_report(repo):
    """Legacy final-report notes written without ``final_report_run`` still dedupe when
    the exact same report is recorded again, while unrelated prefix notes do not."""
    run_cli(repo, "init")
    log = EventLog(repo, "alice")
    log.append("task.added", "T1", {"title": "t", "globs": "x.py"})
    log.append(
        "item.completed",
        "T1",
        {"kind": "task", "evidence": "did it", "author_model": "m"},
    )
    cfg = Config.load(repo)
    S.note(log, cfg, "S", "[final-report] (run 1) did it", item="T1")

    dup = FNR.record(repo, "T1", session="S", report_body="did it")
    assert dup.exit == 2, dup
    assert len(_notes(repo, "S", "T1")) == 1

