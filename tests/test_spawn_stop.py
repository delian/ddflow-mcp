"""XA-spawn-stop: `ddflow spawn stop <lane>` interrupts a detached worker, then stops it.

The falsifier (`test_stop_ends_an_agent_that_ignores_the_interrupt`) failed before the verb existed:
`spawn stop` was no command, so the fake agent ran on. Only the FAKE agent ever runs; no real agent,
no model, no network. The fixtures are those of tests/test_spawn_run.py.
"""

# ruff: noqa: F811  (the `proj` fixture is imported from the run tests, then requested)
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cli_helpers import run_cli
from _wait import scaled, wait_until
from test_spawn_run import (  # noqa: F401 -- the fixtures and helpers of the run tests
    _cfg,
    _clean_env,
    _wrapper,
    proj,
    run,
    spawn,
)

from ddflow.services import jobs as J
from ddflow.services.lanes import registry as REG
from ddflow.services.spawn import stop as ST


def _ended(repo: Path, lane: str) -> list[dict]:
    return [
        json.loads(ln)["data"]
        for f in (repo / ".ddflow" / "events").glob("*.jsonl")
        for ln in f.read_text().splitlines()
        if '"lane.ended"' in ln and lane in ln
    ]


def _running(repo: Path, lane: str) -> dict:
    code, got, raw = run(repo)
    assert code == 0, raw
    lane_id = got["lane"]["id"]
    wait_until(lambda: spawn(repo, "status", lane_id)[1]["lane"].get("lane_pid"), scaled(30))
    return spawn(repo, "status", lane_id)[1]["lane"] | {"id": lane_id}


def _wait_ended(repo: Path, lane: str, s: float = 60) -> dict:
    wait_until(lambda: spawn(repo, "status", lane)[1]["lane"].get("state") == "ended", scaled(s))
    return spawn(repo, "status", lane)[1]["lane"]


# --- the falsifier and the contract's two steps -----------------------------------------------


def test_stop_ends_an_agent_that_ignores_the_interrupt(proj, tmp_path):
    """The interrupt is ignored: the supervisor stops the lane after `lanes.stop_grace_s`."""
    _wrapper(tmp_path, hang=True, ignore_int=True)
    _cfg(proj, "lanes", stop_grace_s=1)
    st = _running(proj, "")
    lane, agent = st["id"], st["lane_pid"]
    assert J.alive(agent)
    code, got, raw = spawn(proj, "stop", lane)
    assert code == 0 and got["lane"]["id"] == lane, raw
    end = _wait_ended(proj, lane)
    assert not J.alive(agent) and not J.alive(end["supervisor_pid"]), end
    assert [e["class"] for e in _ended(proj, lane)] == ["operator_stopped"], _ended(proj, lane)


def test_stop_interrupts_first_an_agent_that_honours_it(proj):
    """A long grace is never waited out when the agent honours the interrupt."""
    _cfg(proj, "lanes", stop_grace_s=120)
    st = _running(proj, "")
    lane, agent = st["id"], st["lane_pid"]
    t0 = time.monotonic()
    code, _got, raw = spawn(proj, "stop", lane)
    assert code == 0, raw
    _wait_ended(proj, lane, 30)
    assert time.monotonic() - t0 < 120 and not J.alive(agent)  # well inside stop_grace_s
    assert [e["class"] for e in _ended(proj, lane)] == ["operator_stopped"]


# --- refusals: each signals nothing ----------------------------------------------------------


def test_an_unknown_lane_is_refused(proj):
    code, _got, raw = spawn(proj, "stop", "nonesuch-1")
    assert code == 3 and "nonesuch-1" in raw


def test_an_ended_lane_is_refused(proj, tmp_path):
    _wrapper(tmp_path, hang=False)
    code, got, raw = run(proj)
    assert code == 0, raw
    lane = got["lane"]["id"]
    _wait_ended(proj, lane)
    code, _g, raw = spawn(proj, "stop", lane)
    assert code == 3 and "ended" in raw
    assert len(_ended(proj, lane)) == 1  # the refusal wrote no second end


def _victim() -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])


@pytest.mark.parametrize("start", ["recycled", ""])
def test_a_pid_that_is_not_the_recorded_supervisor_is_never_signalled(proj, start):
    """The registry names a live pid, but it is not the process ddflow started (its start time
    differs, or none was recorded): the stop refuses and the process lives."""
    victim = _victim()
    try:
        REG.write(
            REG.Entry(
                lane="reuse-1",
                repo=str(proj),
                state=REG.RUNNING,
                supervisor_pid=victim.pid,
                supervisor_start=start or "",
                started_at=1.0,
            )
        )
        if start:
            REG.update(proj, "reuse-1", supervisor_start="not-its-start-time")
        code, _g, raw = spawn(proj, "stop", "reuse-1")
        assert code == 3, raw
        time.sleep(0.3)
        assert victim.poll() is None, "a process ddflow did not start was signalled"
    finally:
        victim.kill()
        victim.wait()


