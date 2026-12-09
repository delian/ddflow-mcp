"""Regression tests for B977b78d969: identifier-bearing meeting/sharing links and uncommitted record redaction."""

from __future__ import annotations

from pathlib import Path

import pytest

from ddflow.adapters import git as GIT
from ddflow.api.knowledge.sessions import session_redact
from ddflow.config import Config
from ddflow.core import outcome as O
from ddflow.infra.log import EventLog
from ddflow.services import sessions as S

TENANT_UUID = "11111111-2222-3333-4444-555555555555"
OBJECT_UUID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

SENSITIVE_LINKS = {
    "teams-meetup": (
        "https://teams.microsoft.com/l/meetup-join/19%3ameeting_Zm9vYmFy%40thread.v2/0"
        f"?context=%7b%22Tid%22%3a%22{TENANT_UUID}%22%2c%22Oid%22%3a%22{OBJECT_UUID}%22%7d"
    ),
    "teams-meetup-decoded": (
        "https://teams.microsoft.com/l/meetup-join/19%3ameeting_Zm9vYmFy%40thread.v2/0"
        f'?context={{"Tid":"{TENANT_UUID}","Oid":"{OBJECT_UUID}"}}'
    ),
    "teams-channel": (
        f"https://teams.microsoft.com/l/channel/19%3aabc%40thread.tacv2/General"
        f"?groupId={OBJECT_UUID}&tenantId={TENANT_UUID}"
    ),
    "sharepoint": (
        "https://contoso.sharepoint.com/:w:/r/sites/secretproj/_layouts/15/Doc.aspx"
        f"?sourcedoc=%7B{TENANT_UUID}%7D&file=doc.docx&action=default"
    ),
    "sharepoint-us": "https://contoso.sharepoint.us/:w:/r/sites/Finance/Shared%20Documents/Q3.docx",
    "dropbox-scl": "https://www.dropbox.com/scl/fi/abc123def456/Deck.pptx?rlkey=secretkey123&dl=0",
    "dropbox-s": "https://www.dropbox.com/s/ab12cd34/report.pdf?dl=0",
    "onedrive": (
        "https://onedrive.live.com/edit.aspx?cid=1234567890abcdef&resid=1234567890abcdef!101"
        "&authkey=!AbCdEfGhIjK"
    ),
    "onedrive-short": "https://1drv.ms/u/s!Aq1234567890abcdef",
    "onedrive-short-upper": "HTTPS://1DRV.MS/u/s!Aq1234567890abcdef",
    "zoom": "https://acme.zoom.us/j/1234567890?pwd=SuperSecretPassword123",
    "zoom-rec": "https://us02web.zoom.us/rec/share/AbCdEf123?startTime=1700000000",
    "google-meet": "https://meet.google.com/abc-defg-hij?authuser=1",
    "google-docs": "https://docs.google.com/document/d/1AbCdEfGhIjKlMnOpQrStUvWxYz/edit?usp=sharing",
    "google-drive-open": "https://drive.google.com/open?id=1AbCdEfGhIjKlMnOpQrStUv",
    "google-drive-uc": "https://drive.google.com/uc?id=1AbCdEfGhIjKlMnOpQrStUv&export=download",
    "generic-tenant-query": f"https://app.example.com/invite?tenantId={TENANT_UUID}&role=member",
    "generic-org-path": f"https://app.example.com/organizations/{TENANT_UUID}/settings",
}

BENIGN_LINKS = [
    "https://github.com/delian/ddflow/issues/123",
    "https://docs.python.org/3/library/re.html",
    "https://example.com/plain/page?tab=1",
    "https://example.com/assets?assetid=42",
    "https://example.com/?void=1",
]


@pytest.mark.parametrize("name", sorted(SENSITIVE_LINKS))
def test_capture_prompt_redacts_identifier_bearing_links(tmp_path: Path, name: str) -> None:
    cfg = Config()
    log = EventLog(tmp_path)
    link = SENSITIVE_LINKS[name]
    out = S.capture_prompt(log, cfg, "harness-1", f"join here {link} please")
    assert out == "recorded"

    raw = "".join(p.read_text(encoding="utf-8") for p in log.shards())
    assert link not in raw, f"{name} link leaked into shard"
    assert TENANT_UUID not in raw, f"{name} tenant uuid leaked into shard"
    assert OBJECT_UUID not in raw, f"{name} object uuid leaked into shard"

    prompts = [e for e in log.read_all() if e.kind == "session.prompt"]
    assert prompts and prompts[-1].data["redactions"] >= 1
    assert "join here" in prompts[-1].data["text"]

    # Idempotent: redacting the already-redacted text changes nothing and adds 0 redactions.
    again, n_again = S.redact(prompts[-1].data["text"], cfg)
    assert again == prompts[-1].data["text"]
    assert n_again == 0


