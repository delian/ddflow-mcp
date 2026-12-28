"""Hold-and-wait is gone: a refused widening or claim returns at once and leaves a
`lease.waiting` record; the records are the wait-for graph (DX-no-hold-and-wait).

2026-10-15: three agents held their old globs and polled for each other's, 45+ minutes.
Now the refusal registers who waits for whom (a logged, folded, replayable event), says
which of the waiter's OWN globs others are waiting for once the wait outlasts
`[lease].wait_max_s`, and the record ends with the waiter's lease."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.adapters.clock import DEFAULT as CLOCK
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import waiting as WG
from ddflow.surfaces import cli

A, B = "agent-a", "agent-b"
#: What one refused widening may ask of git; it was 5 on 2026-12-28, and a poll asks many times that.
MOST_GIT_CALLS = 8


def _two_holders(repo) -> None:
    assert run_cli(repo, "init", agent=A)[0] == 0
    for item, g in (("T1", "src/a.py"), ("T2", "src/b.py")):
        assert run_cli(repo, "task", "add", item, "--title", item, "--globs", g, agent=A)[0] == 0
    assert run_cli(repo, "claim", "T1", "--no-worktree", agent=A)[0] == 0
    assert run_cli(repo, "claim", "T2", "--no-worktree", agent=B)[0] == 0


def _state(repo):
    return fold(EventLog(repo, "reader").read_all(), strict=False)


def _cfg(repo):
    return Config.load(repo)


def _cross_widen(repo):
    ra = run_cli(repo, "update", "T1", "--globs", "src/a.py,src/b.py", agent=A)
    rb = run_cli(repo, "update", "T2", "--globs", "src/b.py,src/a.py", agent=B)
    return ra, rb


def test_two_crossed_widenings_register_two_waits_and_the_graph_shows_the_cycle(repo):
    _two_holders(repo)
    (ca, *_), (cb, *_) = _cross_widen(repo)
    assert ca == 3 and cb == 3  # refused, exit 3
    st = _state(repo)
    assert set(st.waiting) == {"T1", "T2"}
    assert st.waiting["T1"]["holder"] == A and st.waiting["T2"]["holder"] == B
    graph = WG.wait_for_graph(st, _cfg(repo), time.time())
    assert graph == {"T1": ["T2"], "T2": ["T1"]}  # the cycle, as data


def _naps(monkeypatch) -> list[float]:
    """Every `time.sleep` from now on, but for the one inside Python's own wait for a child process
    that is about to end (`subprocess.Popen._wait`, from 1 ms on): on a busy host git takes that
    long to exit, and it is no polling of ddflow's (Ba801521c3c). That one sleeps for real."""
    naps: list[float] = []
    real = time.sleep

    def sleep(seconds: float) -> None:
        caller = sys._getframe(1)
        if (caller.f_globals["__name__"], caller.f_code.co_name) == ("subprocess", "_wait"):
            real(seconds)
        else:
            naps.append(seconds)

    monkeypatch.setattr(time, "sleep", sleep)
    return naps


def _children(monkeypatch) -> list[tuple[str, ...]]:
    """The command of every child process this one starts from now on. What a child starts, or how
    long one takes, is not seen."""
    started: list[tuple[str, ...]] = []
    real = subprocess.Popen.__init__

    def init(self, args, *rest, **kw):
        started.append((args,) if isinstance(args, str) else tuple(map(str, args)))
        real(self, args, *rest, **kw)

    monkeypatch.setattr(subprocess.Popen, "__init__", init)
    return started


def _no_wait_in_a_child(children: list[tuple[str, ...]]) -> None:
    assert {Path(c[0]).name for c in children} <= {"git"}, "nor a program that waits for it"
    assert len(children) <= MOST_GIT_CALLS, f"nor a poll through git: {children}"


@pytest.fixture
def git_that_ends_late(tmp_path, monkeypatch):
    """git closes its output and exits a moment later, as it does on a busy host."""
    slow = tmp_path / "late" / "git"
    slow.parent.mkdir()
    slow.write_text(
        f'#!/bin/sh\n"{shutil.which("git")}" "$@"\ncode=$?\nexec >&- 2>&-\nsleep 0.02\nexit $code\n'
    )
    slow.chmod(0o755)
    monkeypatch.setenv("PATH", f"{slow.parent}{os.pathsep}{os.environ['PATH']}")