def test_the_stop_signals_only_the_supervisor_pid_of_the_registry(proj, monkeypatch):
    """No pattern matching: of two live processes, only the registry's pid is the target."""
    mine, other = _victim(), _victim()
    try:
        REG.write(
            REG.Entry(
                lane="two-1",
                repo=str(proj),
                state=REG.RUNNING,
                supervisor_pid=mine.pid,
                supervisor_start=J.proc_start(mine.pid),
                started_at=1.0,
            )
        )
        code, _g, raw = spawn(proj, "stop", "two-1")
        assert code == 0, raw
        wait_until(lambda: mine.poll() is not None, scaled(10))  # SIGTERM (default action)
        assert other.poll() is None
    finally:
        for p in (mine, other):
            p.kill()
            p.wait()


# --- the pure judgement ----------------------------------------------------------------------


def _entry(**kw) -> REG.Entry:
    base = {
        "lane": "l-1",
        "repo": "/r",
        "state": REG.RUNNING,
        "supervisor_pid": 7,
        "supervisor_start": "99",
    }
    return REG.Entry(**{**base, **kw})


def test_judge_names_the_one_pid_or_the_refusal_and_its_next_call():
    assert ST.judge("l-1", _entry(), supervisor_alive=True).pid == 7
    for entry, alive, code in (
        (None, True, "unknown_lane"),
        (_entry(state=REG.ENDED), True, "ended"),
        (_entry(state=REG.FAILED), True, "ended"),
        (_entry(supervisor_pid=0), False, "not_started"),
        (_entry(supervisor_start=""), True, "no_identity"),
        (_entry(), False, "gone"),
    ):
        v = ST.judge("l-1", entry, supervisor_alive=alive)
        assert not v.ok and v.code == code and v.pid == 0 and v.next, (code, v)


def test_a_stop_right_after_the_run_is_not_lost(proj):
    """The supervisor registers itself a moment after `run` returns; a stop in that window is
    queued (a marker the supervisor reads as it starts) and the lane still ends as operator_stopped."""
    code, got, raw = run(proj)
    assert code == 0, raw
    lane = got["lane"]["id"]
    code, _g, raw = spawn(proj, "stop", lane)  # no wait: the supervisor may not have registered
    assert code == 0, raw
    _wait_ended(proj, lane, 60)
    assert [e["class"] for e in _ended(proj, lane)] == ["operator_stopped"]
    assert not REG.stop_requested(proj, lane)  # the marker is cleared when the lane ends


def test_a_starting_lane_with_no_supervisor_yet_gets_a_marker_not_a_signal(proj):
    now = time.time()
    REG.write(REG.Entry(lane="start-1", repo=str(proj), started_at=now))  # state starting, no pid
    code, got, raw = spawn(proj, "stop", "start-1")
    assert code == 0 and got["lane"]["queued"] is True, raw
    assert REG.stop_requested(proj, "start-1")


def test_a_registered_lane_whose_start_grace_passed_is_settled_not_queued(proj):
    """It was refused (`not_started`) with no other route: nothing could ever end it (Bd32f14f505)."""
    REG.write(REG.Entry(lane="dead-1", repo=str(proj), started_at=1.0))  # long ago, no pid
    code, _g, raw = spawn(proj, "stop", "dead-1")
    assert code == 0, raw
    assert REG.read(proj, "dead-1").state == REG.FAILED
    assert not REG.stop_requested(proj, "dead-1")


def test_the_cli_names_stop_in_its_help(repo):
    run_cli(repo, "init")
    assert "stop" in run_cli(repo, "spawn", "--help")[1]


@pytest.mark.skipif(not Path("/proc/self/cmdline").exists(), reason="needs /proc")
def test_the_registry_names_the_python_supervisor_not_the_jobs_shell(proj):
    """The job's pid is a `sh -c` wrapper; a stop that signalled it would leave the lane running."""
    st = _running(proj, "")
    cmd = Path(f"/proc/{st['supervisor_pid']}/cmdline").read_bytes()
    assert b"ddflow.api.spawn_supervise" in cmd and not cmd.startswith(b"/bin/sh"), cmd
