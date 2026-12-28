"""SU-drain: hot-swap a shim's worker under a live connection.

Fixture workers (tests/fixtures/mcp_shim/fake_worker.py) and temp projects only. The sequence:
the new worker starts and says hello, the shim stops routing to the old one, waits (bounded)
for its calls in flight, then lets it go; a new worker that fails leaves the old one serving.
"""

from __future__ import annotations

import json
import os
import queue
import sys
import threading
import time
from pathlib import Path

import pytest

from ddflow.mcpshim import shim as SH
from ddflow.mcpshim import swap as SW

ROOT = Path(__file__).resolve().parents[1]
FAKE = str(ROOT / "tests" / "fixtures" / "mcp_shim" / "fake_worker.py")
SWAP_FILE = ROOT / "ddflow" / "mcpshim" / "swap.py"
FAST = {"restart_max": 2, "restart_window_s": 60.0, "hello_timeout_s": 3.0, "drain_timeout_s": 3.0}


class Conn:
    def __init__(self, tmp_path, mode="", *, limits=None, env=None, src=None):
        repo = tmp_path / "proj"
        repo.mkdir(exist_ok=True)
        wenv = {**os.environ, "FAKE_MODE": mode, **(env or {})}
        self.shim = SH.Shim(
            repo,
            [sys.executable, FAKE],
            limits={**FAST, **(limits or {})},
            env=wenv,
            src_root=src,
        )
        self.wenv = wenv
        in_r, in_w = os.pipe()
        out_r, out_w = os.pipe()
        self.stdin = os.fdopen(in_w, "w", encoding="utf-8")
        self.stdout = os.fdopen(out_r, "r", encoding="utf-8")
        self.replies: queue.Queue = queue.Queue()
        self.code: list[int] = []

        def serve():
            reader = os.fdopen(in_r, "r", encoding="utf-8")
            writer = os.fdopen(out_w, "w", encoding="utf-8")
            try:
                self.code.append(self.shim.run(reader, writer))
            finally:
                writer.close()

        self.t = threading.Thread(target=serve, daemon=True)
        self.t.start()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        for line in self.stdout:
            self.replies.put(json.loads(line))
        self.replies.put(None)

    def rpc(self, method, id=1):
        self.stdin.write(json.dumps({"jsonrpc": "2.0", "id": id, "method": method}) + "\n")
        self.stdin.flush()

    def recv(self, timeout=15):
        item = self.replies.get(timeout=timeout)
        assert item is not None, "the shim closed the connection"
        return item

    def call(self, method, id=1):
        self.rpc(method, id)
        return self.recv()

    def pid(self, id=1):
        return self.call("x/y", id)["result"]["pid"]

    def close(self):
        try:
            self.stdin.close()
        except OSError:
            pass
        self.t.join(15)


@pytest.fixture
def conn(tmp_path):
    made = []

    def make(mode="", **kw):
        c = Conn(tmp_path, mode, **kw)
        made.append(c)
        return c

    yield make
    for c in made:
        if c.t.is_alive():
            c.close()


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def wait_dead(pid: int, secs: float = 10) -> bool:
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if not alive(pid):
            return True
        time.sleep(0.05)
    return False


def until(pred, secs: float = 15) -> None:
    """Wait for a fact rather than a duration: a loaded host stretches every sleep."""
    end = time.monotonic() + secs
    while time.monotonic() < end and not pred():
        time.sleep(0.02)
    assert pred(), "the awaited state never came"


def test_a_new_worker_that_fails_leaves_the_old_one_serving(conn):
    c = conn()
    old_pid = c.pid(1)
    bad = SW.hot_swap(c.shim, env={**c.wenv, "FAKE_MODE": "silent"})
    assert bad["ok"] is False and bad["kept_old"] is True and bad["code"] == "new_worker_not_ready"
    assert c.pid(2) == old_pid
    proto = SW.hot_swap(c.shim, env={**c.wenv, "FAKE_MODE": "proto99"})
    assert proto["ok"] is False and proto["code"] == "incompatible_worker_proto"
    assert c.pid(3) == old_pid and c.shim.fatal is None, "a refused swap is not a hard failure"


