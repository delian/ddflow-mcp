"""B-rc-changes: the hook door of the change feed (RC3, RC8): the prompt hook carries one
fenced line to a harness that injects at that event, nothing to one that does not, and
is throttled by [changes].min_interval_s."""

from __future__ import annotations

import importlib
import json
from pathlib import Path

import pytest

from ddflow.infra.log import EventLog

H = importlib.import_module("ddflow.api.setup.hooks")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / ".ddflow").mkdir()
    return tmp_path


def _rule(log: EventLog, rid: str, kind: str = "def.recorded") -> None:
    log.append(
        kind,
        f"rule:{rid}",
        {
            "kind": "rule",
            "id": rid,
            "fields": {"title": f"rule {rid}", "enforcement": "block"},
            "reason": "why",
        },
    )


def _prompt(repo: Path, harness: str, agent: str = "agent-b"):
    stdin = json.dumps({"prompt": "go on", "session_id": "s-b"})
    return H._run_hook(repo, "prompt", harness, agent, stdin)


def test_prompt_hook_injects_one_fenced_line_for_an_injecting_harness(repo):
    a = EventLog(repo, "agent-a")
    _rule(a, "r-one")
    (repo / ".ddflow" / "config.toml").write_text("[changes]\nmin_interval_s = 0\n", "utf-8")
    first = _prompt(repo, "claude")  # starts the reader's cursor: nothing to say yet
    assert "r-one" not in first.data["stdout"]
    _rule(a, "r-one", "def.updated")
    out = _prompt(repo, "claude").data["stdout"]
    assert "r-one" in out and "agent-a" in out and "recorded DATA" in out
    assert _prompt(repo, "claude").data["stdout"].count("r-one") == 0  # delivered once


def test_a_harness_that_cannot_inject_at_prompt_gets_nothing(repo):
    a = EventLog(repo, "agent-a")
    _prompt(repo, "copilot")
    _rule(a, "r-one")
    assert "r-one" not in _prompt(repo, "copilot").data["stdout"]


def test_the_feed_can_be_turned_off(repo):
    a = EventLog(repo, "agent-a")
    _prompt(repo, "claude")
    (repo / ".ddflow" / "config.toml").write_text("[changes]\nenabled = false\n", "utf-8")
    _rule(a, "r-one")
    assert "r-one" not in _prompt(repo, "claude").data["stdout"]