@pytest.mark.parametrize("host", ["idle", "busy"])
def test_a_refusal_returns_at_once_and_keeps_the_old_globs(
    repo, monkeypatch, capsys, request, host
):
    _two_holders(repo)
    if host == "busy":
        request.getfixturevalue("git_that_ends_late")
    # what it slept, not how long it took: a busy host took 43 s for this
    naps, children = _naps(monkeypatch), _children(monkeypatch)
    code = cli.main(
        ["--repo", str(repo), "--agent", A, "update", "T1", "--globs", "src/a.py,src/b.py"]
    )
    assert code == 3 and "waiting" in capsys.readouterr().err
    assert naps == [], "no private polling"
    _no_wait_in_a_child(children)
    assert _state(repo).items["T1"].lease.globs == ["src/a.py"]  # nothing taken, nothing lost


def test_a_wait_in_a_child_is_refused(monkeypatch):
    """A poll through git, whatever it asks each time, and a program that waits."""
    children = _children(monkeypatch)
    for what in ("--version", "version") * MOST_GIT_CALLS:
        subprocess.run(["git", what], capture_output=True, timeout=30, check=True)
    with pytest.raises(AssertionError, match="a poll through git"):
        _no_wait_in_a_child(children)
    children.clear()
    subprocess.run(["sleep", "0"], timeout=30, check=True)
    with pytest.raises(AssertionError, match="a program that waits"):
        _no_wait_in_a_child(children)


def test_a_sleep_of_ddflows_own_is_counted(monkeypatch):
    """What the test above relies on: only the wait for a child is let through."""
    naps = _naps(monkeypatch)
    CLOCK.sleep(0.25)
    time.sleep(0.5)
    subprocess.run(["git", "--version"], capture_output=True, timeout=30, check=True)
    assert naps == [0.25, 0.5]


def test_asking_again_does_not_grow_the_log_and_keeps_since(repo):
    _two_holders(repo)
    run_cli(repo, "update", "T1", "--globs", "src/a.py,src/b.py", agent=A)
    first = _state(repo).waiting["T1"]
    n = len(EventLog(repo, "r").read_all())
    run_cli(repo, "update", "T1", "--globs", "src/a.py,src/b.py", agent=A)
    assert len(EventLog(repo, "r").read_all()) == n
    assert _state(repo).waiting["T1"]["since"] == first["since"]


def test_the_wait_ends_with_the_waiters_lease(repo):
    _two_holders(repo)
    run_cli(repo, "update", "T1", "--globs", "src/a.py,src/b.py", agent=A)
    st, cfg = _state(repo), _cfg(repo)
    now = time.time()
    assert "T1" in WG.standing(st, cfg, now)
    later = now + cfg.lease.ttl_s + cfg.lease.grace_s + 60  # T1's lease lapsed
    assert WG.standing(st, cfg, later) == {}
    run_cli(repo, "release", "T1", agent=A)
    assert "T1" not in WG.standing(_state(repo), cfg, time.time())


def test_the_wait_ends_when_the_holder_lets_go(repo):
    _two_holders(repo)
    run_cli(repo, "update", "T1", "--globs", "src/a.py,src/b.py", agent=A)
    run_cli(repo, "release", "T2", agent=B)
    assert WG.wait_for_graph(_state(repo), _cfg(repo), time.time()) == {}


def test_a_refused_claim_registers_a_wait_and_expires_by_ttl(repo):
    _two_holders(repo)
    assert (
        run_cli(repo, "task", "add", "T3", "--title", "t", "--globs", "src/a.py", agent=A)[0] == 0
    )
    code, _out, err = run_cli(repo, "claim", "T3", "--no-worktree", agent="agent-c")
    assert code == 3 and "waiting" in err
    st, cfg = _state(repo), _cfg(repo)
    assert WG.wait_for_graph(st, cfg, time.time()) == {"T3": ["T1"]}
    assert WG.standing(st, cfg, time.time() + cfg.lease.ttl_s + 5) == {}


