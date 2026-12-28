"""A lane that waits with nothing to wake it is listed as needing a resume
(LN-ended-waiting-no-waker, r-no-silent-limbo)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _templates import installed_project
from lanes_fixture import T0, Log, build_inputs, iso

from ddflow.api.lane_views import lanes as lanes_view
from ddflow.api.reporting.waitcycles import wait_moves
from ddflow.config import Config
from ddflow.core import leasewait as LW
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import inbox as IB
from ddflow.services import jobs as JOBS
from ddflow.services import lanes as LN
from ddflow.services import waits as WT
from ddflow.services.approvals import request as R
from ddflow.services.approvals.canon import Canon
from ddflow.services.lanes import registry as REG
from ddflow.services.lanes import states as S
from ddflow.services.lanes import wakers as WK

ME = "lane-a"
TTL = 1800  # the lease of `lanes_fixture`


def _ask(g: Log, t: float, *, ask="Q1", who=ME, item="X", life=86400.0) -> None:
    g.add(
        "ask.requested", ask, who, t, type="approval", verb="claim.force", digest="d",
        canon=json.dumps({"item": item}), expires_at=iso(t + life),
    )  # fmt: skip


def _log(*, ended: float = 0.0) -> Log:
    g = Log()
    g.task("X", "x.py")
    g.session(ME, "s1", T0 - 5, ended=ended, tool="claude-code")
    g.claim(ME, "X", T0, "x.py")
    return g


def _spawned(state: str = "ended") -> REG.Entry:
    return REG.Entry(lane="worker", repo="r", item="X", holder=ME, state=state)


def _lane(g: Log, now: float, wakers: WK.Wakers | None = None, name: str = ME, probe=None):
    st, cfg, plan = build_inputs(g.events, now)
    built = LN.build(g.events, st, cfg, now, plan, probe=probe)
    got = WK.flag(built, st, cfg, now, wakers or WK.Wakers(), probe=probe)
    return next(ln for ln in got if ln.name == name)


def _ended_with_ask() -> Log:
    g = _log()
    _ask(g, T0 + 10)
    g.add("session.ended", "s1", ME, T0 + 20, summary="waiting for the operator")
    return g


def test_a_stopped_lane_with_an_open_ask_and_no_waker_needs_a_resume():
    lane = _lane(_ended_with_ask(), T0 + 60)
    assert lane.state == S.STOPPED_ENDED
    assert "Q1" in lane.no_waker and "no waker is registered" in lane.no_waker
    assert lane.resume_step == f"ddflow lanes brief {ME}"


def test_a_lane_that_waits_for_nothing_is_not_flagged():
    lane = _lane(_log(ended=T0 + 20), T0 + 60)
    assert lane.state == S.STOPPED_ENDED
    assert (lane.no_waker, lane.resume_step) == ("", "")


def test_the_waits_of_another_lane_are_not_its_own():
    g = _log(ended=T0 + 20)
    _ask(g, T0 + 10, who="someone-else")
    assert _lane(g, T0 + 60).no_waker == ""


@pytest.mark.parametrize(
    "wakers",
    [
        WK.Wakers(waiting=frozenset({ME})),
        WK.Wakers(supervised=frozenset({ME})),
    ],
    ids=["a live ddflow wait", "a live supervisor"],
)
def test_a_live_waker_is_enough(wakers):
    assert _lane(_ended_with_ask(), T0 + 60, wakers).no_waker == ""


def test_a_live_gate_run_on_its_item_is_a_waker():
    later = T0 + 20 + TTL / 2
    assert _lane(_ended_with_ask(), later).no_waker
    assert _lane(_ended_with_ask(), later, probe=lambda item: 1.0).no_waker == ""


def test_an_ask_that_was_taken_back_is_no_open_ask():
    g = _log()
    _ask(g, T0 + 10)
    g.add("ask.withdrawn", "Q1", ME, T0 + 15)
    g.add("session.ended", "s1", ME, T0 + 20, summary="x")
    assert _lane(g, T0 + 60).no_waker == ""


def test_an_ask_that_ran_out_is_no_open_ask():
    g = _log()
    _ask(g, T0 + 10, life=5)
    g.add("session.ended", "s1", ME, T0 + 20, summary="x")
    assert _lane(g, T0 + 60).no_waker == ""


def test_an_ask_about_a_finished_item_holds_nobody_up():
    g = _log()
    _ask(g, T0 + 10)
    g.complete(ME, "X", T0 + 15)
    g.add("session.ended", "s1", ME, T0 + 20, summary="x")
    assert _lane(g, T0 + 60).no_waker == ""


@pytest.mark.parametrize("about", ["X", ""], ids=["about the item", "names no item"])
def test_a_finished_item_is_not_brought_back_by_its_job_or_a_message(about):
    g = _log()
    _job(g, T0 + 10, pid=os.getpid())
    g.complete(ME, "X", T0 + 15)
    g.add("session.ended", "s1", ME, T0 + 20, summary="done")
    wakers = WK.Wakers(unread=lambda who: [(about, "Approval Q1 is approved: re-run")])
    lane = _lane(g, T0 + 60, wakers)
    assert lane.state == S.STOPPED_DONE and lane.no_waker == ""
    assert not [m for m in LN.advise([lane], None, max_moves=5) if m.kind == "resume"]


def test_a_finished_lane_still_hears_of_an_answer_about_other_open_work():
    g = _log()
    g.task("Z", "z.py")
    g.complete(ME, "X", T0 + 15)
    g.add("session.ended", "s1", ME, T0 + 20, summary="done")
    wakers = WK.Wakers(unread=lambda who: [("Z", "Approval Q1 is approved: re-run")])
    assert "Q1" in _lane(g, T0 + 60, wakers).no_waker


# -- before the lease lapses -------------------------------------------------


def test_a_silent_lane_is_flagged_while_it_still_has_its_lease():
    """A harness stops a background command after its own limit: the wait is gone, the lane's
    turn is over, and only the lease still says that it works."""
    g = _log()
    _ask(g, T0 + 10)
    lane = _lane(g, T0 + 10 + TTL / 2)
    assert lane.state == S.WORKING
    assert "Q1" in lane.no_waker and "lease lapses in" in lane.no_waker
    assert lane.resume_step


def test_a_lane_that_was_just_heard_from_is_working_not_forgotten():
    g = _log()
    _ask(g, T0 + 10)
    assert _lane(g, T0 + 5 + TTL / 2).no_waker == ""
    g.beat(ME, "X", T0 + TTL / 2)
    assert _lane(g, T0 + TTL / 2 + 100).no_waker == ""


def test_the_silence_is_bounded_by_the_idle_setting_too():
    g = _log()
    _ask(g, T0 + 10)
    st, cfg, plan = build_inputs(g.events, T0 + 130)
    cfg.lanes.idle_s = 60
    (lane,) = WK.flag(LN.build(g.events, st, cfg, T0 + 130, plan), st, cfg, T0 + 130, WK.Wakers())
    assert "Q1" in lane.no_waker


# -- jobs --------------------------------------------------------------------


def _job(g: Log, t: float, *, pid: int, role: str = "", who=ME, item="X") -> None:
    g.add(
        "job.started", "J1", who, t, item=item, command="make", pid=pid,
        host=JOBS.H.hostname(), proc_start=JOBS.proc_start(pid), log="", role=role,
    )  # fmt: skip


def test_a_detached_job_does_not_wake_the_lane_that_started_it():
    g = _log()
    _job(g, T0 + 10, pid=os.getpid())
    g.add("session.ended", "s1", ME, T0 + 20, summary="x")
    assert "J1" in _lane(g, T0 + 60).no_waker
    # The gate that the job runs is registered too: it is the same process, not a waker.
    later = T0 + 20 + TTL / 2  # (a live run makes the ledger call the lane working)
    assert "J1" in _lane(g, later, probe=lambda item: 1.0).no_waker


def test_a_job_that_ended_after_the_lane_did_is_news_it_never_got():
    g = _log()
    _job(g, T0 + 10, pid=os.getpid())
    g.add("session.ended", "s1", ME, T0 + 20, summary="x")
    g.add("job.ended", "J1", "someone-else", T0 + 40, exit_code=0)
    said = _lane(g, T0 + 60).no_waker
    assert "J1" in said and "over" in said


def test_a_job_it_saw_the_end_of_is_no_wait():
    g = _log()
    _job(g, T0 + 10, pid=os.getpid())
    g.add("job.ended", "J1", ME, T0 + 15, exit_code=0)
    g.add("session.ended", "s1", ME, T0 + 20, summary="x")
    assert _lane(g, T0 + 60).no_waker == ""


@pytest.mark.parametrize("ended", [False, True], ids=["runs", "ended unseen"])
def test_a_job_on_another_open_item_counts_and_one_on_a_finished_item_does_not(ended):
    g = _log()
    g.task("Z", "z.py")
    _job(g, T0 + 10, pid=os.getpid(), item="Z")
    g.complete(ME, "X", T0 + 15)
    g.add("session.ended", "s1", ME, T0 + 20, summary="X is done")
    if ended:
        g.add("job.ended", "J1", "someone-else", T0 + 40, exit_code=0)
    lane = _lane(g, T0 + 60)
    assert lane.state == S.STOPPED_DONE and "job J1" in lane.no_waker and lane.resume_step
    g.complete("someone-else", "Z", T0 + 50)
    assert _lane(g, T0 + 60).no_waker == ""


def test_its_supervisor_is_recorded_as_a_job_and_is_not_a_wait():
    g = _log()
    _job(g, T0 + 10, pid=os.getpid(), role="lane-supervisor")
    g.add("session.ended", "s1", ME, T0 + 20, summary="x")
    assert _lane(g, T0 + 60).no_waker == ""


# -- files another lane holds -------------------------------------------------


def _waits_for_files(*, freed: bool) -> Log:
    g = _log()
    g.task("Y", "y.py")
    g.claim("holder", "Y", T0, "y.py")
    g.add(
        "lease.waiting", "X", ME, T0 + 10, holder=ME, globs=["x.py", "y.py"], since=T0 + 10,
        at=T0 + 10, ttl_s=TTL, lease_event=_lease_event(g), on=[], queue=False,
    )  # fmt: skip
    g.add("session.ended", "s1", ME, T0 + 20, summary="x")
    if freed:
        g.release("holder", "Y", T0 + 30)
    return g


def _lease_event(g: Log) -> str:
    return fold(list(g.events), strict=False).items["X"].lease.event


def test_a_lane_that_waits_for_files_is_flagged_before_and_after_they_are_free():
    held = _lane(_waits_for_files(freed=False), T0 + 60)
    assert "X waits for Y (holder)" in held.no_waker
    freed = _lane(_waits_for_files(freed=True), T0 + 60)
    assert "free" in freed.no_waker and freed.waits == ()


def test_a_refused_claim_of_an_item_that_was_finished_meanwhile_is_no_wait():
    """The record of a refused claim stands for its whole life, also when the item is done."""
    g = _log()
    g.task("Y", "y.py")
    g.claim("holder", "Y", T0, "y.py")
    g.task("Z", "y.py")
    g.add(
        "lease.waiting", "Z", ME, T0 + 10, holder=ME, globs=["y.py"], since=T0 + 10,
        at=T0 + 10, ttl_s=TTL, lease_event="", on=[], queue=False,
    )  # fmt: skip
    g.complete(ME, "X", T0 + 15)
    g.add("session.ended", "s1", ME, T0 + 20, summary="x")
    assert "Z waits for Y" in _lane(g, T0 + 60).no_waker  # still open: it does wait
    g.complete("someone-else", "Z", T0 + 30)
    lane = _lane(g, T0 + 60)
    assert lane.waits, "the premise: the record of the wait still stands"
    assert (lane.no_waker, lane.resume_step) == ("", "")
    assert not [m for m in LN.advise([lane], None, max_moves=5) if m.kind == "resume"]


# -- what the operator settled, and parks -------------------------------------


def test_an_answer_nobody_read_is_the_loudest_wait():
    g = _log(ended=T0 + 20)
    wakers = WK.Wakers(
        unread=lambda who: [("X", "Approval Q1 is approved: re-run")] if who == ME else []
    )
    said = _lane(g, T0 + 60, wakers).no_waker
    assert "Q1" in said and "over" in said


def _park(g: Log, **restore) -> Log:
    g.add(
        "lane.parked", "X", ME, T0 + 30, holder=ME, branch="b", worktree="/wt/lane-a", reason="r",
        cause="person", restore={"kind": "", "target": "", "at": "", **restore}, gates=[],
        commits=[], dirty=[],
    )  # fmt: skip
    g.release(ME, "X", T0 + 31)
    return g


def test_a_park_whose_condition_still_stands_is_watched_already():
    g = _ended_with_ask()
    g.task("DEP", "d.py")
    lane = _lane(_park(g, kind="item", target="DEP"), T0 + 60)
    assert lane.no_waker == ""


def test_a_park_that_nothing_holds_is_resumed_through_the_park():
    lane = _lane(_park(_ended_with_ask(), kind="free"), T0 + 60)
    assert "Q1" in lane.no_waker and lane.resume_step == "ddflow lanes resume X"


# -- where it is shown --------------------------------------------------------


def test_it_is_shown_in_the_table_the_row_and_the_advice():
    lane = _lane(_ended_with_ask(), T0 + 60)
    table = LN.render_ledger([lane], T0 + 60)
    assert f"{ME}: needs resume: " in table and lane.resume_step in table
    assert lane.as_dict(T0 + 60)["no_waker"] == lane.no_waker
    (move,) = LN.advise([lane], None, max_moves=5)
    assert move.kind == "resume" and "Q1" in move.text


def test_a_lane_that_still_has_its_lease_gets_a_resume_move_as_well():
    g = _log()
    _ask(g, T0 + 10)
    lane = _lane(g, T0 + 10 + TTL / 2)
    (move,) = LN.advise([lane], None, max_moves=5)
    assert (move.kind, move.lanes, move.command) == ("resume", (ME,), lane.resume_step)


def test_recorded_text_cannot_add_a_line_to_the_table():
    g = _log(ended=T0 + 20)
    said = _lane(g, T0 + 60, WK.Wakers(unread=lambda who: [("", "a\nb: `c`")])).no_waker
    assert "\n" not in said and "`" not in said


def test_a_long_list_is_cut_and_counted():
    g = _log(ended=T0 + 20)
    wakers = WK.Wakers(
        unread=lambda who: [("X", f"Approval Q{i} is denied: stop") for i in range(50)]
    )
    said = _lane(g, T0 + 60, wakers).no_waker
    assert "Q0 is denied" in said and "Q49" not in said and "more)" in said and "stop" not in said


# -- end to end, on a project's own files -------------------------------------


@pytest.fixture
def proj(tmp_path):
    return installed_project(
        tmp_path / "p", ["task", "add", "X", "--title", "x", "--globs", "x.py"]
    )


def _file(repo: Path, who: str):
    log = EventLog(repo, who)
    canon = Canon(verb="claim.force", agent=who, item="X", target="t", state="s")
    return R.file(log, Config(), fold(log.read_all(), strict=False), canon, reason="needed").id


def _row(repo: Path, **kw):
    # `now` is moved on instead of slept: the lane is silent for as long as that.
    got = lanes_view(repo, now=time.time() + 1000, agent="watcher", **kw)
    return got, next((r for r in got.data["lanes"] if r["name"] == ME), None)


@pytest.fixture
def waiting(proj):
    from ddflow.api import lifecycle

    assert lifecycle.claim(proj, "X", agent=ME, no_worktree=True).exit == 0
    return proj, _file(proj, ME)


def test_the_ledger_view_lists_the_lane_and_its_ask(waiting):
    repo, ask = waiting
    got, row = _row(repo)
    assert ask in row["no_waker"], got.data["text"]
    assert f"{ME}: needs resume: " in got.data["text"]
    moves = _row(repo, view="advise")[0].data["moves"]
    assert any(m["kind"] == "resume" and ask in m["text"] for m in moves)


def test_a_registered_wait_of_a_live_process_keeps_it_off_the_list(waiting):
    repo, _ask_id = waiting
    # No deadline: `now` is in the future, and a wait past its deadline is no wait.
    WT.register(repo, WT.Waiter(agent=ME, item="X"))
    assert _row(repo)[1]["no_waker"] == ""


def test_the_wait_of_a_dead_process_does_not(waiting):
    repo, ask = waiting
    WT.register(repo, WT.Waiter(agent=ME, item="X", pid=2**22 + 1, pid_start="1"))
    assert ask in _row(repo)[1]["no_waker"]


def test_a_place_in_line_is_not_a_process_that_wakes_anyone(waiting):
    repo, ask = waiting
    WT.queue(repo, ME, "X", waiting_on=["Y"], reason="held", window_s=9999)
    assert ask in _row(repo)[1]["no_waker"]


def test_an_answer_in_the_inbox_is_reported(waiting):
    repo, _ask_id = waiting
    IB.send(repo, ME, "Approval Qzz is approved: re-run it", reason="approval", event=True,
            sender="ddflow", item="X", max_chars=500, max_pending=9, ttl_s=0)  # fmt: skip
    assert "Qzz" in _row(repo)[1]["no_waker"]


def _entry(repo: Path, **kw) -> None:
    REG.write(REG.Entry(lane="worker", repo=str(repo), item="X", holder=ME, **kw))


def test_a_supervised_lane_is_woken_by_its_supervisor(waiting):
    repo, _ask_id = waiting
    _entry(repo, state=REG.ENDED, supervisor_pid=os.getpid())
    assert _row(repo)[1]["no_waker"] == ""


def test_a_lane_whose_supervisor_died_is_settled_before_it_is_resumed(waiting):
    """`ddflow spawn resume` refuses a run nobody settled, so it is not what is advised."""
    repo, ask = waiting
    _entry(repo, state=REG.RUNNING, supervisor_pid=2**22 + 1, supervisor_start="1")
    row = _row(repo)[1]
    assert ask in row["no_waker"] and "ddflow spawn stop worker" in row["no_waker"]
    assert row["resume_step"] == "ddflow spawn status worker"
    from ddflow.api.spawn_run import resume

    assert "ddflow spawn status worker" in str(resume(repo, "worker", agent="watcher").data)


def test_a_lane_that_ended_is_resumed_by_its_own_name(waiting):
    repo, _ask_id = waiting
    _entry(repo, state=REG.ENDED, supervisor_pid=2**22 + 1, supervisor_start="1")
    assert _row(repo)[1]["resume_step"] == "ddflow spawn resume worker"


@pytest.mark.parametrize("state, silent", [("ended", True), ("failed", True), ("running", False)])
def test_an_answer_resumes_only_a_lane_whose_run_is_settled(state, silent):
    st, cfg, _plan = build_inputs(_ended_with_ask().events, T0 + 60)
    lane = replace(_lane(_log(ended=T0 + 20), T0 + 60), end_class="unfinished")
    (got,) = WK.flag([lane], st, cfg, T0 + 60, WK.Wakers(spawned={ME: _spawned(state)}))
    assert (got.no_waker == "") is silent
    cfg.wake.resume_ended = False
    (got,) = WK.flag([lane], st, cfg, T0 + 60, WK.Wakers(spawned={ME: _spawned(state)}))
    assert "Q1" in got.no_waker


@pytest.mark.parametrize("broken", ["entry", "directory"])
def test_a_registry_that_cannot_be_read_is_not_proof_that_nothing_wakes_it(waiting, broken):
    """The supervisor may well run: the line says it could not tell, and advises no resume."""
    repo, ask = waiting
    _entry(repo, state=REG.RUNNING, supervisor_pid=os.getpid())
    if broken == "entry":
        REG.path(repo, "worker").write_text("{")
    else:
        for f in REG.directory(repo).iterdir():
            f.unlink()
        REG.directory(repo).rmdir()
        REG.directory(repo).write_text("not a directory")
    got, row = _row(repo)
    assert ask in row["no_waker"] and "could not be read" in row["no_waker"]
    assert "no waker is registered" not in row["no_waker"] and row["resume_step"] == ""
    assert f"{ME}: cannot tell what wakes it: " in got.data["text"]
    moves = _row(repo, view="advise")[0].data["moves"]
    assert not [m for m in moves if m["kind"] == "resume"]
    assert [m["command"] for m in moves if ask in m["text"]] == ["ddflow spawn status"]


@pytest.mark.parametrize("end_class", ["", "crash"])
def test_a_stopped_lane_whose_supervisor_may_run_gets_a_check_not_a_resume(end_class):
    lane = _lane(_ended_with_ask(), T0 + 60, WK.Wakers(unreadable=("the lane registry",)))
    lane = replace(lane, end_class=end_class)
    assert lane.state in S.UNFINISHED
    (move,) = LN.advise([lane], None, max_moves=5)  # still listed: its work is not lost sight of
    assert (move.kind, move.lanes) == ("check", (ME,)) and "resume" not in move.command


def test_a_full_advice_list_does_not_cut_a_check_behind_stuck_waits():
    lane = _lane(_ended_with_ask(), T0 + 60, WK.Wakers(unreadable=("the lane registry",)))
    (check,) = LN.advise([lane], None, max_moves=1)
    cycles = [LW.Cycle(("agent-a", "agent-b"), (), (), (), "agent-a", "T1", ())]
    alarms = [LW.Alarm("T2", "agent-c", 1200.0, (("T3", "agent-b", 1200.0),), ())]

    moves = wait_moves([check], cycles, alarms, cap=2)

    assert [m.kind for m in moves] == ["check", "deadlock"]


def test_an_unreadable_registry_does_not_hide_that_a_live_wait_is_there(waiting):
    repo, _ask_id = waiting
    _entry(repo, state=REG.RUNNING, supervisor_pid=os.getpid())
    REG.path(repo, "worker").write_text("{")
    WT.register(repo, WT.Waiter(agent=ME, item="X"))
    assert _row(repo)[1]["no_waker"] == ""


@pytest.mark.parametrize("how", ["torn", "no permission", "directory"])
def test_a_wait_that_cannot_be_read_may_still_wake_the_lane(waiting, how):
    repo, ask = waiting
    path = Path(WT.register(repo, WT.Waiter(agent=ME, item="X")).path)
    if how == "torn":
        path.write_text("{")
    elif how == "no permission":
        path.chmod(0)
        if os.access(path, os.R_OK):
            pytest.skip("this user reads everything")
    else:
        path.unlink()
        path.parent.rmdir()
        path.parent.write_text("not a directory")
    _got, row = _row(repo)
    assert ask in row["no_waker"] and "the wait register could not be read" in row["no_waker"]
    assert row["resume_step"] == "" and row["waker_unknown"] is True
    moves = _row(repo, view="advise")[0].data["moves"]
    assert [m["kind"] for m in moves if ask in m["text"]] == ["check"]


def test_a_wait_that_ended_while_it_was_listed_is_no_read_error(waiting, monkeypatch):
    repo, ask = waiting
    WT.register(repo, WT.Waiter(agent=ME, item="X"))
    real = Path.read_text

    def gone(self, *a, **kw):
        if WT.WAITS_DIR.name == self.parent.name:
            raise FileNotFoundError(self)
        return real(self, *a, **kw)

    monkeypatch.setattr(Path, "read_text", gone)
    row = _row(repo)[1]
    assert ask in row["no_waker"] and row["waker_unknown"] is False


# -- the remedies the ledger already gives stay ------------------------------


@pytest.mark.parametrize("end_class", ["operator_stopped", "quota_limit", "auth", "crash"])
def test_how_a_run_ended_still_decides_the_advice(end_class):
    """An operator's stop is not lifted because the lane also waits for an answer."""
    lane = replace(_lane(_log(ended=T0 + 20), T0 + 60), end_class=end_class)
    st, cfg, _plan = build_inputs(_ended_with_ask().events, T0 + 60)
    wakers = WK.Wakers(spawned={ME: _spawned()})
    (got,) = WK.flag([lane], st, cfg, T0 + 60, wakers)
    assert "Q1" in got.no_waker and got.resume_step == ""
    (before,), (after,) = (LN.advise([ln], None, max_moves=5) for ln in (lane, got))
    assert after.command == before.command
    assert after.text.startswith(before.text) and "Q1" in after.text
    table = LN.render_ledger([got], T0 + 60)
    assert "Q1" in table and "needs resume" not in table and "spawn resume worker" not in table


