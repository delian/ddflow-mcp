"""`ddflow gate cancel ITEM review` ends the caller's own running review (gate-cancel-reviews).

A review holds one lock for the item, whichever gates it reviews for. Its owner may end it as any
gate run; the gates say who cancelled, and what reviewers had finished stays.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import run_cli
from test_review_terminated import _assert_gone, _gate, _setup

OK, NOTHING, REFUSED = 0, 2, 3
pytestmark = pytest.mark.skipif(os.name != "posix", reason="signals are POSIX")


@pytest.fixture
def reviewing(repo, tmp_path, monkeypatch):
    """(repo, process, its output) of a review by lane-a whose reviewer is at work."""
    for name in ("DDFLOW_AGENT", "CLAUDECODE"):
        monkeypatch.delenv(name, raising=False)
    began, slow = _setup(repo, tmp_path)
    slow.touch()
    log = tmp_path / "review.out"
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    with log.open("w") as sink:
        p = subprocess.Popen(
            [sys.executable, "-m", "ddflow", "--repo", str(repo), "--agent", "lane-a", "review",
             "T1", "--gate", "critic", "--full", "--branch", "feat"],
            stdout=sink, stderr=subprocess.STDOUT, text=True, env=env,
            start_new_session=True, cwd=str(repo),
        )  # fmt: skip
    until = time.monotonic() + 120
    while not began.exists() and time.monotonic() < until and p.poll() is None:
        time.sleep(0.1)
    assert began.exists(), log.read_text()
    yield repo, p, log
    if p.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(p.pid, signal.SIGKILL)
    p.wait(timeout=30)


def _cancel(repo, gate="review", agent="lane-a"):
    code, out, err = run_cli(repo, "gate", "cancel", "T1", gate, agent=agent)
    return code, out + err


def test_the_lane_that_started_a_review_ends_it(reviewing, tmp_path):
    repo, p, log = reviewing
    code, said = _cancel(repo, agent="lane-b")
    assert code == REFUSED and "lane-a" in said and p.poll() is None, said
    code, said = _cancel(repo)
    assert code == OK and "review was cancelled" in said, said
    assert p.wait(timeout=60) != 0 and "cancelled by lane-a" in log.read_text()
    _assert_gone(tmp_path / "reviewer.pid")
    gate = _gate(repo)
    assert gate["outcome"] == "unavailable" and "cancelled by lane-a" in gate["reason"], gate
    assert not list((repo / ".ddflow" / "runs").rglob("review.*.json"))


def test_naming_the_gate_it_reviews_says_what_to_type(reviewing):
    repo, p, _log = reviewing
    code, said = _cancel(repo, gate="critic")
    assert code == NOTHING and "ddflow gate cancel T1 review" in said, said
    assert p.poll() is None


def test_a_review_a_signal_ended_still_says_so(reviewing):
    repo, p, log = reviewing
    p.send_signal(signal.SIGTERM)
    assert p.wait(timeout=60) != 0
    assert "terminated by SIGTERM" in log.read_text() and "cancelled" not in _gate(repo)["reason"]


def test_a_detached_review_names_the_verb_not_a_kill():
    from ddflow.surfaces.commands import review as CR

    note = CR._detach_note(2618834, "/tmp/review.log", "T1")
    assert "ddflow gate cancel T1 review" in note and "kill" not in note
    # a review of a commit or a branch without an item holds no lock to name
    assert "kill -TERM -2618834" in CR._detach_note(2618834, "/tmp/review.log", "")


def test_a_cancel_over_mcp_does_not_hold_the_server():
    from ddflow.surfaces.mcp import _core

    assert "ddflow_gate_cancel" in _core.OFFLOADED
