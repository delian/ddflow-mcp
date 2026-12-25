"""A busy events lock while a review carries earlier verdicts over never costs the review
(Bcd7e75839a): the reviewers have answered, so the gate outcome is recorded all the same and the
finding whose verdict could not be written is left for the author to triage."""

from __future__ import annotations

import pytest
from test_review_reraised_refuted import _gui, _setup, _state, _triaged

import ddflow.api.review as api
from ddflow.api.review.findings import _carry_delta_verdicts, _link_refuted
from ddflow.infra.log import EventLog
from ddflow.infra.log._lock import AppendLockTimeout
from ddflow.services import gates as G

PROBE = "ran `pytest -q` twice: wait_max_s is set on every path"


@pytest.fixture
def busy(monkeypatch):
    """The events lock is held whenever a verdict is written; the tries are counted."""
    tries: list[str] = []
    real = EventLog.append

    def append(self, kind, subject, data=None, **kw):
        if kind == "review.triaged" and append.held:
            tries.append(subject)
            raise AppendLockTimeout("events.lock held by another agent")
        return real(self, kind, subject, data, **kw)

    append.held = False
    monkeypatch.setattr(EventLog, "append", append)
    return append, tries


def test_the_outcome_is_recorded_when_a_refuted_verdict_cannot_be_linked(repo, tmp_path, busy):
    append, tries = busy
    _setup(repo, tmp_path)
    _gui(repo, "critic", PROBE)
    append.held = True

    out = api.review(repo, gate="rubber_duck", item="T1")

    assert out.data["outcome"] == "failed", out.reason
    assert _state(repo).gates["rubber_duck"].outcome == "failed"
    assert _triaged(repo, "rubber_duck") == []
    assert G.triage_counts(_state(repo), "rubber_duck")["untriaged"] == 2
    assert len(tries) == 1, "one wait for the lock, not one for each finding"
    assert "could not be written" in out.data["text"]


class _BusyLog:
    def __init__(self, free: int) -> None:
        self.free, self.tries = free, 0

    def append(self, *_a, **_kw):
        self.tries += 1
        if self.tries > self.free:
            raise AppendLockTimeout("events.lock held by another agent")


class _Item:
    id = "T1"

    def __init__(self, gate: str, digests: list[str]) -> None:
        self.triage = {gate: {d: {"verdict": "refuted", "probe": PROBE} for d in digests}}


def _finding(digest: str, line: int, claim: str) -> dict:
    return {"digest": digest, "location": f"a.py:{line}", "title": claim, "detail": claim}


def test_only_the_verdicts_written_are_reported_as_linked():
    found = [_finding(d, 1, d) for d in ("one", "two", "three")]
    log, said = _BusyLog(free=1), []
    assert _link_refuted(
        log, _Item("critic", ["one", "two", "three"]), "rubber_duck", found, said.append
    ) == ["one"]
    assert log.tries == 2
    assert len(said) == 1


def test_a_delta_whose_verdict_cannot_be_carried_goes_on():
    kept = [_finding("old1", 1, "claim one"), _finding("old2", 2, "claim two")]
    mine = [_finding("new1", 11, "claim one"), _finding("new2", 12, "claim two")]
    log, said = _BusyLog(free=0), []
    item = _Item("critic", ["old1", "old2"])
    assert _carry_delta_verdicts(log, item, "critic", kept, mine, said.append) == {}
    assert log.tries == 1
    assert len(said) == 1
