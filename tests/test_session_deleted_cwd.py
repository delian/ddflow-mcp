"""A removed working directory must not prevent recording a session (B477916b3c4)."""

from __future__ import annotations

from ddflow.config import Config
from ddflow.infra.log import EventLog
from ddflow.services import sessions


def test_session_start_records_a_blank_cwd_after_the_cwd_is_deleted(repo, tmp_path, monkeypatch):
    log = EventLog(repo, "test")
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()

    sid = sessions.start(log, Config(), session_id="s-deleted-cwd")

    (event,) = [e for e in log.read_all() if e.kind == "session.started" and e.subject == sid]
    assert event.data["cwd"] == ""