def test_a_long_wait_names_the_own_globs_others_wait_for(repo):
    _two_holders(repo)
    _cross_widen(repo)
    st, cfg = _state(repo), _cfg(repo)
    now = time.time() + cfg.lease.wait_max_s + 5
    adv = WG.release_advice(st, cfg, "T1", now)
    assert adv and adv["release"] == ["src/a.py"] and adv["waiters"][0]["holder"] == B
    assert "ddflow release T1" in WG.advice_text("T1", adv, ["src/a.py"])
    assert WG.release_advice(st, cfg, "T1", time.time()) is None  # not yet over the limit
    assert WG.waiting_for(st, cfg, "T1", time.time())[0]["item"] == "T2"


def test_a_queued_request_is_served_first_come_first_served(repo):
    _two_holders(repo)
    assert run_cli(repo, "config", "lease.wait_queue", "true", agent=A)[0] == 0
    run_cli(repo, "update", "T1", "--globs", "src/a.py,src/b.py", agent=A)
    assert (
        run_cli(repo, "task", "add", "T3", "--title", "t", "--globs", "src/b.py", agent=A)[0] == 0
    )
    code, _out, err = run_cli(repo, "claim", "T3", "--no-worktree", agent="agent-c")
    assert code == 3 and "queued behind" in err
    run_cli(repo, "release", "T2", agent=B)
    code, _out, err = run_cli(repo, "claim", "T3", "--no-worktree", agent="agent-c")
    assert code == 3 and "queued behind" in err  # agent-a asked first


def test_the_waits_are_shown_in_status_brief_and_lanes(repo):
    _two_holders(repo)
    _cross_widen(repo)
    code, out, _ = run_cli(repo, "--json", "status", agent=A)
    assert code == 0 and "T1" in out and "waiting" in out
    code, out, _ = run_cli(repo, "status", agent=A)
    assert "Waiting for files:" in out and "agent-a on T1 waits" in out
    code, out, _ = run_cli(repo, "brief", agent=A)
    assert "## Waiting for files" in out
    code, out, _ = run_cli(repo, "lanes", agent=A)
    assert out.count("T1 waits for T2 (agent-b)") == 1, out  # once, not once per lane


def test_wait_max_s_zero_never_tells_the_waiter_to_release(repo):
    _two_holders(repo)
    _cross_widen(repo)
    st, cfg = _state(repo), _cfg(repo)
    cfg.lease.wait_max_s = 0
    assert WG.release_advice(st, cfg, "T1", time.time() + 100000) is None


def test_wait_queue_knob_queues_every_refusal(repo):
    _two_holders(repo)
    assert run_cli(repo, "config", "lease.wait_queue", "true", agent=A)[0] == 0
    run_cli(repo, "update", "T1", "--globs", "src/a.py,src/b.py", agent=A)
    assert _state(repo).waiting["T1"]["queue"] is True


def test_claim_queue_flag_queues_a_refused_claim(repo):
    _two_holders(repo)
    assert (
        run_cli(repo, "task", "add", "T3", "--title", "t", "--globs", "src/a.py", agent=A)[0] == 0
    )
    assert run_cli(repo, "claim", "T3", "--no-worktree", "--queue", agent="agent-c")[0] == 3
    assert _state(repo).waiting["T3"]["queue"] is True


def test_asking_again_after_half_the_reservation_refreshes_the_place(repo):
    _two_holders(repo)
    log = EventLog(repo, A)
    st, cfg = _state(repo), _cfg(repo)
    lease = st.items["T1"].lease
    want = ["src/a.py", "src/b.py"]
    first = WG.register(log, cfg, st, "T1", A, want, 1000.0, queue=True, lease=lease)
    n = len(log.read_all())
    half = WG._refresh_s(cfg)
    WG.register(log, cfg, _state(repo), "T1", A, want, 1000.0 + half * 0.5, queue=True, lease=lease)
    assert len(log.read_all()) == n  # too soon: nothing appended
    WG.register(log, cfg, _state(repo), "T1", A, want, 1000.0 + half * 1.1, queue=True, lease=lease)
    mine = _state(repo).waiting["T1"]
    assert len(log.read_all()) == n + 1
    assert mine["at"] == 1000.0 + half * 1.1 and mine["since"] == first["since"]