def test_a_lane_nobody_spawned_is_resumed_by_a_person_with_its_brief():
    g = _log()
    _ask(g, T0 + 10)
    for lane in (_lane(_ended_with_ask(), T0 + 60), _lane(g, T0 + 10 + TTL / 2)):
        (move,) = LN.advise([lane], None, max_moves=5)
        assert "start a session yourself" in move.text and "first prompt" in move.text
        assert move.command == f"ddflow lanes brief {ME}"


def test_a_lane_ddflow_can_resume_is_not_said_to_need_a_new_session():
    lane = _lane(_ended_with_ask(), T0 + 60, WK.Wakers(spawned={ME: _spawned()}))
    (move,) = LN.advise([lane], None, max_moves=5)
    assert move.command == "ddflow spawn resume worker"
    assert "start a session yourself" not in move.text


# -- a gate run beside a detached job -----------------------------------------


def _with_job() -> Log:
    g = _log()
    _job(g, T0 + 10, pid=os.getpid())
    return g


def test_a_gate_run_by_hand_wakes_the_lane_also_when_a_job_of_it_runs():
    later = T0 + 20 + TTL / 2
    asked = []

    def by_hand(item, jobs):
        asked.append((item, list(jobs)))
        return True

    got = _lane(_with_job(), later, WK.Wakers(gate_by_hand=by_hand), probe=lambda item: 1.0)
    assert got.no_waker == "" and asked == [("X", [os.getpid()])]


