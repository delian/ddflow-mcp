"""What the prompt hook of a named caller costs: its own shard, never the log (B-perf-hook-fast-path)."""

from __future__ import annotations

import pytest
from _templates import installed_project

from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import sessions as S

GOVERNS = ("ddflow/services/sessions/_record.py",)


@pytest.fixture
def project(repo):
    return installed_project(repo)


def _capture(project, text, agent="w1", sid="abc", **kw):
    cfg = Config.load(project)
    log = EventLog(project, agent, log_cfg=cfg.log)
    return S.capture_prompt(log, cfg, sid, text, tool="hook", **kw)


def _of(project, sid="h-abc"):
    return [e for e in EventLog(project, "reader").read_all() if e.subject == sid]


@pytest.fixture
def reads(monkeypatch):
    """The shards opened for a whole read of the log, from here on."""
    seen, real = [], EventLog.read_all

    def counted(self, *a, **kw):
        seen.append(self.agent_id)
        return real(self, *a, **kw)

    monkeypatch.setattr(EventLog, "read_all", counted)
    return seen


def test_a_prompt_reads_the_log_not_once(project, reads):
    _capture(project, "one")
    reads.clear()  # an append to a new shard may look at the log for itself
    assert _capture(project, "two") == "recorded" and _capture(project, "two") == "duplicate"
    assert reads == []
    assert [e.kind for e in _of(project)] == ["session.started", "session.prompt", "session.prompt"]


def test_an_ended_session_is_resumed(project):
    _capture(project, "one")
    S.end(EventLog(project, "w1"), "h-abc")
    assert _capture(project, "two") == "recorded"
    starts = [e for e in _of(project) if e.kind == "session.started"]
    assert [bool(e.data.get("resumed")) for e in starts] == [False, True]
    _capture(project, "three")
    assert len([e for e in _of(project) if e.kind == "session.started"]) == 2


def test_a_start_in_another_shard_is_said_once_more_and_folds_to_one(project):
    _capture(project, "one", agent="w1")
    _capture(project, "two", agent="w2")
    _capture(project, "three", agent="w2")
    assert [e.agent for e in _of(project) if e.kind == "session.started"] == ["w1", "w2"]
    session = fold(EventLog(project, "w1").read_all(), strict=False).sessions["h-abc"]
    assert [p["text"] for p in session.prompts] == ["one", "two", "three"]
    first = next(e for e in _of(project) if e.kind == "session.started")
    assert session.started_at == first.ts and not session.ended_at


def test_words_that_name_another_session_are_not_of_it(project):
    """The line of one session may hold the id of another: in a prompt's text."""
    _capture(project, "look at h-abc", sid="other")
    assert _capture(project, "look at h-abc") == "recorded"
    assert [e.kind for e in _of(project)] == ["session.started", "session.prompt"]


def test_a_shard_a_merge_left_out_of_order_is_read_in_log_order(project):
    """The end was written before the resuming start, and stands after it."""
    log = EventLog(project, "w1")
    _capture(project, "one")
    S.end(log, "h-abc")
    _capture(project, "two")
    lines = log.shard.read_bytes().splitlines(keepends=True)
    at = next(i for i, line in enumerate(lines) if b'"session.ended"' in line)
    log.shard.write_bytes(b"".join([*lines[:at], *lines[at + 1 :], lines[at]]))
    _capture(project, "three")
    assert len([e for e in _of(project) if e.kind == "session.started"]) == 2
