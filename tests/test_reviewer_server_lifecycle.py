"""A review owns only the server it starts (B5dd3710da6)."""

from __future__ import annotations

import json
import os
import shlex
import sys
from contextlib import ExitStack
from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from ddflow.adapters import proc, proc_log
from ddflow.infra import fsio
from ddflow.services import review as reviews
from ddflow.services import reviewer_trust
from ddflow.services.review import engine, server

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

    monkeypatch.setattr(engine, "_url_ok", Mock(side_effect=[False, False, True, True]))
    monkeypatch.setattr(engine._RUNNER, "start", Mock(side_effect=start))
    monkeypatch.setattr(reviews, "_race", race)
    monkeypatch.setattr(engine.P, "stop_group", stop)
    monkeypatch.setattr(reviewer_trust, "requires_launch_approval", Mock(return_value=False))
    return reviewer, events, process


@pytest.mark.parametrize("stop_after", [True, False])
def test_review_tracks_its_server_and_obeys_stop_after(repo, local_reviewer, stop_after):
    reviewer, events, process = local_reviewer
    reviewer.launch["stop_after"] = stop_after
    reviewer.launch["log_max_bytes"] = 256

    result = reviews.review(reviewer, DIFF, intent="fixture", repo=repo)

    assert result.status == reviews.REVIEWED, result.reason
    assert events == ["start", "review"] + (["stop"] if stop_after else [])
    declaration = engine._RUNNER.start.call_args.args[0]
    assert shlex.split(declaration.line)[-3] == "256"
    directory = repo / ".ddflow" / "local" / "reviewer-servers"
    [record] = directory.glob("*.json")
    entry = json.loads(record.read_text())["data"]
    assert entry["pid"] == process.pid
    assert entry["state"] == ("stopped" if stop_after else "running")
    assert (directory / entry["log"]).read_text() == "fixture stdout\nfixture stderr\n"


@pytest.mark.parametrize("stale_lock", [False, True])
def test_review_does_not_stop_an_already_running_server(
    repo, monkeypatch, local_reviewer, stale_lock
):
    reviewer, events, _process = local_reviewer
    monkeypatch.setattr(engine, "_url_ok", Mock(return_value=True))
    lock = Mock(side_effect=PermissionError("read-only local state"))
    monkeypatch.setattr(server.LocalStore, "lock", lock)
    if stale_lock:
        store, key = server._store(repo, reviewer.base_url)
        path = fsio.lock_path_for(store.path(f"{key}.launch"))
        path.parent.mkdir(parents=True)
        path.touch()

    result = reviews.review(reviewer, DIFF, intent="fixture", repo=repo)

    assert result.status == reviews.REVIEWED, result.reason
    assert events == ["review"]
    lock.assert_not_called()


def test_review_keeps_the_launch_approval_barrier(repo, local_reviewer):
    reviewer, events, _process = local_reviewer
    reviewer_trust.requires_launch_approval.return_value = True

    result = reviews.review(reviewer, DIFF, intent="fixture", repo=repo)

    assert result.status == reviews.UNAVAILABLE
    assert "ddflow reviewers approve inert-reviewer" in result.reason
    assert events == []


def test_a_review_without_a_project_cannot_authorize_a_launch(monkeypatch):
    reviewer = reviews.Reviewer(
        name="inert-reviewer",
        model="sample-model",
        base_url="http://127.0.0.1:9/v1",
        launch={"command": "inert fixture"},
    )
    start = Mock()
    monkeypatch.setattr(engine._RUNNER, "start", start)
    monkeypatch.setattr(engine, "_url_ok", Mock(return_value=False))

    result = reviews.review(reviewer, DIFF, intent="fixture")

    assert result.status == reviews.UNAVAILABLE
    assert "needs approval" in result.reason
    start.assert_not_called()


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


def test_launch_log_keeps_draining_after_the_retention_limit(tmp_path):
    output = b"fixture output\n" * 20_000
    source = BytesIO(output)
    log = tmp_path / "retained.log"
    prefix = b"earlier output\n"
    log.write_bytes(prefix)

    with log.open("ab") as retained:
        proc_log._drain(source, retained, limit=64, log_path=log)

    assert log.read_bytes() == prefix + output[: 64 - len(prefix)]
    assert source.tell() == len(output)


def test_launch_log_adapter_keeps_the_command_in_its_owned_group(monkeypatch, tmp_path):
    command = "inert fixture 'with spaces'"
    log = tmp_path / "fixture output.log"
    assert shlex.split(proc_log.shell_line(command, 256, log)) == [
        "exec",
        sys.executable,
        "-P",  # never the code of the directory it is started in
        "-m",
        "ddflow.adapters.proc_log",
        "256",
        str(log),
        command,
    ]
    child = MagicMock(stdout=BytesIO())
    child.__enter__.return_value = child
    child.wait.return_value = 7
    start = Mock(return_value=child)
    stdout = proc.subprocess.STDOUT
    monkeypatch.setattr(proc, "subprocess", SimpleNamespace(Popen=start, STDOUT=stdout))

    assert proc_log._run(command, 256, log) == 7

    start.assert_called_once_with(
        command, shell=True, stdin=proc.DEVNULL, stdout=proc.PIPE, stderr=stdout
    )
