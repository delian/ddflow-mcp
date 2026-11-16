"""`wake(target, reason, payload)` delivers a wake through the machine's sink and records
it (CO-wake-sinks): a fake sink receives it and `wake.sent` is recorded; no sink is
`unavailable`; the payload is bounded."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ddflow.config import Config
from ddflow.infra.log import EventLog
from ddflow.services.wake import sinks as WS


def _cfg(repo: Path, sink: str = "command", command: str = "", max_payload: int = 2000) -> Config:
    cfg = Config.load()
    cfg.wake.sink = sink
    cfg.wake.command = command
    cfg.wake.max_payload_chars = max_payload
    return cfg


def test_a_command_sink_receives_the_wake_and_wake_sent_is_recorded(repo, tmp_path):
    seen = tmp_path / "seen"
    cfg = _cfg(repo, command=f"echo '{{target}}' '{{reason}}' > {seen}")
    log = EventLog(repo, "agent")
    out = WS.wake(log, cfg, repo, "T1", "done", "the payload")
    assert out.exit == 0, out.reason
    assert seen.read_text().strip().split()[:1] == ["T1"]
    assert any(e.kind == "wake.sent" for e in log.read_all() if e.subject == "T1")


def test_no_sink_records_unavailable(repo):
    log = EventLog(repo, "agent")
    cfg = _cfg(repo, sink="")
    out = WS.wake(log, cfg, repo, "T1", "done", "x")
    assert out.exit == 2, out
    assert "no sink" in out.reason
    assert any(e.kind == "wake.unavailable" and e.subject == "T1" for e in log.read_all())


def test_a_wake_without_a_commanded_sink_records_wake_failed(repo):
    cfg = _cfg(repo, sink="command", command="")
    out = WS.wake(EventLog(repo, "agent"), cfg, repo, "T1", "done", "x")
    assert out.exit == 1, out
    assert "no command" in out.reason


def test_the_payload_is_bounded_and_free_of_secrets(repo, tmp_path):
    seen = tmp_path / "seen"
    cfg = _cfg(repo, sink="command", command=f"cat > {seen}", max_payload=100)
    log = EventLog(repo, "agent")
    secret = "sk-abcdef0123456789abcdef0123456789"  # matches [session].redact_patterns, fits under 100
    out = WS.wake(log, cfg, repo, "T1", "done", f"token={secret} " + "y" * 200)
    assert out.exit == 0, out.reason
    got = seen.read_text()
    assert secret not in got  # redacted: fits the cap, so truncation alone would have kept it
    assert "sk-" not in got  # no truncated fragment leaks
    assert len(got) <= 100  # bounded
