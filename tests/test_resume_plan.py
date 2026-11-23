"""RS-session-start-resume: the RESUME LANES plan and what a session start does with it.

A fixture project with dead lanes (one with a recorded directive, one with only a transcript
directive, one finished but unmerged, one whose machine restarted, one with uncommitted work) and
one lane live under another control session: the plan lists the dead ones with the exact resume
text and the live one read-only; `auto` adopts only what may be adopted, inside the caps, and writes
an event for every decision; two control sessions never both take a lane; `off` prints nothing."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from ddflow.api import resume_lanes as RL
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra import procowner as PO
from ddflow.infra.log import EventLog
from ddflow.services import lane_directive as LD
from ddflow.services import resume_plan as RP
from ddflow.services import resume_plan_act as ACT
from ddflow.services.lanes import owner as OW

_EXITED: list[subprocess.Popen] = []


@pytest.fixture(autouse=True)
def _reap_the_exited():
    yield
    for p in _EXITED:
        p.wait()
    _EXITED.clear()


def _me() -> PO.Instance:
    pid = os.getpid()
    return PO.Instance(
        "s-me", PO.boot_id(), PO.pid_namespace(), PO.hostname(), pid, PO.proc_start(pid)
    )


def _dead(session: str) -> PO.Instance:
    """A control session whose process has exited (left unreaped so its pid is not reused)."""
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    _EXITED.append(p)
    start = PO.proc_start(p.pid)
    os.waitid(os.P_PID, p.pid, os.WEXITED | os.WNOWAIT)
    return replace(_me(), session=session, pid=p.pid, start=start or "1")


@pytest.fixture
def sleeper():
    procs: list[subprocess.Popen] = []

    def make(session: str) -> PO.Instance:
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        procs.append(p)
        return replace(_me(), session=session, pid=p.pid, start=PO.proc_start(p.pid))

    yield make
    for p in procs:
        p.kill()
        p.wait()


@pytest.fixture
def cfg() -> Config:
    return Config()


@pytest.fixture
def log(repo) -> EventLog:
    return EventLog(repo, "ctl")


def _lane(log: EventLog, cfg: Config, lane: str, item: str, owner: PO.Instance | None) -> None:
    """``lane`` holds a live lease on ``item`` and ``owner`` owns the lane."""
    log.append("task.added", item, {"title": item, "globs": [f"{item}.py"]})
    now = time.time()
    log.append("lease.acquired", item, {"holder": lane, "at": now, "ttl_s": 5400, "kind": "task"})
    log.append("item.started", item, {})
    if owner is not None:
        OW.record_claim(log, cfg, lane, owner)


def _fixture(log: EventLog, cfg: Config, sleeper) -> None:
    _lane(log, cfg, "lane-dir", "T-dir", _dead("s-dead"))
    _lane(log, cfg, "lane-tr", "T-tr", _dead("s-dead"))
    _lane(log, cfg, "lane-fin", "T-fin", _dead("s-dead"))
    _lane(log, cfg, "lane-peer", "T-peer", sleeper("s-peer"))
    LD.record(log, cfg, "sess", "lane-dir", "build the widget and report", item="T-dir")


def _build(log, cfg, here, **kw):
    events = log.read_all()
    st = fold(events, strict=False)
    reader = RP.directive_reader(
        events, cfg, lambda lane: SimpleNamespace(ok=lane == "lane-tr", text="from the transcript")
    )
    rec = [SimpleNamespace(item="T-fin", dirty_files=0, unmerged_commits=2)]
    plan = RP.build(
        events, st, cfg, time.time(), here, recovery=rec, directive=reader,
        merge_only=lambda item: item == "T-fin", **kw,
    )  # fmt: skip
    return events, st, plan


def _by(plan) -> dict:
    return {r["lane"]: r for r in plan["rows"]}


def test_three_dead_lanes_and_a_live_peer(log, cfg, sleeper):
    _fixture(log, cfg, sleeper)
    _events, _st, plan = _build(log, cfg, _me())
    rows = _by(plan)
    assert rows["lane-dir"]["class"] == RP.DEAD_OWNER_ORPHAN
    assert "build the widget and report" in rows["lane-dir"]["directive"]
    assert rows["lane-dir"]["directive_source"] == "log"
    assert rows["lane-dir"]["adopt"] == "ddflow lanes adopt lane-dir --epoch 1"
    assert rows["lane-dir"]["command"] == "DDFLOW_AGENT=lane-dir ddflow lanes brief lane-dir"
    assert rows["lane-tr"]["directive_source"] == "transcript"
    assert "from the transcript" in rows["lane-tr"]["directive"]
    assert rows["lane-fin"]["class"] == RP.FINISHED_UNMERGED
    assert rows["lane-fin"]["command"] == "ddflow merge T-fin"
    peer = rows["lane-peer"]
    assert peer["class"] == RP.PEER_LIVE and peer["adopt"] == "" and peer["command"] == ""
    assert plan["total"] == 4 and plan["more"] == 0
    # listed takeable first, the read-only peer last
    assert [r["class"] for r in plan["rows"]][-1] == RP.PEER_LIVE


def test_the_rendered_section_carries_the_exact_resume_text(log, cfg, sleeper):
    _fixture(log, cfg, sleeper)
    _events, _st, plan = _build(log, cfg, _me())
    text = "\n".join(RP.render_lines(plan, "Agent tool"))
    assert text.startswith("## RESUME LANES (4)")
    assert "Ask the operator ONCE" in text and "Agent tool" in text
    assert "`ddflow lanes adopt lane-dir --epoch 1`" in text
    assert "lane-peer** PEER_LIVE" in text
    assert "lane-peer` " not in text  # no command is printed for a live peer
    assert "1 lane(s)" not in RP.status_line(plan)
    assert RP.status_line(plan) == "3 lane(s) can be resumed: `ddflow lanes resume`"


def test_a_lane_with_no_directive_says_where_to_look(log, cfg):
    _lane(log, cfg, "lane-x", "T-x", _dead("s-dead"))
    _e, _s, plan = _build(log, cfg, _me())
    row = _by(plan)["lane-x"]
    assert row["directive"] == "" and row["directive_source"] == ""
    assert "no directive recorded: `ddflow lanes brief lane-x`" in "\n".join(RP.render_lines(plan))


def test_only_live_peers_print_nothing(log, cfg, sleeper):
    _lane(log, cfg, "lane-peer", "T-peer", sleeper("s-peer"))
    _e, _s, plan = _build(log, cfg, _me())
    assert plan["rows"] == [] and RP.render_lines(plan) == [] and RP.status_line(plan) == ""


def test_off_prints_nothing(log, cfg, sleeper):
    _fixture(log, cfg, sleeper)
    cfg.recovery.session_start = "off"
    _e, _s, plan = _build(log, cfg, _me())
    assert plan["rows"] == [] and RP.render_lines(plan) == []


def test_a_changed_boot_id_is_a_restarted_boot_and_a_dirty_tree_is_inspected_first(
    log, cfg, sleeper
):
    gone = replace(_me(), session="s-old", boot_id="boot-before-the-restart")
    _lane(log, cfg, "lane-boot", "T-boot", gone)
    _lane(log, cfg, "lane-dirty", "T-dirty", _dead("s-dead"))
    events = log.read_all()
    plan = RP.build(
        events, fold(events, strict=False), cfg, time.time(), _me(),
        recovery=[SimpleNamespace(item="T-dirty", dirty_files=3, unmerged_commits=0)],
    )  # fmt: skip
    rows = _by(plan)
    assert rows["lane-boot"]["class"] == RP.RESTARTED_BOOT
    assert rows["lane-dirty"]["class"] == RP.DIRTY_TREE
    assert "inspect it first" in rows["lane-dirty"]["why"]
    assert rows["lane-dirty"]["command"].startswith("git -C")


def test_the_plan_is_bounded_and_says_what_it_left_out(log, cfg, sleeper):
    for i in range(5):
        _lane(log, cfg, f"lane-{i}", f"T-{i}", _dead("s-dead"))
    cfg.recovery.max_rows = 2
    _e, _s, plan = _build(log, cfg, _me())
    assert len(plan["rows"]) == 2 and plan["more"] == 3 and plan["total"] == 5
    assert "3 more: `ddflow lanes resume`" in "\n".join(RP.render_lines(plan))
    _e, _s, everything = _build(log, cfg, _me(), show_all=True)
    assert len(everything["rows"]) == 5


def test_propose_records_each_lane_once_and_takes_nothing(log, cfg, sleeper):
    _fixture(log, cfg, sleeper)
    for _ in range(2):  # a session reads the brief many times
        events, st, plan = _build(log, cfg, _me())
        ACT.apply(log, cfg, st, events, plan, _me(), time.time())
    got = [e for e in log.read_all() if e.kind == "lane.resume"]
    assert sorted(e.data["lane"] for e in got) == ["lane-dir", "lane-fin", "lane-tr"]
    assert {e.data["outcome"] for e in got} == {"proposed"}
    assert [e for e in log.read_all() if e.kind == "lane.owned" and e.data["via"] == "adopt"] == []


def test_auto_adopts_what_may_be_adopted_and_asks_for_the_rest(log, cfg, sleeper):
    _fixture(log, cfg, sleeper)
    cfg.recovery.session_start = "auto"
    events, st, plan = _build(log, cfg, _me())
    ACT.apply(log, cfg, st, events, plan, _me(), time.time())
    out = {e.data["lane"]: e.data for e in log.read_all() if e.kind == "lane.resume"}
    assert out["lane-dir"]["outcome"] == "started" and out["lane-tr"]["outcome"] == "started"
    assert out["lane-fin"]["outcome"] == "skipped" and "merging asks" in out["lane-fin"]["reason"]
    assert "lane-peer" not in out  # a live peer's lane is never decided about
    owners = OW.latest(log.read_all())
    assert owners["lane-dir"].epoch == 2 and owners["lane-dir"].session == "s-me"
    assert owners["lane-peer"].session == "s-peer"
    assert _by(plan)["lane-dir"]["done"] == "adopted"


def test_the_taken_lane_stays_in_the_plan_until_it_runs(log, cfg, sleeper):
    _fixture(log, cfg, sleeper)
    cfg.recovery.session_start = "auto"
    events, st, plan = _build(log, cfg, _me())
    ACT.apply(log, cfg, st, events, plan, _me(), time.time())
    events, st, again = _build(log, cfg, _me())
    row = _by(again)["lane-dir"]
    assert row["done"] == "adopted" and row["adopt"] == ""
    assert "launch it" in row["why"] and row["command"].endswith("ddflow lanes brief lane-dir")
    before = len([e for e in log.read_all() if e.kind == "lane.resume"])
    ACT.apply(log, cfg, st, events, again, _me(), time.time())  # a second read adopts nothing new
    assert len([e for e in log.read_all() if e.kind == "lane.resume"]) == before
    # once the lane's lease shows a sign of life the row goes away
    log.append("lease.renewed", "T-dir", {"holder": "lane-dir", "at": time.time() + 5})
    _e, _s, later = _build(log, cfg, _me())
    assert "lane-dir" not in _by(later)


def test_auto_stays_inside_the_caps_and_says_why(log, cfg, sleeper):
    _fixture(log, cfg, sleeper)
    cfg.recovery.session_start = "auto"
    cfg.dispatch.actions_max = 1
    events, st, plan = _build(log, cfg, _me())
    ACT.apply(log, cfg, st, events, plan, _me(), time.time())
    out = {e.data["lane"]: e.data for e in log.read_all() if e.kind == "lane.resume"}
    started = [lane for lane, d in out.items() if d["outcome"] == "started"]
    assert len(started) == 1
    skipped = [
        d for d in out.values() if d["outcome"] == "skipped" and "actions_max" in d["reason"]
    ]
    assert len(skipped) == 1


def test_the_per_lane_hourly_cap_skips_a_lane_resumed_too_often(log, cfg, sleeper):
    _lane(log, cfg, "lane-x", "T-x", _dead("s-dead"))
    cfg.recovery.session_start = "auto"
    cfg.dispatch.resume_per_lane_h = 1
    for _ in range(2):  # the lane dies again after each adoption
        events, st, plan = _build(log, cfg, _me())
        ACT.apply(log, cfg, st, events, plan, _me(), time.time())
        OW.record_claim(log, cfg, "lane-x", _dead("s-dead2"))
    out = [e.data for e in log.read_all() if e.kind == "lane.resume"]
    assert [d["outcome"] for d in out] == ["started", "skipped"]
    assert "resume_per_lane_h 1" in out[1]["reason"]


def test_auto_asks_once_when_a_restart_took_many_lanes(log, cfg):
    gone = replace(_me(), session="s-old", boot_id="boot-before-the-restart")
    for i in range(4):
        _lane(log, cfg, f"lane-{i}", f"T-{i}", gone)
    cfg.recovery.session_start = "auto"
    events, st, plan = _build(log, cfg, _me())
    assert plan["ask"] is True  # 4 > ask_lanes (3)
    ACT.apply(log, cfg, st, events, plan, _me(), time.time())
    out = [e.data for e in log.read_all() if e.kind == "lane.resume"]
    assert {d["outcome"] for d in out} == {"skipped"}
    assert all("ask the operator once" in d["reason"] for d in out)
    assert "Ask the operator ONCE" in "\n".join(RP.render_lines(plan))


def test_two_control_sessions_never_both_take_a_lane(log, cfg, sleeper):
    _lane(log, cfg, "lane-x", "T-x", _dead("s-dead"))
    cfg.recovery.session_start = "auto"
    first, second = _me(), sleeper("s-second")
    # both read the plan before either acts
    e1, st1, p1 = _build(log, cfg, first)
    e2, st2, p2 = _build(log, cfg, second)
    ACT.apply(log, cfg, st1, e1, p1, first, time.time())
    ACT.apply(log, cfg, st2, e2, p2, second, time.time())
    owned = [e.data for e in log.read_all() if e.kind == "lane.owned"]
    assert [d["epoch"] for d in owned] == [1, 2]  # one adoption, not two
    assert owned[-1]["session"] == "s-me"
    assert p2["rows"][0]["done"].startswith("skipped")
    # the second session, reading again, sees the lane as a live peer's
    _e, _s, later = _build(log, cfg, second)
    assert [r["class"] for r in later["rows"]] == [] and later["counts"] == {RP.PEER_LIVE: 1}


def test_auto_under_no_known_session_takes_nothing(log, cfg):
    _lane(log, cfg, "lane-x", "T-x", _dead("s-dead"))
    cfg.recovery.session_start = "auto"
    anon = PO.Instance("", PO.boot_id(), PO.pid_namespace(), PO.hostname(), 0, "")
    events, st, plan = _build(log, cfg, anon)
    ACT.apply(log, cfg, st, events, plan, None, time.time())
    out = [e.data for e in log.read_all() if e.kind == "lane.resume"]
    assert [d["outcome"] for d in out] == ["skipped"]
    assert "no known control session" in out[0]["reason"]


def test_the_session_start_surface_is_a_dry_run_safe_and_records_once(repo, log, cfg, sleeper):
    _fixture(log, cfg, sleeper)
    st = fold(log.read_all(), strict=False)
    before = len(log.read_all())
    got = RL.session_start(repo, log, cfg, st, None, recovery=[], dry_run=True)
    assert got and got[0].startswith("## RESUME LANES")
    assert len(log.read_all()) == before  # a hook probe writes nothing
    RL.session_start(repo, log, cfg, st, None, recovery=[])
    RL.session_start(repo, log, cfg, st, None, recovery=[])
    assert len([e for e in log.read_all() if e.kind == "lane.resume"]) >= 1


def test_an_unadopted_repo_gets_no_ddflow_directory(tmp_path):
    from _cli_helpers import run_cli

    r = tmp_path / "bare"
    r.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    code, _out, _err = run_cli(r, "lanes", "resume")
    assert not (r / ".ddflow").exists(), code


def _seeded_cli_project(repo, owner: PO.Instance) -> EventLog:
    """An adopted project with one lane holding a lease, owned by ``owner``."""
    from _cli_helpers import run_cli

    run_cli(repo, "init")
    log = EventLog(repo, "seed")
    log.append("phase.added", "P1", {"title": "Phase one"})
    _lane(log, Config(), "lane-x", "T-x", owner)
    return log


def test_brief_and_the_session_start_hook_open_with_resume_lanes(repo):
    from _cli_helpers import run_cli

    _seeded_cli_project(repo, _dead("s-dead"))
    for args in (("brief",), ("hooks", "session-start")):
        code, out, err = run_cli(repo, *args)
        assert code == 0, err
        assert "## RESUME LANES (1)" in out, out
        assert "`ddflow lanes adopt lane-x --epoch 1`" in out
        assert "DDFLOW_AGENT=lane-x" not in out.split("## RESUME LANES")[0]  # it comes first
    # the brief ABOUT an item is a lane's own: no section
    code, out, err = run_cli(repo, "brief", "--item", "T-x")
    assert "RESUME LANES" not in out


def test_the_session_start_mode_off_prints_nothing_and_writes_nothing(repo):
    from _cli_helpers import run_cli

    log = _seeded_cli_project(repo, _dead("s-dead"))
    run_cli(repo, "config", "recovery.session_start", "off")
    before = len(log.read_all())
    code, out, err = run_cli(repo, "brief")
    assert code == 0, err
    assert "RESUME LANES" not in out
    assert not [e for e in log.read_all()[before:] if e.kind == "lane.resume"]


def test_lanes_resume_without_a_lane_is_the_plan_and_with_a_lane_the_old_answer(repo):
    import json

    from _cli_helpers import run_cli

    _seeded_cli_project(repo, _dead("s-dead"))
    code, out, err = run_cli(repo, "lanes", "resume")
    assert code == 0, err
    assert "lane-x" in out and "DEAD_OWNER_ORPHAN" in out
    code, out, err = run_cli(repo, "lanes", "resume", "lane-x", "--json")
    assert "resume" in json.loads(out)  # the per-lane answer is unchanged


def test_status_carries_one_line_with_the_count_and_the_command(repo):
    from _cli_helpers import run_cli

    _seeded_cli_project(repo, _dead("s-dead"))
    code, out, err = run_cli(repo, "status")
    assert code == 0, err
    assert "1 lane(s) can be resumed: `ddflow lanes resume`" in out, out
    assert out.count("can be resumed") == 1


def test_a_transcript_directive_is_fenced_as_the_transcript_not_the_log(log, cfg, sleeper):
    _fixture(log, cfg, sleeper)
    _e, _s, plan = _build(log, cfg, _me())
    rows = _by(plan)
    assert 'by="harness-transcript"' in rows["lane-tr"]["directive"]
    assert 'by="log"' in rows["lane-dir"]["directive"]


def test_a_dirty_tree_row_names_the_real_worktree(log, cfg):
    _lane(log, cfg, "lane-dirty", "T-dirty", _dead("s-dead"))
    events = log.read_all()
    rec = SimpleNamespace(item="T-dirty", dirty_files=2, unmerged_commits=0, worktree="/w/T dirty")
    plan = RP.build(events, fold(events, strict=False), cfg, time.time(), _me(), recovery=[rec])
    assert _by(plan)["lane-dirty"]["command"] == "git -C '/w/T dirty' diff main"


def test_a_taken_lane_stays_listed_past_the_window_until_it_shows_life(log, cfg):
    _lane(log, cfg, "lane-x", "T-x", _dead("s-dead"))
    cfg.recovery.session_start = "auto"
    events, st, plan = _build(log, cfg, _me())
    ACT.apply(log, cfg, st, events, plan, _me(), time.time())
    cfg.recovery.window_s = 1
    events = log.read_all()
    got = RP.build(events, fold(events, strict=False), cfg, time.time() + 7200, _me())
    assert _by(got)["lane-x"]["done"] == "adopted"