@pytest.fixture
def gate_of_this_process(proj):
    from ddflow.services.gates import running

    assert running.mark_started(proj, "X", "ci") is not None
    return WK.gather(proj, Config(), time.time()).gate_by_hand


def test_a_gate_is_by_hand_when_no_job_started_its_process(gate_of_this_process):
    other = subprocess.Popen(["sleep", "60"])
    try:
        assert gate_of_this_process("X", [other.pid]) is True
        assert gate_of_this_process("Y", [other.pid]) is False  # no gate of that item runs
    finally:
        other.terminate()
        other.wait()


def test_a_gate_that_a_job_started_or_is_is_not_by_hand(gate_of_this_process):
    assert gate_of_this_process("X", [os.getppid()]) is False
    assert gate_of_this_process("X", [os.getpid()]) is False


def test_a_gate_run_that_cannot_be_told_from_the_job_advises_no_resume():
    later = T0 + 20 + TTL / 2
    wakers = WK.Wakers(gate_by_hand=lambda item, jobs: None)
    got = _lane(_with_job(), later, wakers, probe=lambda item: 1.0)
    assert "job J1" in got.no_waker and "gate run on its item could not be read" in got.no_waker
    assert got.waker_unknown and got.resume_step == ""
    assert [m.kind for m in LN.advise([got], None, max_moves=5)] == ["check"]


