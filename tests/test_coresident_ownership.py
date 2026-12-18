"""HYB-co-ownership-approvals: a user-run session beside ddflow lanes of the same harness.

Two fake sessions share one repository: the control session with its lane, and a person's own
agent (controller role `user`). The lease arbitrates between them and says whose the other side
is; the user's approvals and questions go to that user, never through the control session's relay.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from conftest import run_cli

from ddflow.api.reporting import status_report as SR
from ddflow.infra.log import EventLog
from ddflow.services import controllers as CT
from ddflow.services import waits as WT

CONTROL, USER = ("control-east", "control", "lane-a"), ("kilo-by-hand", "user", "kilo-user")


class Pair:
    def __init__(self, repo, monkeypatch):
        self.repo, self.env = repo, monkeypatch

    def run(self, who, *argv):
        name, role, agent = who
        self.env.setenv("DDFLOW_COORDINATOR", name)
        self.env.setenv("DDFLOW_CONTROLLERS_ROLE", role)
        code, out, err = run_cli(self.repo, *argv, agent=agent)
        return code, out + err

    def ok(self, who, *argv) -> str:
        code, text = self.run(who, *argv)
        assert code == 0, text
        return text

    def controller(self, who) -> str:
        known = CT.registry(EventLog(self.repo, "probe").read_all())
        [cid] = [c.id for c in known.values() if c.ref == who[0]]
        return cid

    def question(self, who, text) -> str:
        out = self.ok(who, "approvals", "question", text)
        return next(w.strip(".,:") for w in out.split() if w.startswith("Q"))


@pytest.fixture
def pair(repo, monkeypatch):
    monkeypatch.setenv("DDFLOW_CONTROLLERS_RECORD", "on")
    monkeypatch.setenv("DDFLOW_LANE_OWNER_SESSIONS_DIR", str(repo / "no-sessions"))
    run_cli(repo, "init", agent="lane-a")
    p = Pair(repo, monkeypatch)
    for n in (1, 2):
        p.ok(CONTROL, "task", "add", f"T{n}", "--title", f"task number {n}", "--globs",
             f"f{n}.py")  # fmt: skip
    return p


def test_a_lane_refused_by_a_users_lease_is_told_it_is_a_users(pair):
    pair.ok(USER, "claim", "T1")
    code, text = pair.run(CONTROL, "claim", "T1")
    assert code == 3, text
    assert "user-run session" in text and pair.controller(USER) in text


def test_a_user_refused_by_a_lanes_lease_is_told_whose_it_is(pair):
    pair.ok(CONTROL, "claim", "T1")
    code, text = pair.run(USER, "claim", "T1")
    assert code == 3, text
    assert pair.controller(CONTROL) in text and "user-run" not in text
    assert "another session" in text and "control session" not in text  # a lane reads as one too


def test_the_holder_is_told_that_a_user_is_waiting(pair):
    pair.ok(CONTROL, "claim", "T1")
    pair.ok(USER, "task", "add", "U1", "--title", "something of the user", "--globs", "u.py")
    WT.register(pair.repo, WT.Waiter(agent="kilo-user", item="T1", waiting_on=["T1"],
                                     woken=True, until=4e9))  # fmt: skip
    text = pair.ok(CONTROL, "heartbeat", "T1")
    assert "kilo-user" in text and "user-run session" in text


def test_the_user_claims_heartbeats_and_releases_with_the_same_commands(pair):
    pair.ok(USER, "claim", "T2")
    pair.ok(USER, "heartbeat", "T2")
    pair.ok(USER, "release", "T2")


def test_a_users_question_is_not_relayed_by_the_control_session(pair):
    ask = pair.question(USER, "Which port should the service use?")
    for which in ("mine", "all"):
        code, text = pair.run(CONTROL, "wait", "--asks", which, "--timeout", "0")
        assert code == 2 and ask not in text.split("--token")[0], text
    code, text = pair.run(CONTROL, "approvals", "ask", ask)
    assert code == 3, text
    assert "user-run session" in text and pair.controller(USER) in text
    pair.ok(USER, "approvals", "ask", ask)  # its own user is asked, in its own session
    assert ask in pair.ok(CONTROL, "approvals", "pending")  # a person still sees it


def test_a_lanes_question_is_still_relayed(pair):
    pair.ok(USER, "task", "add", "U1", "--title", "something of the user", "--globs", "u.py")
    ask = pair.question(CONTROL, "Which port should the service use?")
    code, text = pair.run(("control-east", "control", "driver"), "wait", "--asks", "all",
                          "--timeout", "0")  # fmt: skip
    assert code == 0 and ask in text, text
    pair.ok(CONTROL, "approvals", "ask", ask)


@pytest.mark.parametrize("how", ["knob", "retired"])
def test_a_users_question_is_relayed_when_nobody_there_will_answer(pair, how):
    ask = pair.question(USER, "Which port should the service use?")
    if how == "knob":
        pair.env.setenv("DDFLOW_CONTROLLERS_USER_ASKS_S", "0")
    else:
        pair.ok(USER, "lanes", "retire")
    pair.ok(CONTROL, "approvals", "ask", ask)


def test_a_user_session_silent_past_the_window_no_longer_keeps_its_asks(pair):
    pair.question(USER, "Which port should the service use?")
    known = CT.registry(EventLog(pair.repo, "probe").read_all())
    seen = max(c.seen_at for c in known.values() if c.role == CT.USER)
    # a last sign of life ahead of the clock (stepped back since) proves nothing
    for later, kept in ((60, True), (3601, False), (-60, False)):
        got = CT.keeps_asks(known, "kilo-user", "", now=seen + later, quiet_s=3600)
        assert (got is not None) is kept
    mine = pair.controller(USER)
    assert CT.keeps_asks(known, "kilo-user", mine, now=seen, quiet_s=3600) is None


def _known(**writers):
    """A registry of controllers that all wrote as agent `shared`: id=(role, seen_at)."""
    fields = {"source": "declared", "clone": "c", "harness": "", "state": "running", "lanes": ("shared",),
                  "boot_id": "", "pidns": "", "host": "", "pid": 0, "start": "", "started_at": 0.0}  # fmt: skip
    return {
        cid: CT.Controller(id=cid, ref=cid, role=role, seen_at=seen, **fields)
        for cid, (role, seen) in writers.items()
    }


@pytest.mark.parametrize(
    ("writers", "kept", "says"),
    [
        # the user's session wrote under the name last: it is the user's, though mine did once
        ({"mine": ("control", 100), "theirs": ("user", 200)}, True, "user-run session"),
        # a lane took the name over from a user session that is still open: a lane's again
        ({"theirs": ("user", 100), "lane": ("control", 200)}, False, "another session"),
        ({"theirs": ("user", 100), "mine": ("control", 200)}, False, "your own session"),
    ],
)
def test_a_shared_agent_name_is_judged_by_its_newest_writer(writers, kept, says):
    known = _known(**writers)
    got = CT.keeps_asks(known, "shared", "mine", now=210, quiet_s=3600)
    assert (got is not None) is kept
    assert says in CT.whose(known, "shared", "mine")


def test_a_watch_already_running_keeps_a_users_later_question(pair):
    with ThreadPoolExecutor(1) as pool:
        watch = pool.submit(
            subprocess.run,
            [sys.executable, "-m", "ddflow", "--repo", str(pair.repo), "--agent", "lane-a",
             "wait", "--asks", "all", "--timeout", "25", "--poll", "0.5"],
            env={**os.environ, "DDFLOW_COORDINATOR": "control-east"},
            capture_output=True, text=True, timeout=200,
        )  # fmt: skip
        time.sleep(6)  # the watch has read the log; the user's session appears only now
        ask = pair.question(USER, "Which port should the service use?")
        done = watch.result()
    assert done.returncode == 2 and ask not in done.stdout.split("--token")[0], done.stdout


def test_a_sessions_first_ask_is_never_on_record_before_the_session_is(pair):
    # a watch that polls between the two would relay a user's question as nobody's
    ask = pair.question(USER, "Which port should the service use?")
    events = [e for e in EventLog(pair.repo, "probe").read_all() if e.agent == "kilo-user"]
    kinds = [e.kind for e in events]
    assert ask in [e.subject for e in events]
    assert kinds.index("controller.started") < kinds.index("ask.requested"), kinds


def test_the_briefs_pending_line_leaves_a_users_ask_to_the_user(pair):
    theirs = pair.question(USER, "Which port should the service use?")
    text = pair.ok(CONTROL, "brief")
    assert theirs not in text and "wait for the operator" not in text, text
    assert theirs in pair.ok(USER, "brief")  # the asker's own session still shows it
    ours = pair.question(CONTROL, "Which colour should the report be?")
    text = pair.ok(CONTROL, "brief")
    assert ours in text and theirs not in text and "1 question(s) wait" in text, text
    pair.env.setenv("DDFLOW_CONTROLLERS_USER_ASKS_S", "0")
    assert theirs in pair.ok(CONTROL, "brief")


def test_a_delivered_status_report_does_not_carry_a_users_ask(pair):
    theirs = pair.question(USER, "Which port should the service use?")
    ours = pair.question(CONTROL, "Which colour should the report be?")
    for who in (CONTROL, USER):  # whoever's turn delivers it: the next brief may be anyone's
        pair.env.setenv("DDFLOW_COORDINATOR", who[0])
        pair.env.setenv("DDFLOW_CONTROLLERS_ROLE", who[1])
        out = SR.periodic_report(pair.repo, agent=who[2], deliver=True)
        text = out.data["text"]
        assert ours in text and theirs not in text and "service use" not in text, text
    assert theirs in pair.ok(CONTROL, "status-report")  # asked for by hand it lists everything
    waiting = " ".join(SR.snapshot(pair.repo, agent="lane-a").waiting)
    assert ours in waiting and theirs not in waiting  # nor is it news that sends one early
