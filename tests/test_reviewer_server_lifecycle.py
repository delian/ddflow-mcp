"""A review owns only the server it starts (B5dd3710da6)."""

from __future__ import annotations

import json
import os
from contextlib import ExitStack
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from ddflow.services import review as reviews
from ddflow.services import reviewer_trust
from ddflow.services.review import engine

DIFF = "diff --git a/file.py b/file.py\n--- a/file.py\n+++ b/file.py\n@@ -0,0 +1 @@\n+x = 1\n"


@pytest.fixture
def local_reviewer(monkeypatch):
    reviewer = reviews.Reviewer(
        name="inert-reviewer",
        model="sample-model",
        base_url="http://127.0.0.1:9/v1",
        launch={"command": "inert fixture", "stop_after": True},
    )
    process = Mock(pid=8192, returncode=None)
    process.poll.return_value = None
    events = []

    def start(_command, *, stdout, stderr, **_kwargs):
        events.append("start")
        if stdout != engine.P.DEVNULL:
            os.write(stdout, b"fixture stdout\n")
            os.write(stderr, b"fixture stderr\n")
        return SimpleNamespace(proc=process, unavailable=None)

    def race(_reviewer, _system, requests, *_args, **_kwargs):
        events.append("review")
        return [("STATUS: NO FINDINGS", "") for _ in requests]

    def stop(p):
        assert p is process
        events.append("stop")
        process.returncode = 0

    monkeypatch.setattr(engine, "_url_ok", Mock(side_effect=[False, True]))
    monkeypatch.setattr(engine._RUNNER, "start", Mock(side_effect=start))
    monkeypatch.setattr(reviews, "_race", race)
    monkeypatch.setattr(engine.P, "stop_group", stop)
    monkeypatch.setattr(reviewer_trust, "requires_launch_approval", Mock(return_value=False))
    return reviewer, events, process


@pytest.mark.parametrize("stop_after", [True, False])
def test_review_tracks_its_server_and_obeys_stop_after(repo, local_reviewer, stop_after):
    reviewer, events, process = local_reviewer
    reviewer.launch["stop_after"] = stop_after

    result = reviews.review(reviewer, DIFF, intent="fixture", repo=repo)

    assert result.status == reviews.REVIEWED, result.reason
    assert events == ["start", "review"] + (["stop"] if stop_after else [])
    directory = repo / ".ddflow" / "local" / "reviewer-servers"
    [record] = directory.glob("*.json")
    entry = json.loads(record.read_text())["data"]
    assert entry["pid"] == process.pid
    assert entry["state"] == ("stopped" if stop_after else "running")
    assert (directory / entry["log"]).read_text() == "fixture stdout\nfixture stderr\n"


def test_review_does_not_stop_an_already_running_server(repo, monkeypatch, local_reviewer):
    reviewer, events, _process = local_reviewer
    monkeypatch.setattr(engine, "_url_ok", Mock(return_value=True))

    result = reviews.review(reviewer, DIFF, intent="fixture", repo=repo)

    assert result.status == reviews.REVIEWED, result.reason
    assert events == ["review"]


def test_review_keeps_the_launch_approval_barrier(repo, local_reviewer):
    reviewer, events, _process = local_reviewer
    reviewer_trust.requires_launch_approval.return_value = True

    result = reviews.review(reviewer, DIFF, intent="fixture", repo=repo)

    assert result.status == reviews.UNAVAILABLE
    assert "ddflow reviewers approve inert-reviewer" in result.reason
    assert events == []


def test_a_readiness_timeout_stops_the_server_group_and_keeps_the_log(repo, local_reviewer):
    reviewer, events, _process = local_reviewer
    reviewer.launch["ready_timeout_s"] = 0

    result = reviews.review(reviewer, DIFF, intent="fixture", repo=repo)

    assert result.status == reviews.UNAVAILABLE
    assert "did not become ready" in result.reason
    assert events == ["start", "stop"]
    directory = repo / ".ddflow" / "local" / "reviewer-servers"
    [record] = directory.glob("*.json")
    entry = json.loads(record.read_text())["data"]
    assert entry["state"] == "startup_failed"
    assert (directory / entry["log"]).is_file()


def test_a_cancelled_review_stops_its_server(repo, monkeypatch, local_reviewer):
    reviewer, events, _process = local_reviewer
    monkeypatch.setattr(reviews, "_race", Mock(side_effect=KeyboardInterrupt))

    with pytest.raises(KeyboardInterrupt):
        reviews.review(reviewer, DIFF, intent="fixture", repo=repo)

    assert events == ["start", "stop"]


def test_stop_after_owns_the_endpoint_until_cleanup(repo, local_reviewer):
    reviewer, events, _process = local_reviewer
    other = replace(
        reviewer,
        base_url="http://localhost:9/other",
        launch={**reviewer.launch, "ready_timeout_s": 0},
    )

    with ExitStack() as owned, ExitStack() as contender:
        assert engine.ensure_running(reviewer, repo=repo, lifetime=owned)[0]
        ready, reason = engine.ensure_running(other, repo=repo, lifetime=contender)
        assert not ready and "lock" in reason, reason
        assert events == ["start"]

    assert events == ["start", "stop"]
