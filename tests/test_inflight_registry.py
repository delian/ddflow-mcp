"""In-flight run registry (SEG-inflight-registry): an identical request for a gate run that is
already running waits for it and takes its result; one process runs, and a failure is shown to
every waiter. Falsifiers: a different key runs twice, a dead owner never blocks a request."""

from __future__ import annotations

import json
import multiprocessing as mp
import os
import signal
import threading
import time
from pathlib import Path

import pytest

from ddflow.config import Config
from ddflow.services import inflight as INF


@pytest.fixture
def repo(tmp_path):
    import subprocess

    r = tmp_path / "proj"
    r.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(r)], check=True)
    return r


KEY = "a" * 64
OTHER = "b" * 64


def cfg(**over):
    c = Config()
    c.inflight.poll_s = 0.02
    c.inflight.wait_s = 20
    for k, v in over.items():
        setattr(c.inflight, k, v)
    return c


def _worker(repo: str, key: str, hold_s: float, outcome: str, q, release=None, ready=None) -> None:
    """One lane asking for ``key``: records whether it ran, or shared."""
    told = []

    def tick() -> None:  # "I am waiting on the running one": once per lane
        if ready is not None and not told:
            told.append(1)
            ready.release()

    with INF.enter(Path(repo), key, cfg(), who=f"lane-{os.getpid()}", on_tick=tick) as t:
        if t.shared is not None:
            q.put(("shared", t.shared["outcome"], t.shared["evidence"].get("n")))
            return
        assert t.owner
        if release is not None:  # stays in flight until the test says the others have asked
            release.wait(30)
        else:
            time.sleep(hold_s)
        t.publish(outcome, {"n": os.getpid(), "exit": 0 if outcome == "passed" else 1})
        q.put(("ran", outcome, os.getpid()))


def _await_in_flight(repo: Path, key: str | None = None, limit_s: float = 20.0) -> None:
    """Block until the registry shows a live owner (of ``key``, or any): no fixed sleeps."""
    end = time.monotonic() + limit_s
    while time.monotonic() < end:
        if any(r["alive"] and key in (None, r["key"]) for r in INF.entries(repo)):
            return
        time.sleep(0.02)
    raise AssertionError("no run came in flight")


def _run_lanes(repo: Path, keys: list[str], outcome: str = "passed"):
    ctx = mp.get_context("fork")
    q = ctx.Queue()
    release = ctx.Event()
    ready = ctx.Semaphore(0)  # one release per later lane that is observed waiting
    procs = []
    for i, k in enumerate(keys):
        p = ctx.Process(
            target=_worker,
            args=(
                str(repo),
                k,
                0.0,
                outcome,
                q,
                release if i == 0 else None,
                None if i == 0 else ready,
            ),
        )
        p.start()
        procs.append(p)
        if i == 0:
            _await_in_flight(repo, k)  # the first is in flight before the next asks
    # Every later lane of the SAME key is seen waiting before the first may finish; a lane of
    # another key never waits, so it does not count.
    for _ in range(sum(1 for k in keys[1:] if k == keys[0])):
        assert ready.acquire(timeout=30)
    release.set()
    for p in procs:
        p.join(30)
    return [q.get(timeout=5) for _ in procs]


def test_two_lanes_same_key_run_once(repo):
    got = _run_lanes(repo, [KEY, KEY])
    kinds = sorted(g[0] for g in got)
    assert kinds == ["ran", "shared"]
    ran = next(g for g in got if g[0] == "ran")
    shared = next(g for g in got if g[0] == "shared")
    assert shared[1] == "passed" and shared[2] == ran[2]  # the owner's evidence, not its own run


def test_different_key_runs_twice(repo):
    got = _run_lanes(repo, [KEY, OTHER])
    assert [g[0] for g in got].count("ran") == 2


def test_three_waiters_all_share_one_run(repo):
    got = _run_lanes(repo, [KEY, KEY, KEY])
    assert sorted(g[0] for g in got) == ["ran", "shared", "shared"]


def test_a_failed_result_is_reported_to_every_waiter(repo):
    got = _run_lanes(repo, [KEY, KEY, KEY], outcome="failed")
    assert {g[1] for g in got} == {"failed"}
    assert sorted(g[0] for g in got) == ["ran", "shared", "shared"]


