"""WF-lanes-roster-cap: `ddflow lanes` leaves ghost lanes out, caps its rows and says so.

A lane that holds nothing and has not written an event for `[lanes].ghost_after_s` is `gone`:
left out of the default table (counted in a footer), never "idle with ready work". The table
obeys `[output].max_rows` with a "more" footer; `--all` lists every lane.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from conftest import run_cli
from lanes_fixture import T0, Log, build_inputs

from ddflow.services import lanes as LN
from ddflow.services.lanes import lead as LD
from ddflow.services.lanes import states as S

H = 3600.0
NOW = T0 + 20 * H


def _roster_log(ghosts: int = 100, live: int = 3) -> Log:
    """``ghosts`` lanes that finished a claim 20 h before NOW, ``live`` that beat just now,
    and one ready task, so every ghost has "ready work" beside it."""
    g = Log()
    g.task("R", "r.py")
    for i in range(ghosts):
        tid = f"G{i}"
        g.task(tid, f"g{i}.py")
        g.claim(f"ghost-{i:03d}", tid, T0, f"g{i}.py")
        g.complete(f"ghost-{i:03d}", tid, T0 + 10)
        g.release(f"ghost-{i:03d}", tid, T0 + 20)
    for i in range(live):
        tid = f"L{i}"
        g.task(tid, f"l{i}.py")
        g.claim(f"live-{i}", tid, NOW - 60, f"l{i}.py")
        g.beat(f"live-{i}", tid, NOW - 10)
    return g


def _ledger(g: Log, **lanes_cfg):
    st, cfg, plan = build_inputs(g.events, NOW)
    for k, v in lanes_cfg.items():
        setattr(cfg.lanes, k, v)
    return LN.build(g.events, st, cfg, NOW, plan), cfg


def test_a_free_lane_silent_past_the_ttl_is_gone_not_idle_with_ready_work():
    lanes, _cfg = _ledger(_roster_log())
    states = {ln.name: ln.state for ln in lanes}
    assert [n for n, s in states.items() if s == S.GONE] == [f"ghost-{i:03d}" for i in range(100)]
    assert all(s == S.WORKING for n, s in states.items() if n.startswith("live-"))
    assert S.IDLE_READY not in states.values()


def test_ghost_after_s_zero_keeps_every_lane_a_lane():
    lanes, _cfg = _ledger(_roster_log(ghosts=4), ghost_after_s=0, idle_s=0)
    assert {ln.state for ln in lanes if ln.name.startswith("ghost-")} == {S.IDLE_READY}


def test_idle_with_ready_work_needs_an_event_inside_idle_s():
    g = Log()
    g.task("R", "r.py")
    g.task("Q", "q.py")
    g.claim("fresh", "Q", NOW - 100, "q.py")
    g.release("fresh", "Q", NOW - 90)
    g.claim("quiet", "Q", NOW - 4000, "q.py")
    g.release("quiet", "Q", NOW - 3900)
    lanes, _cfg = _ledger(g)
    got = {ln.name: ln.state for ln in lanes}
    assert got == {"fresh": S.IDLE_READY, "quiet": S.IDLE}


def test_default_table_has_the_live_rows_and_a_gone_footer():
    lanes, cfg = _ledger(_roster_log())
    roster = LN.select_roster(lanes, cfg)
    assert [ln.name for ln in roster.shown] == ["live-0", "live-1", "live-2"]
    text = LN.render_ledger(roster.shown, NOW, footer=roster.footer)
    assert len(text.splitlines()) == 1 + 3 + 1  # header, three lanes, footer
    assert "100 gone" in text and "--all" in text


def test_all_lists_every_lane_up_to_the_row_cap():
    lanes, cfg = _ledger(_roster_log())
    roster = LN.select_roster(lanes, cfg, show_all=True)
    assert len(roster.shown) == 103 and roster.more == 0 and roster.gone == 0


def test_the_table_obeys_output_max_rows_and_says_how_many_more():
    lanes, cfg = _ledger(_roster_log(ghosts=0, live=12))
    cfg.output.max_rows = 5
    roster = LN.select_roster(lanes, cfg)
    assert len(roster.shown) == 5 and roster.more == 7
    assert "7 more" in roster.footer and "output].max_rows=5" in roster.footer
    assert LN.select_roster(lanes, cfg, show_all=True).more == 0
    cfg.output.allow_full = False  # no call may lift the cap: --all says so and keeps it
    refused = LN.select_roster(lanes, cfg, show_all=True)
    assert refused.more == 7 and "allow_full" in refused.footer
    # the default view must not promise what --all cannot do
    default = LN.select_roster(lanes, cfg)
    assert "allow_full" in default.footer and "everything:" not in default.footer


def test_a_heartbeat_keeps_a_free_lane_from_being_a_ghost():
    g = Log()
    g.task("R", "r.py")
    g.claim("beating", "R", NOW - 9000, "r.py")
    g.release("beating", "R", NOW - 8900)
    lanes, _cfg = _ledger(g)
    assert [ln.state for ln in lanes] == [S.GONE]
    # a lease.renewed after the release is the lane's newest word: heard from, not gone
    g.beat("beating", "R", NOW - 100)
    lanes, _cfg = _ledger(g)
    assert [ln.state for ln in lanes] != [S.GONE]


def test_a_stopped_unfinished_lane_silent_past_the_ttl_is_gone():
    g = Log()
    g.task("U", "u.py")
    g.session("ended", "sN", NOW - 20100, ended=NOW - 20000)
    g.claim("ended", "U", NOW - 20100, "u.py")
    g.release("ended", "U", NOW - 20000)
    lanes, _cfg = _ledger(g)
    assert [ln.state for ln in lanes if ln.name == "ended"] == [S.GONE]


def test_the_cut_keeps_working_lanes_before_idle_ones():
    g = _roster_log(ghosts=0, live=2)
    g.task("Q", "q.py")
    g.claim("a-idle", "Q", NOW - 100, "q.py")
    g.release("a-idle", "Q", NOW - 90)
    lanes, cfg = _ledger(g)
    cfg.output.max_rows = 2
    assert [ln.name for ln in LN.select_roster(lanes, cfg).shown] == ["live-0", "live-1"]


def test_lead_eta_reads_the_full_ledger_not_the_capped_table():
    """The row cap is a display limit, not a lead-selection one: a lane whose held item is
    last on the critical path still gets its ETA when the table cut it (WF critic #2)."""
    g = Log()
    g.task("A", "a.py", needs="B")
    g.task("B", "b.py")
    g.claim("lead-a", "A", NOW - 60, "a.py")
    g.claim("busy-0", "B", NOW - 60, "b.py")
    st, cfg, _plan = build_inputs(g.events, NOW)
    lanes = LN.build(g.events, st, cfg, NOW, _plan)
    cfg.output.max_rows = 1
    roster = LN.select_roster(lanes, cfg)
    assert [ln.name for ln in roster.shown] == ["busy-0"]
    text = LD.summary(roster.shown, st, NOW, footer=roster.footer, eta_over=lanes)
    assert "lead-a: ETA:" in text


def test_cli_and_json_leave_the_ghost_out_and_all_brings_it_back(repo):
    run_cli(repo, "init")
    run_cli(repo, "task", "add", "X", "--title", "X fixture", "--globs", "f.py")
    assert run_cli(repo, "claim", "X", "--no-worktree", agent="ghost")[0] == 0
    assert run_cli(repo, "abandon", "X", "--reason", "not needed", agent="ghost")[0] == 0
    run_cli(repo, "config", "lanes.ghost_after_s", "1")
    time.sleep(2.2)
    code, out, _ = run_cli(repo, "lanes", "--json")
    body = json.loads(out)
    assert body["lanes"] == [] and body["gone"] == 1 and "1 gone" in body["text"]
    code, out, _ = run_cli(repo, "lanes", "--all", "--json")
    body = json.loads(out)
    assert code == 0 and [ln["state"] for ln in body["lanes"]] == [S.GONE] and body["gone"] == 0


def test_mcp_all_argument_and_the_cap_reach_the_ledger(repo):
    from helpers import rpc_call, tool_json

    from ddflow.surfaces.mcp import Server

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "X", "--title", "X fixture", "--globs", "f.py")
    assert run_cli(repo, "claim", "X", "--no-worktree", agent="ghost")[0] == 0
    assert run_cli(repo, "abandon", "X", "--reason", "not needed", agent="ghost")[0] == 0
    run_cli(repo, "config", "lanes.ghost_after_s", "1")
    time.sleep(2.2)
    server = Server(repo)
    default = tool_json(rpc_call(server, "ddflow_lanes"))
    everything = tool_json(rpc_call(server, "ddflow_lanes", all=True))
    assert default["lanes"] == [] and default["gone"] == 1
    assert [ln["state"] for ln in everything["lanes"]] == [S.GONE] and everything["gone"] == 0


def test_the_ghost_and_idle_thresholds_are_inclusive_and_the_cap_exact():
    """Boundaries: silent exactly ghost_after_s is gone, one second less is not; a table of
    exactly max_rows lanes is not cut."""
    g = Log()
    g.task("R", "r.py")
    g.claim("edge", "R", NOW - 7300, "r.py")
    g.release("edge", "R", NOW - 7200)
    g.claim("inside", "R", NOW - 7300, "r.py")
    g.release("inside", "R", NOW - 7199)
    lanes, cfg = _ledger(g)
    assert {ln.name: ln.state == S.GONE for ln in lanes} == {"edge": True, "inside": False}
    exact, cfg = _ledger(_roster_log(ghosts=0, live=3))
    cfg.output.max_rows = 3
    assert LN.select_roster(exact, cfg).more == 0
    cfg.output.max_rows = 2
    assert LN.select_roster(exact, cfg).more == 1
