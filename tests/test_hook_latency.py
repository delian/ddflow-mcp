"""What the prompt hook of a named caller costs: the lines that name the session, never the log (B-perf-hook-fast-path)."""

from __future__ import annotations

import time

import pytest
from _templates import installed_project

from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import sessions as S
from ddflow.services.sessions import _record as SR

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


def test_a_session_another_agent_ended_is_resumed(project):
    _capture(project, "one")
    S.end(EventLog(project, "w2"), "h-abc")
    assert _capture(project, "two") == "recorded"
    assert _capture(project, "three") == "recorded"
    starts = [e for e in _of(project) if e.kind == "session.started"]
    assert [bool(e.data.get("resumed")) for e in starts] == [False, True]
    assert not fold(_of(project), strict=False).sessions["h-abc"].ended_at


def test_a_session_another_agent_started_is_not_started_again(project):
    _capture(project, "one", agent="w1")
    assert _capture(project, "one", agent="w2") == "duplicate"
    assert _capture(project, "two", agent="w2") == "recorded"
    assert [e.agent for e in _of(project) if e.kind == "session.started"] == ["w1"]


def test_only_what_was_written_since_the_last_prompt_is_looked_at(project, monkeypatch):
    _capture(project, "one")
    old, new = EventLog(project, "old"), EventLog(project, "new")
    for log in (old, new):
        log.append("session.note", "h-abc", {"text": "x"})
    long_ago = time.time() - 9999
    monkeypatch.setattr(
        SR, "_written_at", lambda p: long_ago if p == old.shard else p.stat().st_mtime
    )
    seen, real = [], SR._lines_with
    monkeypatch.setattr(SR, "_lines_with", lambda p, n: seen.append(p.stem) or real(p, n))
    assert _capture(project, "two") == "recorded"
    assert "new" in seen and "old" not in seen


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