@pytest.mark.parametrize("how", ["torn", "no start time"])
def test_a_live_gate_whose_marker_proves_nothing_is_neither(proj, gate_of_this_process, how):
    (path,) = (proj / ".ddflow").rglob("*.running.*.json")
    raw = json.loads(path.read_text())
    path.write_text("{" if how == "torn" else json.dumps({**raw, "pid_start": ""}))
    assert gate_of_this_process("X", [os.getppid()]) is None


# -- what other files and ids can hold ---------------------------------------


@pytest.mark.parametrize("text", ["[]", "42", '"foreign"', "null"])
def test_a_foreign_file_among_the_waits_is_not_a_wait_that_could_not_be_read(waiting, text):
    repo, ask = waiting
    folder = repo / WT.WAITS_DIR
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "foreign.json").write_text(text)
    row = _row(repo)[1]
    assert ask in row["no_waker"] and row["waker_unknown"] is False and row["resume_step"]


def test_no_recorded_id_can_add_a_line_or_a_code_mark():
    bad = "J1\n`rm`"
    g = _log()
    _ask(g, T0 + 10, ask="Q1\n`rm`")
    for name in (bad, bad + "2"):
        g.add(
            "job.started", name, ME, T0 + 11, item="X", command="make", pid=os.getpid(),
            host=JOBS.H.hostname(), proc_start=JOBS.proc_start(os.getpid()), log="", role="",
        )  # fmt: skip
    g.add("session.ended", "s1", ME, T0 + 20, summary="x")
    g.add("job.ended", bad, "someone-else", T0 + 40, exit_code=0)
    lane = _lane(g, T0 + 60)
    assert "Q1" in lane.no_waker and lane.no_waker.count("J1") == 2
    assert "\n" not in lane.no_waker and "`" not in lane.no_waker