class Held:
    """A connection whose `x/hold` calls run until `release()`, on a source tree the test edits."""

    def __init__(self, conn, tmp_path, **limits):
        self.src, self.gate, self.n = tmp_path / "pkg", tmp_path / "release", 0
        self.src.mkdir()
        self.edit()
        lim = {"drain_timeout_s": 0.3, "stale_check_every_s": 0, **limits}
        self.c = conn("hold:x/hold", env={"FAKE_HOLD": str(self.gate)}, limits=lim, src=self.src)

    def edit(self):
        self.n += 1
        (self.src / f"m{self.n}.py").write_text("X = 1\n")

    def hold(self, id):
        """Start a call that will not end by itself; the worker now serving it."""
        self.c.rpc("x/hold", id)
        until(lambda: any(e[0] == id for e in list(self.c.shim.pending.values())))
        return self.c.shim.worker

    def release(self):
        self.gate.write_text("")


def test_a_call_in_flight_finishes_on_the_old_worker_and_the_next_goes_to_the_new(conn, tmp_path):
    """The call ends when the test says so: one of a fixed length was over before a busy host had
    started the new worker (B416516c416)."""
    h = Held(conn, tmp_path, drain_timeout_s=30.0, hello_timeout_s=30.0)
    c = h.c
    old_pid = c.pid(1)
    old = h.hold(2)
    out: dict = {}
    t = threading.Thread(target=lambda: out.update(SW.hot_swap(c.shim)))
    t.start()
    until(lambda: c.shim.worker is not old, 30)  # the new worker is current; the held call drains
    new_pid = c.pid(3)  # a call made during the drain is served by the new worker
    assert new_pid != old_pid
    h.release()
    held = c.recv()
    assert held["id"] == 2 and held["result"]["pid"] == old_pid, "the in-flight call is answered"
    t.join(30)
    assert out["ok"] is True and out["swapped"] is True and out["killed"] is False
    assert out["old_pid"] == old_pid and out["new_pid"] == new_pid
    assert wait_dead(old_pid), "the old worker exits once drained"
    assert c.pid(4) == new_pid


def test_a_call_past_the_drain_time_survives_two_source_changes_and_returns_its_result(
    conn, tmp_path
):
    h = Held(conn, tmp_path)
    first = h.c.pid(1)
    old = h.hold(2)
    pids = [first]
    for id in (3, 4):  # two changes land while the call runs; the next call swaps each time
        h.edit()
        pids.append(h.c.pid(id))
        time.sleep(0.8)  # well past drain_timeout_s (0.3): this duration is what is under test
        assert not old.dead, "the worker was stopped while it still served a call"
    assert len(set(pids)) == 3, "each change got its own worker, none was refused"
    h.release()
    r = h.c.recv()
    assert r["id"] == 2 and r["result"]["pid"] == first, r
    assert wait_dead(first), "the retired worker exits once its last call is answered"
    until(lambda: not h.c.shim.retiring)


def test_a_change_during_the_drain_wait_is_not_blocked_by_it(conn, tmp_path):
    h = Held(conn, tmp_path, drain_timeout_s=30.0, hello_timeout_s=30.0)
    first = h.c.pid(1)
    h.hold(2)
    h.edit()
    second = h.c.pid(3)
    h.edit()
    t0 = time.monotonic()
    third = h.c.pid(4)
    assert len({first, second, third}) == 3
    assert time.monotonic() - t0 < 25, "the second swap waited for the first one's drain"
    h.release()
    assert h.c.recv()["result"]["pid"] == first


def test_retiring_workers_are_capped_and_the_current_one_keeps_serving(conn, tmp_path):
    h = Held(conn, tmp_path, retiring_max=1)
    first = h.c.pid(1)
    h.hold(2)
    h.edit()
    second = h.c.pid(3)
    h.hold(4)  # now the current worker is busy as well, and the one retiring slot is taken
    h.edit()
    assert h.c.pid(5) == second, "no third worker, no refusal and no call lost at the cap"
    assert [w.proc.pid for w in h.c.shim.retiring] == [first]
    h.release()
    assert {h.c.recv()["id"], h.c.recv()["id"]} == {2, 4}
    until(lambda: not h.c.shim.retiring)
    assert h.c.pid(6) not in (first, second), "the swap put off at the cap happens afterwards"


