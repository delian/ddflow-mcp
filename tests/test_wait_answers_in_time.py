"""B-wait-outlasts-its-timeout: `ddflow wait --timeout 90` answered after 108 to 113 seconds. The time
its own start and first read of the log took came on top, and it began another read, 15 seconds long,
right before the deadline. A lane whose shell ends a command after 110 seconds got no answer at all."""

from __future__ import annotations

import time

import pytest
from _cli_helpers import _python, run_cli_here
from _templates import installed_project
from conftest import run_cli

from ddflow.adapters.fakes.clock import FakeClock
from ddflow.api import lifecycle as A
from ddflow.api.lifecycle import wait_approval as WA
from ddflow.api.lifecycle import wait_asks as WK
from ddflow.core import outcome as O
from ddflow.infra.log import EventLog
from ddflow.services import jobs as J
from ddflow.surfaces import startup
from ddflow.surfaces.commands import lifecycle as LC

LOAD_S = 15.0


@pytest.fixture
def clock(repo, monkeypatch) -> FakeClock:
    """A project with a running job, whose log takes LOAD_S to read and never stands still."""
    monkeypatch.delenv("DDFLOW_AGENT", raising=False)
    fake, real, log = FakeClock(), WA._load, EventLog(repo, "busy")
    fake.reads = 0
    log.append(
        "job.started",
        "J1",
        {"item": "", "command": "x", "pid": 1, "host": J.host(), "log": "j.log", "role": "suite"},
    )

    def slow(*args):
        got = real(*args)
        fake.advance(LOAD_S)
        fake.reads += 1
        log.append("session.note", "s", {"text": "another lane works"})
        return got

    for module in (WA, WK):
        monkeypatch.setattr(module, "CLOCK", fake)
    monkeypatch.setattr(WA, "_load", slow)
    return fake


def _spent(clock) -> float:
    """What the wait did with the time: its reads of the log and the sleeps it asked for."""
    return clock.reads * LOAD_S + sum(clock.slept)


@pytest.mark.parametrize("what", [{"job": "J1"}, {"asks": "all"}])
def test_the_answer_comes_within_the_time_given(repo, clock, what):
    began = clock.monotonic()
    clock.advance(3)  # the start of python and the imports
    out = A.wait(repo, timeout_s=90, poll_s=2, began=began, agent="lane", **what)
    assert out.exit == O.NOTHING, out
    assert 90 - LOAD_S <= 3 + _spent(clock) <= 90.001
    assert out.data["waited_s"] == round(3 + _spent(clock))


def test_a_caller_that_names_no_start_is_answered_in_time_too(repo, clock):
    assert A.wait(repo, job="J1", timeout_s=40, poll_s=2, agent="lane").exit == O.NOTHING
    assert _spent(clock) <= 40.001


def test_a_first_read_longer_than_the_whole_time_still_answers(repo, clock):
    out = A.wait(repo, job="J1", timeout_s=5, poll_s=2, agent="lane")
    assert out.exit == O.NOTHING and "still running" in out.reason
    assert clock.reads == 1 and not clock.slept


def test_a_job_that_ends_in_the_last_seconds_is_seen_without_reading_the_log(
    repo, clock, monkeypatch
):
    began, real = clock.monotonic(), J.status

    def status(job):
        over = clock.monotonic() - began > 84
        return J.Status("over", "exited 0") if over else real(job)

    monkeypatch.setattr(WA.J, "status", status)
    out = A.wait(repo, job="J1", timeout_s=90, poll_s=2, began=began, agent="lane")
    assert out.ok and out.data["ready"] == ["J1"], out
    assert _spent(clock) <= 90


def test_an_item_wait_counts_what_went_before_it(repo):
    installed_project(repo)
    for item in ("T1", "T2"):
        run_cli(repo, "task", "add", item, "--title", f"{item} fixture", "--globs", "src/a.py")
    assert A.claim(repo, "T1", no_worktree=True, agent="holder").ok
    now = time.monotonic()
    out = A.wait(repo, item="T2", timeout_s=600, poll_s=0.05, began=now - 600, agent="lane")
    assert out.exit == O.NOTHING and out.data["waited_s"] >= 600, out
    assert out.data["holders"][0]["holder"] == "holder"


def test_the_command_hands_over_when_it_started(repo, monkeypatch):
    got = {}
    answer = O.nothing("wait", "still blocked")
    monkeypatch.setattr(LC.A, "wait", lambda _repo, **kw: got.update(kw) or answer)
    monkeypatch.setattr(startup, "STARTED", [123.0])
    assert run_cli_here(repo, "wait", "--timeout", "5")[0] == O.NOTHING
    assert got["began"] == 123.0 and got["timeout_s"] == 5
    monkeypatch.setattr(startup, "STARTED", [])  # inside a longer process nothing is known of it
    run_cli_here(repo, "wait", "--timeout", "5")
    assert got["began"] is None


def test_a_process_of_its_own_notes_its_start_once(repo):
    code = (
        "import sys, time; from ddflow.surfaces import startup; before = time.monotonic();"
        "sys.argv = ['ddflow', 'wait', '--help']; startup.main();"
        "assert len(startup.STARTED) == 1 and before <= startup.STARTED[0] <= time.monotonic()"
    )
    done = _python(repo, ["-c", code], "the start of a process")
    assert done.returncode == 0, done.stderr
