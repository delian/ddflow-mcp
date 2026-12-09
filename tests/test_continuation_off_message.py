"""The Stop continuation's off switch belongs to the operator, not the agent."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cli_helpers import run_cli

AGENT = "lane-off-message"


def _hook(repo: Path, event: str, payload: dict) -> tuple[int, str, str]:
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "ddflow",
            "--repo",
            str(repo),
            "--agent",
            AGENT,
            "hooks",
            "run",
            event,
            "--harness",
            "claude",
        ],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        cwd=repo,
        timeout=300,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
    )
    return proc.returncode, proc.stdout, proc.stderr


def _stop(repo: Path, *, sid: str = "s-1", agent_message: str = "") -> dict:
    code, out, err = _hook(
        repo,
        "stop",
        {
            "session_id": sid,
            "stop_hook_active": False,
            "last_assistant_message": agent_message,
        },
    )
    assert code == 0, err
    return json.loads(out) if out.strip().startswith("{") else {}


def _prompt(repo: Path, text: str) -> str:
    code, out, err = _hook(repo, "prompt", {"session_id": "s-1", "prompt": text})
    assert code == 0, err
    return out


@pytest.fixture
def proj(repo, monkeypatch, tmp_path):
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    (tmp_path / "gitconfig").write_text("[user]\n\tname = t\n\temail = t@example.com\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "X-1", "--title", "work", "--globs", "src/x/*.py")
    return repo


def test_only_an_operator_prompt_controls_session_continuation(proj):
    initial = _stop(proj, agent_message="continue off")
    assert initial.get("decision") == "block", initial
    reason = initial["reason"]
    assert "The operator can say `continue off` as a whole prompt" in reason
    assert "If you must not continue, answer with the reason and stop." in reason
    assert "To stop this for the session, say `continue off`" not in reason

    # Agent-facing Stop output and an agent's own message never change operator-owned mode.
    assert _stop(proj, agent_message="continue off").get("decision") == "block"

    assert "continuation off" in _prompt(proj, "continue off")
    assert _stop(proj, agent_message="continue on") == {}
    assert _stop(proj, agent_message="continue on") == {}

    assert "follows the configuration" in _prompt(proj, "continue on")
    assert _stop(proj).get("decision") == "block"


def test_project_off_prevents_every_session_from_claiming_until_explicitly_lifted(proj):
    for mode in ("off", "auto"):
        code, out, err = run_cli(proj, "config", "continuation.mode", mode, "--local")
        assert code == 0, out + err
        expected = {} if mode == "off" else "block"
        for sid in ("s-1", "s-2"):
            assert _stop(proj, sid=sid).get("decision", {}) == expected
