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
        if e.kind == "session.note" and e.subject == session and (e.data or {}).get("item") == item
    ]


def test_the_report_is_a_session_note_and_a_secret_is_redacted(repo):
    _fixture(repo)
    secret = "gsk_0123456789ABCDEFabcdef"  # a groq shape the log redactor matches
    out = FNR.record(repo, "T1", session="S", report_body=f"did it; secret {secret}")
    assert out.exit == 0, out.reason
    notes = _notes(repo, "S", "T1")
    assert notes, "no report note recorded"
    text = " ".join(n.data["text"] for n in notes)
    assert "did it" in text  # the report body reached the note
    assert secret not in text  # the secret value was redacted


def test_a_secret_cut_at_the_cap_is_redacted_not_truncated(repo):
    # r-secrets: redaction runs on the FULL report before the cap, so a secret cut at the
    # boundary is replaced whole -- a truncate-first cut would keep its surviving head.
    secret = "gsk_0123456789ABCDEFabcdef"
    run_cli(repo, "config", "--set", "session.report_note_chars", "1")  # cap = max(1, 1) * 4
    EventLog(repo, "alice").append("task.added", "T1", {"title": "t", "globs": "x.py"})
    out = FNR.record(repo, "T1", session="S", report_body=secret)
    assert out.exit == 0, out.reason
    notes = _notes(repo, "S", "T1")
    assert notes, (
        "no report note recorded"
    )  # a truncate-first regression must land a note to be caught
    text = " ".join(n.data["text"] for n in notes)
    assert text.startswith("[final-report]")  # the report marker, not an empty or stray note
    assert "gsk_" not in text  # the head a truncate-first cap would have stored


def test_a_second_record_adds_no_duplicate(repo):
    _fixture(repo)
    FNR.record(repo, "T1", session="S", report_body="did it")
    first = _notes(repo, "S", "T1")
    assert first, "the first record for this run landed its note"
    out = FNR.record(repo, "T1", session="S", report_body="did it")
    assert out.exit == 2, out  # already noted this run
    assert len(_notes(repo, "S", "T1")) == len(first)


def test_a_retried_release_records_its_new_report(repo):
    # A stopped (released) agent that retries and stops again with a different report is a new
    # run, so its report is recorded too -- not silently dropped as "already noted this run".
    run_cli(repo, "init")
    log = EventLog(repo, "alice")
    log.append("task.added", "T1", {"title": "t", "globs": "x.py"})
    log.append("lease.released", "T1", {"reason": "stopped"})
    out1 = FNR.record(repo, "T1", session="S", report_body="stopped")
    assert out1.exit == 0, out1.reason
    assert len(_notes(repo, "S", "T1")) == 1
    log.append("lease.released", "T1", {"reason": "stopped again"})
    out2 = FNR.record(repo, "T1", session="S", report_body="stopped again")
    assert out2.exit == 0, out2
    assert len(_notes(repo, "S", "T1")) == 2


def test_an_uncrappable_report_records_nothing(repo):
    run_cli(repo, "init")
    out = FNR.record(repo, "NOPE")
    assert out.exit != 0, out
    assert not _notes(repo, "S", "NOPE")


def test_a_soft_failure_building_the_report_is_said_not_swallowed(repo, monkeypatch):
    # The completion survives a report that cannot be built, and SAYS nothing was recorded
    # (a crashed agent with no report "records nothing and says so").
    from ddflow.api.lifecycle.complete import finish

    def boom(*a, **k):
        raise OSError("disk gone")

    monkeypatch.setattr(finish, "item_report", boom)
    said = finish._final_report_note(repo, "T1", "alice")
    assert "no final report recorded" in said and "OSError" in said