def test_a_changed_request_goes_to_the_back_of_the_line(repo):
    _two_holders(repo)
    for item, g in (("T3", "src/a.py"), ("T4", "src/b.py")):
        assert run_cli(repo, "task", "add", item, "--title", item, "--globs", g, agent=A)[0] == 0
    cfg = _cfg(repo)
    base = _state(repo).items["T1"].lease.acquired_at
    log = EventLog(repo, "agent-c")
    # T3 asked first (for a.py, held by T1); T4 queued later (for b.py, held by T2).
    WG.register(log, cfg, _state(repo), "T3", "agent-c", ["src/a.py"], base + 10)
    WG.register(log, cfg, _state(repo), "T4", "agent-d", ["src/b.py"], base + 20, queue=True)
    st = _state(repo)
    assert WG.queue_ahead(st, cfg, "T3", "agent-c", ["src/a.py"], base + 30) is None
    # T3 now asks for b.py as well: a CHANGED ask starts again at the back, behind T4.
    ahead = WG.queue_ahead(st, cfg, "T3", "agent-c", ["src/a.py", "src/b.py"], base + 30)
    assert ahead is not None and ahead.item == "T4"


def test_the_release_advice_names_a_runnable_command(repo):
    adv = {"waited_s": 700, "release": ["src/a.py"], "waiters": [{"holder": B, "item": "T2"}]}
    assert "ddflow release T1" in WG.advice_text("T1", adv, ["src/a.py"])  # nothing left to keep
    assert "--globs docs/**" in WG.advice_text("T1", adv, ["src/a.py", "docs/**"])


def test_a_request_queued_behind_a_waiter_is_a_wait_too(repo):
    """C waits for A's lease and D is queued behind C: D has an edge to C, so a cycle that
    closes through a queue is visible in the wait-for graph."""
    _two_holders(repo)
    assert run_cli(repo, "config", "lease.wait_queue", "true", agent=A)[0] == 0
    assert (
        run_cli(repo, "task", "add", "T3", "--title", "t", "--globs", "src/a.py", agent=A)[0] == 0
    )
    assert (
        run_cli(repo, "task", "add", "T4", "--title", "t", "--globs", "src/a.py", agent=A)[0] == 0
    )
    assert run_cli(repo, "claim", "T3", "--no-worktree", agent="agent-c")[0] == 3
    code, _out, _err = run_cli(repo, "claim", "T4", "--no-worktree", agent="agent-d")
    assert code == 3
    graph = WG.wait_for_graph(_state(repo), _cfg(repo), time.time())
    assert graph["T3"] == ["T1"] and "T3" in graph["T4"], graph


def test_a_narrowing_update_withdraws_a_stale_wait(repo):
    """B-update-queue-wait-not-withdrawable: a queued refused widening is waiting for files
    the agent then drops; the record must not linger as a false cycle (there was no
    withdraw)."""
    _two_holders(repo)
    run_cli(repo, "update", "T1", "--globs", "src/a.py,src/b.py", "--queue", agent=A)
    assert "T1" in WG.standing(_state(repo), _cfg(repo), time.time())
    run_cli(repo, "update", "T1", "--globs", "src/a.py", agent=A)
    assert "T1" not in WG.standing(_state(repo), _cfg(repo), time.time())


def test_a_new_withheld_ask_replaces_a_cancelled_wait_not_lingers_it(repo):
    """grok-4.7 refutation probe: when a later ask takes its free subset and withholds a
    NEW file, the OLD cancelled ask must not stay standing -- `register` replaces it with
    the withheld ask, so the still-wanted file is the one the graph shows."""
    _two_holders(repo)  # T1 (src/a.py), T2 (src/b.py)
    assert (
        run_cli(repo, "task", "add", "T3", "--title", "t3", "--globs", "src/c.py", agent=A)[0] == 0
    )
    assert run_cli(repo, "claim", "T3", "--no-worktree", agent="agent-c")[0] == 0
    run_cli(repo, "update", "T1", "--globs", "src/a.py,src/b.py", agent=A)  # refused (b.py held)
    run_cli(repo, "update", "T1", "--globs", "src/a.py,src/c.py,src/d.py", agent=A)
    waiting = _state(repo).waiting["T1"]
    assert list(waiting["globs"]) == ["src/c.py"], waiting  # the withheld ask, not b.py