def test_an_idle_current_worker_is_replaced_even_at_the_cap(conn, tmp_path):
    h = Held(conn, tmp_path, retiring_max=1)
    h.hold(1)
    h.edit()
    second = h.c.pid(2)
    h.edit()
    assert h.c.pid(3) != second, "an idle worker holds no slot: it exits at once"
    h.release()
    assert "result" in h.c.recv()


def test_a_call_that_never_ends_is_ended_at_the_retiring_age_limit(conn, tmp_path):
    h = Held(conn, tmp_path, retire_max_s=1.0)
    first = h.c.pid(1)
    h.hold(2)
    res = SW.hot_swap(h.c.shim)
    assert res["ok"] is True and res["retiring"] is True
    assert res["killed"] is False and res["drained"] is False
    r = h.c.recv()
    assert r["id"] == 2 and r["error"]["data"]["ddflow"]["code"] == "worker_lost"
    assert wait_dead(first)


def test_a_worker_that_serves_nothing_and_does_not_exit_is_killed_at_the_drain_time(conn):
    c = conn("deaf", limits={"drain_timeout_s": 0.3})
    assert SW.hot_swap(c.shim)["ok"] is True
    old = c.shim.worker.proc.pid
    res = SW.hot_swap(c.shim)
    assert res["killed"] is True and res["retiring"] is False
    assert wait_dead(old)


def test_a_disconnect_ends_the_retiring_workers_too(conn, tmp_path):
    h = Held(conn, tmp_path)
    first = h.c.pid(1)
    h.hold(2)
    h.edit()
    second = h.c.pid(3)
    h.c.close()
    assert not h.c.t.is_alive()
    assert wait_dead(first) and wait_dead(second)


def test_a_swap_with_no_worker_running_just_starts_one(conn):
    c = conn()
    res = SW.hot_swap(c.shim)
    assert res["ok"] is True and res["old_pid"] is None
    assert c.pid(1) == res["new_pid"]


def test_the_digest_change_is_reported(conn):
    c = conn()
    c.pid(1)
    res = SW.hot_swap(c.shim, env={**c.wenv, "FAKE_DIGEST": "e" * 64})
    assert res["ok"] and res["digest_changed"] is True
    assert res["old_digest"] == "d" * 64 and res["new_digest"] == "e" * 64


def test_a_second_swap_is_refused_while_one_is_marked_running(conn):
    c = conn()
    old_pid = c.pid(1)
    vars(c.shim)["swapping"] = True  # what a running swap holds; no timing involved
    second = SW.hot_swap(c.shim)
    vars(c.shim)["swapping"] = False
    assert second["ok"] is False and second["code"] == "swap_in_progress"
    assert c.pid(2) == old_pid, "the refused swap changed nothing"
    assert SW.hot_swap(c.shim)["ok"] is True, "the flag is only held for the swap's own duration"


def test_a_worker_note_asks_for_a_swap_and_is_not_forwarded_to_the_client(conn):
    c = conn("swap:x/swap")
    old_pid = c.pid(1)
    r = c.call("x/swap", 2)
    assert r["id"] == 2 and "error" not in r
    end = time.monotonic() + 10
    while time.monotonic() < end and c.pid(10) == old_pid:
        time.sleep(0.1)
    assert c.pid(11) != old_pid, "the swap the worker asked for was done"
    assert c.replies.empty(), "the request note never reached the client"


def test_the_swap_lives_in_its_own_module_and_the_shim_keeps_its_budget():
    assert len(SWAP_FILE.read_text().splitlines()) < 200
    assert len((ROOT / "ddflow" / "mcpshim" / "shim.py").read_text().splitlines()) < 400
    text = SWAP_FILE.read_text()
    for banned in ("time.sleep", "time.time(", "print(", "import ddflow", "from .."):
        assert banned not in text, banned


def test_a_swap_request_from_a_worker_that_is_not_current_is_ignored(conn):
    c = conn()
    c.pid(1)
    current = c.shim.worker
    started = []
    real = SW.hot_swap
    SW.hot_swap = lambda *a, **k: started.append(1)  # the thread target is looked up at start
    try:
        stale = object()
        SW.start(c.shim, stale)  # type: ignore[arg-type]
        SW.start(c.shim, current)
        until(lambda: started)
    finally:
        SW.hot_swap = real
    time.sleep(0.2)
    assert started == [1], "only the current worker's request started a swap"
