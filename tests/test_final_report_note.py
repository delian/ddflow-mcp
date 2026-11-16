"""The agent's final report recorded as a searchable, redacted session note
(AM-final-report-note)."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.infra.log import EventLog
from ddflow.services import session_note_report as FNR


def _fixture(repo: Path) -> None:
    run_cli(repo, "init")
    log = EventLog(repo, "alice")
    log.append("task.added", "T1", {"title": "t", "globs": "x.py"})
    log.append(
        "item.completed",
        "T1",
        {"kind": "task", "evidence": "did it; secret abcd1234ef", "author_model": "m"},
    )


def _notes(repo: Path, session: str, item: str):
    return [
        e
        for e in EventLog(repo).read_all()
        if e.kind == "session.note" and (e.data or {}).get("item") == item
    ]


def test_the_report_is_a_session_note_and_a_secret_is_redacted(repo):
    _fixture(repo)
    out = FNR.record(repo, "T1")
    assert out.exit == 0, out.reason
    notes = _notes(repo, out.data["session"], "T1")
    assert notes, "no report note recorded"
    assert "abcd1234ef" not in " ".join(n.data["text"] for n in notes)  # the value was redacted


def test_a_second_record_adds_no_duplicate(repo):
    _fixture(repo)
    FNR.record(repo, "T1")
    first = _notes(repo, FNR.record(repo, "T1") if False else "S", "T1")
    out = FNR.record(repo, "T1")
    assert out.exit == 2, out  # already noted this run
    assert len(_notes(repo, "S", "T1")) == len(first)


def test_an_uncrappable_report_records_nothing(repo):
    run_cli(repo, "init")
    out = FNR.record(repo, "NOPE")
    assert out.exit != 0, out
    assert not _notes(repo, "S", "NOPE")