def _dead_owner(repo: str, key: str, ready) -> None:
    t = INF.enter(Path(repo), key, cfg(), who="doomed")
    t.__enter__()
    ready.set()
    time.sleep(60)


def test_a_killed_owner_is_taken_over_by_the_waiter(repo):
    ctx = mp.get_context("fork")
    ready = ctx.Event()
    p = ctx.Process(target=_dead_owner, args=(str(repo), KEY, ready))
    p.start()
    assert ready.wait(10)
    threading_kill = threading.Timer(0.6, lambda: os.kill(p.pid, signal.SIGKILL))
    threading_kill.start()
    with INF.enter(repo, KEY, cfg(), who="waiter") as t:
        assert t.owner and t.shared is None  # no result was published: it runs the gate itself
        t.publish("passed", {})
    p.join(5)


def test_a_dead_pid_in_the_registry_does_not_block(repo):
    d = INF.registry_dir(repo)
    d.mkdir(parents=True)
    row = {"key": KEY, "pid": 2147480000, "token": "t", "started": 1.0, "who": "ghost"}
    (d / f"{KEY}.json").write_text(json.dumps(row))
    start = time.monotonic()
    with INF.enter(repo, KEY, cfg(), who="w") as t:
        assert t.owner
        t.publish("passed", {})
    assert time.monotonic() - start < 2


def test_a_stale_result_of_an_earlier_run_is_never_shared(repo):
    with INF.enter(repo, KEY, cfg(), who="first") as t:
        t.publish("failed", {"exit": 1, "n": 1})
    with INF.enter(repo, KEY, cfg(), who="second") as t:  # nothing running: it runs
        assert t.owner and t.shared is None
        t.publish("passed", {})


def test_the_wait_is_bounded_and_says_who_holds_it(repo):
    with INF.enter(repo, KEY, cfg(), who="holder-agent") as owner:
        assert owner.owner
        start = time.monotonic()
        with INF.enter(repo, KEY, cfg(wait_s=1), who="w") as w:
            assert w.state == "timeout" and not w.owner and w.shared is None
            assert "holder-agent" in w.holder_note
        assert 0.9 < time.monotonic() - start < 5


def test_an_unavailable_outcome_is_never_shared_and_the_next_request_runs(repo):
    with INF.enter(repo, KEY, cfg(), who="a") as t:
        t.publish("unavailable", {"reason": "timed out"})  # not a result
    assert not any(INF.registry_dir(repo).glob("*.result.json"))
    with INF.enter(repo, KEY, cfg(), who="b") as t:
        assert t.owner and t.shared is None


def test_a_waiter_does_not_sleep_past_its_own_wait(repo):
    with INF.enter(repo, KEY, cfg(), who="o"):
        start = time.monotonic()
        with INF.enter(repo, KEY, cfg(wait_s=1, poll_s=30.0), who="w") as w:
            assert w.state == "timeout"
        assert time.monotonic() - start < 5


def test_a_shared_waiter_does_not_hold_the_key_while_its_caller_works(repo):
    ctx = mp.get_context("fork")
    q = ctx.Queue()
    release = ctx.Event()
    p = ctx.Process(target=_worker, args=(str(repo), KEY, 0.0, "passed", q, release))
    p.start()
    _await_in_flight(repo, KEY)
    # the owner ends once w1 is seen waiting for it (its first look)
    with INF.enter(repo, KEY, cfg(), who="w1", on_tick=release.set) as first:
        assert first.state == "shared"
        # w1's caller is still inside its block: the key must be free, not "still running"
        start = time.monotonic()
        with INF.enter(repo, KEY, cfg(wait_s=5), who="w2") as second:
            assert second.state != "timeout"
        assert time.monotonic() - start < 2  # never a wait behind a finished run
    p.join(10)


def test_disabled_registry_runs_every_request(repo):
    c = cfg(enabled=False)
    with INF.enter(repo, KEY, c, who="a") as a, INF.enter(repo, KEY, c, who="b") as b:
        assert a.owner and b.owner and a.state == b.state == "off"


def test_no_key_means_no_sharing(repo):
    with INF.enter(repo, None, cfg(), who="a") as t:
        assert t.owner and t.state == "off"


