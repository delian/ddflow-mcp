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
    secret = (
        "sk-abcdef0123456789abcdef0123456789"  # matches [session].redact_patterns, fits under 100
    )
    out = WS.wake(log, cfg, repo, "T1", "done", f"token={secret} " + "y" * 200)
    assert out.exit == 0, out.reason
    got = seen.read_text()
    assert secret not in got  # redacted: fits the cap, so truncation alone would have kept it
    assert "sk-" not in got  # no truncated fragment leaks
    assert len(got) <= 100  # bounded


_HOSTILE = "x$(touch {m}1); touch {m}2 `touch {m}3`\ntouch {m}4 ' \" \\ ${{IFS}}"


def test_hostile_wake_data_is_data_never_a_command(repo, tmp_path):
    """Bb3db52beba: target, reason and payload reach the command as data in its environment;
    the shell never parses them, however they are quoted in the operator's template."""
    # a relative marker: the data is redacted before it is handed over, and an absolute path under a
    # home directory (where the project's temp folder is) would not survive that as written
    m = "pwned"
    got = tmp_path / "got"
    hostile = _HOSTILE.format(m=m)
    template = (
        f"printf '%s|%s|%s' {{target}} \"{{reason}}\" '{{payload}}' > {got}; "
        f"printf '%s' \"$DDFLOW_WAKE_PAYLOAD\" > {got}.env"
    )
    cfg = _cfg(repo, command=template)
    out = WS.wake(EventLog(repo, "agent"), cfg, repo, hostile, hostile, hostile)
    assert out.exit == 0, out.reason
    assert not list(tmp_path.glob("pwned*")) and not list(repo.glob("pwned*")), (
        "a hostile value was executed"
    )
    assert got.read_text() == f"{hostile}|{hostile}|{hostile}"
    assert Path(f"{got}.env").read_text() == hostile


def test_a_wake_command_is_bounded_by_its_timeout(repo):
    cfg = _cfg(repo, command="sleep 30")
    cfg.wake.command_timeout_s = 1
    out = WS.wake(EventLog(repo, "agent"), cfg, repo, "T1", "done", "x")
    assert out.exit == 1, out
    assert "timed out" in out.reason


def test_the_sink_has_no_bandit_finding():
    """Bb3db52beba / the CI bandit hook: no shell=True site is left in the wake sink."""
    import shutil
    import subprocess

    import pytest

    uv = shutil.which("uv")
    if not uv:
        pytest.skip("uv is not installed: bandit cannot run")
    path = Path(WS.__file__)
    r = subprocess.run(  # nosec B603
        [uv, "run", "--no-project", "--with", "bandit", "bandit", "-q", "-ll", str(path)],
        capture_output=True,
        text=True,
        timeout=300,
    )
    if r.returncode != 0 and "Issue:" not in r.stdout:
        pytest.skip(f"bandit could not run (offline?): {r.stderr[-200:]}")
    assert r.returncode == 0, r.stdout[-800:]