@pytest.mark.parametrize("link", BENIGN_LINKS)
def test_benign_links_are_preserved(link: str) -> None:
    cfg = Config()
    clean, n = S.redact(f"see {link} for details", cfg)
    assert link in clean
    assert n == 0


def test_event_writer_redacts_identifier_bearing_link_on_append(tmp_path: Path) -> None:
    log = EventLog(tmp_path)
    link = SENSITIVE_LINKS["teams-meetup"]
    log.append("session.note", "s1", {"text": f"pasted {link}", "item": ""})
    raw = "".join(p.read_text(encoding="utf-8") for p in log.shards())
    assert TENANT_UUID not in raw
    assert OBJECT_UUID not in raw
    assert "teams.microsoft.com" not in raw


def _git(repo: Path, *args: str) -> None:
    res = GIT.run(repo, *args)
    assert res.ok, res.text()


def _init_repo(repo: Path) -> None:
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "commit.gpgsign", "false")
    (repo / "README.md").write_text("init\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "init")


def test_session_redact_rewrites_uncommitted_record_and_keeps_log_valid(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    log = EventLog(tmp_path, agent_id="agent-1")
    secret_phrase = "unredacted-internal-meeting-slug-xyz"
    ev = log.append(
        "session.prompt", "s1", {"text": f"hello {secret_phrase}", "item": "", "redactions": 0}
    )

    out = session_redact(tmp_path, ev.id, reason="remove pasted link", agent="agent-1")
    assert out.exit == O.OK, repr(out)

    raw = "".join(p.read_text(encoding="utf-8") for p in log.shards())
    assert secret_phrase not in raw
    assert "[REDACTED]" in raw
    assert log.verify() == []


def test_session_redact_refuses_already_committed_record(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    log = EventLog(tmp_path, agent_id="agent-1")
    secret_phrase = "committed-meeting-slug-xyz"
    ev = log.append(
        "session.prompt", "s1", {"text": f"hello {secret_phrase}", "item": "", "redactions": 0}
    )
    _git(tmp_path, "add", ".ddflow")
    _git(tmp_path, "commit", "-m", "commit event")

    out = session_redact(tmp_path, ev.id, reason="too late", agent="agent-1")
    assert out.exit == O.REFUSED
    raw = "".join(p.read_text(encoding="utf-8") for p in log.shards())
    assert secret_phrase in raw


def test_session_redact_refuses_staged_in_index_record(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    log = EventLog(tmp_path, agent_id="agent-1")
    secret_phrase = "staged-meeting-slug-xyz"
    ev = log.append(
        "session.prompt", "s1", {"text": f"hello {secret_phrase}", "item": "", "redactions": 0}
    )
    _git(tmp_path, "add", ".ddflow")

    out = session_redact(tmp_path, ev.id, reason="staged before commit", agent="agent-1")
    assert out.exit == O.REFUSED


def test_session_redact_fails_closed_when_git_history_probe_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _init_repo(tmp_path)
    log = EventLog(tmp_path, agent_id="agent-1")
    secret_phrase = "probe-failure-slug-xyz"
    ev = log.append(
        "session.prompt", "s1", {"text": f"hello {secret_phrase}", "item": "", "redactions": 0}
    )
    real_run = GIT.run

    def fake_run(repo, *args, **kwargs):
        if args and args[0] == "log":
            return GIT.GitResult(code=1, out="", err="fatal: simulated timeout", timed_out=True)
        return real_run(repo, *args, **kwargs)

    monkeypatch.setattr(GIT, "run", fake_run)
    out = session_redact(tmp_path, ev.id, reason="probe failed", agent="agent-1")
    assert out.exit == O.FAIL
    raw = "".join(p.read_text(encoding="utf-8") for p in log.shards())
    assert secret_phrase in raw


def test_session_redact_rewrites_duplicate_event_across_multiple_shards(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    log1 = EventLog(tmp_path, agent_id="agent-1")
    secret_phrase = "dup-shard-meeting-slug-xyz"
    ev = log1.append(
        "session.prompt", "s1", {"text": f"hello {secret_phrase}", "item": "", "redactions": 0}
    )
    shard2 = log1.dir / "agent-2.jsonl"
    shard2.write_text(log1.shard.read_text(encoding="utf-8"), encoding="utf-8")

    out = session_redact(tmp_path, ev.id, reason="dup across shards", agent="agent-1")
    assert out.exit == O.OK, repr(out)
    for p in log1.shards():
        assert secret_phrase not in p.read_text(encoding="utf-8")


def test_session_redact_fails_on_missing_event_or_field(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    log = EventLog(tmp_path, agent_id="agent-1")
    ev = log.append("session.prompt", "s1", {"text": "hello", "item": "", "redactions": 0})

    missing_ev = session_redact(tmp_path, "nonexistent-id", agent="agent-1")
    assert missing_ev.exit == O.FAIL

    missing_field = session_redact(tmp_path, ev.id, field="nosuchfield", agent="agent-1")
    assert missing_field.exit == O.FAIL
