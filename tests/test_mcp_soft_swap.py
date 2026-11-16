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
    def __init__(self, tmp_path, mode="", *, limits=None, env=None):
        repo = tmp_path / "proj"
        repo.mkdir(exist_ok=True)
        wenv = {**os.environ, "FAKE_MODE": mode, **(env or {})}
        self.shim = SH.Shim(
            repo, [sys.executable, FAKE], limits={**FAST, **(limits or {})}, env=wenv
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


def in_flight(c, n: int = 1):
    return lambda: len(c.shim.pending) >= n


def test_a_call_in_flight_finishes_on_the_old_worker_and_the_next_goes_to_the_new(conn):
    c = conn("slow:x/slow", env={"FAKE_SLOW_S": "1.0"})
    old_pid = c.pid(1)
    c.rpc("x/slow", 2)
    until(in_flight(c))
    out: dict = {}
    old = c.shim.worker
    t = threading.Thread(target=lambda: out.update(SW.hot_swap(c.shim)))
    t.start()
    until(lambda: c.shim.worker is not old)  # the new worker is current; the slow call drains
    new_pid = c.pid(3)  # a call made during the drain is served by the new worker
    assert new_pid != old_pid
    slow = c.recv()
    assert slow["id"] == 2 and slow["result"]["pid"] == old_pid, "the in-flight call is answered"
    t.join(15)
    assert out["ok"] is True and out["swapped"] is True and out["killed"] is False
    assert out["old_pid"] == old_pid and out["new_pid"] == new_pid
    assert wait_dead(old_pid), "the old worker exits once drained"
    assert c.pid(4) == new_pid


def test_a_new_worker_that_fails_leaves_the_old_one_serving(conn):
    c = conn()
    old_pid = c.pid(1)
    bad = SW.hot_swap(c.shim, env={**c.wenv, "FAKE_MODE": "silent"})
    assert bad["ok"] is False and bad["kept_old"] is True and bad["code"] == "new_worker_not_ready"
    assert c.pid(2) == old_pid
    proto = SW.hot_swap(c.shim, env={**c.wenv, "FAKE_MODE": "proto99"})
    assert proto["ok"] is False and proto["code"] == "incompatible_worker_proto"
    assert c.pid(3) == old_pid and c.shim.fatal is None, "a refused swap is not a hard failure"


def test_a_worker_that_will_not_drain_is_killed_and_its_calls_answered_with_worker_lost(conn):
    c = conn("slow:x/slow", env={"FAKE_SLOW_S": "30"}, limits={"drain_timeout_s": 0.5})
    old_pid = c.pid(1)
    c.rpc("x/slow", 2)
    until(in_flight(c))
    res = SW.hot_swap(c.shim)
    assert res["ok"] is True and res["killed"] is True
    r = c.recv()
    assert r["id"] == 2 and r["error"]["data"]["ddflow"]["code"] == "worker_lost"
    assert wait_dead(old_pid)
    assert c.pid(3) != old_pid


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
