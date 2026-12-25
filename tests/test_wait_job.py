"""`wait --job`: a lane waiting on a detached review's run handle wakes when the round is recorded.

A detached review (`ddflow review --detach`) relaunches the review as a recorded job and
returns that job's id as the handle. Before this, the only way to know it had finished was a
bounded shell poll around `ddflow job list`. `wait --job <handle>` keeps the lane alive until
the job is over AND its review round is recorded, then returns `next_actions`. A job that is
over but recorded no round (killed or crashed) is refused up front, not woken READY.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from ddflow.api import lifecycle as A
from ddflow.api.lifecycle import wait_approval as WA
from ddflow.core import outcome as O
from ddflow.core.model import Job, State
from ddflow.core.records.gates import GateRecord
from ddflow.core.records.items import Item
from ddflow.infra.log import EventLog
from ddflow.services import jobs as J


@pytest.fixture(autouse=True)
def _an_agent(monkeypatch):
    for var in ("DDFLOW_AGENT", "CLAUDECODE"):
        monkeypatch.delenv(var, raising=False)


def _log(repo: Path) -> EventLog:
    return EventLog(repo, "asker")


def _state(round_at: str | None):
    """A state with the reviewed item present (and, when `round_at` is given, a recorded
    review round at that time) and a job launched at a fixed earlier time."""
    st = State()
    gates = {"critic": GateRecord(gate="critic", outcome="passed", at=round_at)} if round_at else {}
    st.items["fix-X"] = Item(id="fix-X", kind="task", gates=gates)
    st.jobs["J1"] = Job(
        id="J1",
        item="fix-X",
        command="python -m ddflow review fix-X",
        pid=1,
        host=J.host(),
        log="jobs/j.log",
        started_at="2026-01-01T00:00:00Z",
    )
    return st


def test_a_job_wait_blocks_while_running_then_wakes_ready_with_next_actions(repo, monkeypatch):
    log = _log(repo)
    # A detached review of a commit/branch carries no item: `item` is empty, so "over" is
    # the handle's only signal and `next_actions` points at the job's log (no item round
    # to check). The item-with-round vs item-without-round verdicts are the `_judge_job`
    # tests below.
    log.append(
        "job.started",
        "J1",
        {
            "item": "",
            "command": "python -m ddflow review --commit abc",
            "pid": 1,
            "host": J.host(),
            "log": "jobs/j.log",
        },
    )
    running = {"on": True}
    monkeypatch.setattr(
        J,
        "status",
        lambda job: (
            J.Status("running", "pid 1 running")
            if running["on"]
            else J.Status("exited", "exited 0 (from its log)", 0)
        ),
    )

    # While it is running the wait refuses to guess, and offers no next actions.
    still = A.wait(repo, job="J1", timeout_s=0, agent="asker")
    assert still.exit == O.NOTHING, still.reason
    assert not still.data["woke"] and still.data["ready"] == []
    assert still.data["next_actions"] == [], "no round recorded yet: no next actions"

    # The detached review finishes: the wait wakes READY.
    running["on"] = False
    out = A.wait(repo, job="J1", timeout_s=20, poll_s=0.05, agent="asker")
    assert out.exit == O.OK, out.reason
    assert out.data["woke"] and out.data["ready"] == ["J1"]
    assert out.data["job"] == "J1"
    assert any("tail jobs/j.log" in a for a in out.data["next_actions"]), out.data["next_actions"]


def test_a_job_over_with_a_recorded_round_is_ready(monkeypatch):
    monkeypatch.setattr(J, "status", lambda job: J.Status("exited", "exited 0 (from its log)", 0))
    v = WA._judge_job(_state("2026-01-02T00:00:00Z"), "J1", 0.0)
    assert v["status"] == "ready", v["why"]


def test_a_job_over_with_NO_recorded_round_is_hopeless_not_ready(monkeypatch):
    # The job is over (killed or crashed before recording) but the item has no round:
    # waiting cannot record one, and waking READY would promise a round that is not there.
    monkeypatch.setattr(
        J, "status", lambda job: J.Status("gone", "pid 1 is gone and its log records no exit")
    )
    v = WA._judge_job(_state(None), "J1", 0.0)
    assert v["status"] == "hopeless", v["why"]
    assert "recorded no review round" in v["why"]


def test_an_old_round_from_before_the_job_does_not_count(monkeypatch):
    monkeypatch.setattr(J, "status", lambda job: J.Status("exited", "exited 0 (from its log)", 0))
    # A round recorded BEFORE the job launched is not this detached review's round.
    v = WA._judge_job(_state("2020-01-01T00:00:00Z"), "J1", 0.0)
    assert v["status"] == "hopeless", v["why"]


def test_an_unknown_job_is_hopeless(repo):
    out = A.wait(repo, job="J1", timeout_s=5, agent="asker")
    assert out.exit == O.NOTHING and "no such job" in out.reason


def test_a_job_on_another_host_is_hopeless(repo):
    st = State()
    st.jobs["J1"] = Job(id="J1", item="", pid=0, host="some-other-host", started_at="2026-01-01")
    log = _log(repo)
    log.append(
        "job.started",
        "J1",
        {"item": "", "command": "x", "pid": 0, "host": "some-other-host", "log": ""},
    )
    out = A.wait(repo, job="J1", timeout_s=5, poll_s=0.05, agent="asker")
    assert out.exit == O.NOTHING and "cannot be checked" in out.reason


def test_job_wait_refuses_an_item_with_it(repo):
    _log(repo).append(
        "job.started",
        "J1",
        {"item": "fix-X", "command": "x", "pid": 1, "host": J.host(), "log": ""},
    )
    out = A.wait(repo, job="J1", item="fix-X", timeout_s=5, agent="asker")
    assert out.exit == O.FAIL and "job is what to wait on" in out.reason


# -- a job that reviews nothing (B-wait-job-misreports-plain-jobs) ---------------------------


def _plain(command: str = "uv run pytest -q", round_at: str | None = None) -> State:
    st = _state(round_at)
    st.jobs["J1"].command = command
    return st


def test_a_job_that_only_prints_the_words_is_a_plain_job(monkeypatch):
    monkeypatch.setattr(J, "status", lambda job: J.Status("exited", "exited 0 (from its log)", 0))
    v = WA._judge_job(_plain("echo ddflow review fix-X"), "J1", 0.0)
    assert v["status"] == "ready", v["why"]


@pytest.mark.parametrize("round_at", [None, "2026-01-02T00:00:00Z"], ids=["no-round", "a-round"])
@pytest.mark.parametrize(
    "over",
    [J.Status("exited", "exited 0 (from its log)", 0), J.Status("ended", "ended, exit 3", 3)],
    ids=["exit-0", "exit-3"],
)
def test_a_plain_job_is_ready_when_it_is_over_whatever_the_reviews_say(monkeypatch, over, round_at):
    monkeypatch.setattr(J, "status", lambda job: over)
    v = WA._judge_job(_plain(round_at=round_at), "J1", 0.0)
    assert v["status"] == "ready", v["why"]
    assert over.detail in v["why"]
    assert "round" not in v["why"], "a plain job recorded no review"


def test_the_wait_on_a_plain_job_names_its_exit_and_its_log_and_no_review(repo, monkeypatch):
    from conftest import run_cli

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "T1", "--title", "t", "--globs", "src/**")
    _log(repo).append(
        "job.started",
        "J1",
        {"item": "T1", "command": "make train", "pid": 1, "host": J.host(), "log": "jobs/j.log"},
    )
    monkeypatch.setattr(J, "status", lambda job: J.Status("exited", "exited 3 (from its log)", 3))
    out = A.wait(repo, job="J1", timeout_s=5, agent="asker")
    assert out.exit == O.OK, out.reason
    assert "exited 3" in out.data["advice"]
    assert out.data["next_actions"] == ["read the job's output in its log: tail jobs/j.log"]


@pytest.mark.parametrize(
    ("command", "reviews"),
    [
        # what `review --detach` launches, with the global options it may carry
        ("/usr/bin/python3 -m ddflow review fix-X", True),
        ("/usr/bin/python3 -m ddflow --agent lane-a --json review fix-X --gate critic", True),
        ("python3 -m ddflow review fix-X --intent 'what the change does'", True),
        ("/opt/bin/ddflow --agent=lane-a review fix-X", True),
        ("python3.12 -m ddflow review fix-X --intent show", True),
        ("/usr/bin/python3 -P -m ddflow --agent=lane-a review fix-X", True),
        ("python3 train.py -m ddflow review fix-X", False),
        ("python3 -c 'pass' -m ddflow review fix-X", False),
        ("ddflow --agent review review fix-X", True),
        ("ddflow review --gate critic show fix-X", False),
        # reads or settles a round, records none
        ("ddflow review show fix-X", False),
        ("ddflow review --json show fix-X", False),
        ("ddflow review triage fix-X --gate critic --finding 1", False),
        # another command, or words that are only data
        ("ddflow gate run fix-X ci", False),
        ("ddflow note review", False),
        ("pytest tests/test_ddflow_review.py -k review", False),
        ("echo ddflow review fix-X", False),
        ("echo -m ddflow review fix-X", False),
        ("ddflow review fix-X && make train", False),
        ("echo run ddflow review fix-X", False),
        ("echo A=1 ddflow review fix-X", False),
        ("git commit -m 'run ddflow review fix-X first'", False),
        # a line for a shell is an ordinary job: its log says how it ended
        ("cd /x && ddflow review fix-X", False),
        ("sh -c 'ddflow review fix-X'", False),
        ("echo 'an open quote", False),
        ("", False),
    ],
)
def test_a_review_job_is_known_by_its_command(command, reviews):
    assert J.runs_review(command) is reviews


def test_the_options_that_take_a_value_are_the_parsers():
    import argparse

    from ddflow.surfaces.cli import build_parser

    top = next(a for a in build_parser()._actions if isinstance(a, argparse._SubParsersAction))
    review = top.choices["review"]
    takes = {
        o
        for a in review._actions
        if a.nargs != 0 and a.option_strings
        for o in a.option_strings
        if o not in J._GLOBAL_VALUES or o == "--reason"
    }
    assert takes == J._REVIEW_VALUES