def test_worktrees_of_one_project_share_the_registry_dir(repo, tmp_path):
    import subprocess

    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "f").write_text("x")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}  # fmt: skip
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, env=env)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "i"], check=True, env=env)
    wt = tmp_path / "wt"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-q", str(wt), "-b", "w"], check=True
    )
    assert INF.registry_dir(wt) == INF.registry_dir(repo)
    assert ".ddflow/local/inflight" in str(INF.registry_dir(repo))


def _age(*paths: Path) -> None:
    past = time.time() - 10
    for p in paths:
        os.utime(p, (past, past))


def test_prune_removes_dead_entries_past_stale_s_and_keeps_live_ones(repo):
    d = INF.registry_dir(repo)
    d.mkdir(parents=True)
    dead = [d / f"{OTHER}.json", d / f"{OTHER}.result.json", d / f"{OTHER}.lock"]
    for p in dead:
        p.write_text("{}")
    _age(*dead)
    with INF.enter(repo, KEY, cfg(), who="live") as t:  # a live owner with old-looking files
        live = [d / f"{KEY}.json", d / f"{KEY}.lock"]
        t.publish("passed", {})
        live.append(d / f"{KEY}.result.json")
        _age(*live)
        INF.prune(repo, cfg(stale_s=1))
        assert all(p.exists() for p in live)  # the held lock protects the whole key
        assert not any(p.exists() for p in dead)


def test_entries_lists_live_and_stale(repo):
    with INF.enter(repo, KEY, cfg(), who="me") as t:
        rows = INF.entries(repo)
        assert [r["key"] for r in rows] == [KEY] and rows[0]["alive"] is True
        t.publish("passed", {})


@pytest.mark.parametrize("bad", ["", "../x", "a/b"])
def test_a_key_that_is_not_a_digest_is_refused(repo, bad):
    with INF.enter(repo, bad, cfg(), who="a") as t:
        assert t.state == "off"


def test_a_waiter_ticks_while_it_waits(repo):
    ticks = []
    with INF.enter(repo, KEY, cfg(), who="o"):
        with INF.enter(repo, KEY, cfg(wait_s=1), who="w", on_tick=lambda: ticks.append(1)):
            pass
    assert len(ticks) >= 3


def _runner_repo(tmp_path):
    from tests.test_result_cache import project

    return project(tmp_path)


def _two_gate_runs(tmp_path, command, monkeypatch):
    import threading

    from ddflow.services.gates import runner as GR
    from ddflow.services.gates.defs import GateDef

    repo = _runner_repo(tmp_path)
    monkeypatch.setattr(GR, "_runs_whole_suite", lambda g: False)
    c = Config()
    c.resultcache.probe_commands = []
    c.inflight.poll_s = 0.05
    gdef = GateDef(id="unit_tests", title="ut", command=command)
    out = []
    ts = [
        threading.Thread(target=lambda: out.append(GR.run_command_gate(gdef, repo, cfg=c)))
        for _ in range(2)
    ]
    ts[0].start()
    _await_in_flight(repo)  # the first is in flight
    ts[1].start()
    for t in ts:
        t.join(60)
    return out


def test_the_gate_runner_shares_a_running_identical_request(tmp_path, monkeypatch):
    out = _two_gate_runs(tmp_path, f"echo ran >> '{tmp_path}/n.txt'; sleep 2", monkeypatch)
    assert [o[0] for o in out] == ["passed", "passed"]
    assert (tmp_path / "n.txt").read_text().count("ran") == 1
    assert sum(1 for o in out if o[1].get("shared")) == 1


def test_the_gate_runner_reports_a_shared_failure_as_failed(tmp_path, monkeypatch):
    out = _two_gate_runs(tmp_path, f"echo ran >> '{tmp_path}/n.txt'; sleep 2; exit 1", monkeypatch)
    assert [o[0] for o in out] == ["failed", "failed"]
    assert (tmp_path / "n.txt").read_text().count("ran") == 1
    assert sum(1 for o in out if o[1].get("shared")) == 1


def test_prune_removes_a_stale_row_whose_lock_file_is_gone(repo):
    d = INF.registry_dir(repo)
    d.mkdir(parents=True)
    old = [d / f"{OTHER}.json", d / f"{OTHER}.result.json"]
    for p in old:
        p.write_text("{}")
    _age(*old)
    INF.prune(repo, cfg(stale_s=1))
    assert not any(p.exists() for p in old)
