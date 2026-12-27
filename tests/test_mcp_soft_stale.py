"""B183a60f80a: a worker whose source changed after it started must not keep serving old code.

Fixture worker (tests/fixtures/mcp_shim/fake_worker.py), a temp package standing in for the
ddflow source and a temp project; no model, never the operator's server. The shim compares the
source it started the worker on with the source now (at most every `stale_check_every_s`),
swaps the worker before forwarding a call, and when it cannot swaps nothing and answers a
structured `worker_stale` error instead of running the call on old code.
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

from ddflow.api import upgrade_live
from ddflow.mcpshim import shim as SH
from ddflow.mcpshim import stale as ST

ROOT = Path(__file__).resolve().parents[1]
FAKE = str(ROOT / "tests" / "fixtures" / "mcp_shim" / "fake_worker.py")
FAST = {"hello_timeout_s": 1.5, "drain_timeout_s": 3.0, "stale_check_every_s": 0}


class Conn:
    def __init__(self, tmp_path, limits=None, mode=""):
        repo, self.src = tmp_path / "proj", tmp_path / "pkg"
        repo.mkdir(exist_ok=True)
        (self.src / "sub").mkdir(parents=True, exist_ok=True)
        self.mod = self.src / "sub" / "mod.py"
        self.mod.write_text("X = 1\n")
        self.wenv = {**os.environ, "FAKE_MODE": mode}
        self.shim = SH.Shim(
            repo,
            [sys.executable, FAKE],
            limits={**FAST, **(limits or {})},
            env=self.wenv,
            src_root=self.src,
        )
        in_r, in_w = os.pipe()
        out_r, out_w = os.pipe()
        self.stdin = os.fdopen(in_w, "w", encoding="utf-8")
        self.stdout = os.fdopen(out_r, "r", encoding="utf-8")
        self.replies: queue.Queue = queue.Queue()

        def serve():
            reader = os.fdopen(in_r, "r", encoding="utf-8")
            writer = os.fdopen(out_w, "w", encoding="utf-8")
            try:
                self.shim.run(reader, writer)
            finally:
                writer.close()

        self.t = threading.Thread(target=serve, daemon=True)
        self.t.start()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        for line in self.stdout:
            self.replies.put(json.loads(line))
        self.replies.put(None)

    def call(self, method="tools/call", id=1):
        self.stdin.write(json.dumps({"jsonrpc": "2.0", "id": id, "method": method}) + "\n")
        self.stdin.flush()
        item = self.replies.get(timeout=20)
        assert item is not None
        return item

    def pid(self, id=1):
        r = self.call("tools/call", id)
        assert "result" in r, r
        return r["result"]["pid"]

    def edit(self, text="X = 2\n"):
        self.mod.write_text(text)
        st = self.mod.stat()
        os.utime(self.mod, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))

    def close(self):
        try:
            self.stdin.close()
        except OSError:
            pass
        self.t.join(15)


@pytest.fixture
def conn(tmp_path):
    made = []

    def make(**kw):
        c = Conn(tmp_path, **kw)
        made.append(c)
        return c

    yield make
    for c in made:
        c.close()


def test_a_worker_whose_source_changed_after_start_is_replaced_before_the_call_runs(conn):
    c = conn()
    first = c.pid(1)
    assert c.pid(2) == first, "an unchanged source keeps the worker"
    c.edit()
    second = c.pid(3)
    assert second != first, "the call ran on the old worker: stale code was served"
    assert c.pid(4) == second, "the new worker started on the new source: no swap again"


def test_a_new_file_or_a_removed_file_is_a_change_too(conn):
    c = conn()
    first = c.pid(1)
    (c.src / "new.py").write_text("Y = 1\n")
    second = c.pid(2)
    assert second != first
    c.mod.unlink()
    assert c.pid(3) != second


def test_a_failed_swap_answers_worker_stale_and_does_not_run_the_call(conn):
    c = conn()
    first = c.pid(1)
    c.edit()
    c.shim.env = {**c.wenv, "FAKE_MODE": "silent"}  # the new worker cannot come up
    reply = c.call("tools/call", 2)
    err = reply["error"]["data"]["ddflow"]
    assert err["code"] == "worker_stale" and err["retry"] is True
    assert "result" not in reply
    c.shim.env = c.wenv  # the code is fixed: the next look swaps
    assert c.pid(3) != first


def test_any_forwarded_request_gets_the_fresh_worker_not_just_tool_calls(conn):
    c = conn()
    first = c.pid(1)
    c.edit()
    assert c.call("resources/list", 2)["result"]["pid"] != first


def test_the_switch_is_off_with_stale_swap_zero(conn):
    c = conn(limits={"stale_swap": 0})
    first = c.pid(1)
    c.edit()
    assert c.pid(2) == first


def test_the_look_is_throttled(conn):
    c = conn(limits={"stale_check_every_s": 3600})
    first = c.pid(1)
    c.edit()
    assert c.pid(2) == first, "inside the interval the source is not scanned again"


def test_scan_is_bounded_and_skips_pycache(tmp_path):
    from ddflow.mcpshim import stale as ST

    (tmp_path / "__pycache__").mkdir()
    (tmp_path / "__pycache__" / "a.py").write_text("")
    for i in range(10):
        (tmp_path / f"m{i}.py").write_text("")
    assert "__pycache__/a.py" not in ST.scan(tmp_path)
    assert len(ST.scan(tmp_path, limit=3)) == 3
    assert ST.scan(tmp_path / "missing") == {}


def test_the_stamp_names_the_source_and_changes_with_it(tmp_path):
    from ddflow.mcpshim import stale as ST

    (tmp_path / "a.py").write_text("1")
    a = ST.stamp(ST.scan(tmp_path))
    (tmp_path / "a.py").write_text("22")
    assert ST.stamp(ST.scan(tmp_path)) != a and len(a) == 12


def _registered_stamp(c):
    return json.loads(
        (c.shim.repo / ".ddflow/local/mcp-servers" / f"{os.getpid()}.json").read_text()
    )


def test_the_registry_names_the_source_of_the_current_worker_only(conn):
    from ddflow.mcpshim import stale as ST

    c = conn(limits={"stale_swap": 0})
    c.pid(1)
    assert _registered_stamp(c)["stamp"] == ST.stamp(ST.scan(c.src)), "recorded even with swap off"
    c2 = conn()
    c2.pid(1)
    before = _registered_stamp(c2)["stamp"]
    c2.edit()
    c2.shim.env = {**c2.wenv, "FAKE_MODE": "silent"}
    assert c2.call("tools/call", 2)["error"]["data"]["ddflow"]["code"] == "worker_stale"
    assert _registered_stamp(c2)["stamp"] == before
    assert _registered_stamp(c2)["stamp"] == before, "a worker that never became current is not it"


def test_a_notification_is_not_swallowed_by_a_stale_refusal(conn, tmp_path, monkeypatch):
    log = tmp_path / "fake.log"
    monkeypatch.setenv("FAKE_LOG", str(log))
    c = conn()
    c.pid(1)
    c.edit()
    c.shim.env = {**c.wenv, "FAKE_MODE": "silent"}  # a swap would fail: requests are refused
    c.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/progress"}) + "\n")
    c.stdin.flush()
    end = time.monotonic() + 15
    while "req notifications/progress" not in log.read_text() and time.monotonic() < end:
        time.sleep(0.05)
    assert "req notifications/progress" in log.read_text(), "the old worker never got it"
    assert log.read_text().count("start") == 1, "no new worker was started for a notification"


# ---- B0215ea656a: the limits of the first detector ----------------------------------------------


def test_a_rewrite_that_keeps_size_and_mtime_is_a_change(conn):
    c = conn()
    first = c.pid(1)
    st = c.mod.stat()
    c.mod.write_text("X = 7\n")
    os.utime(c.mod, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert (c.mod.stat().st_mtime_ns, c.mod.stat().st_size) == (st.st_mtime_ns, st.st_size)
    assert c.pid(2) != first, "the rewrite was invisible: old code served the call"


def test_a_touched_file_with_the_same_content_keeps_the_worker(conn):
    c = conn()
    first = c.pid(1)
    c.edit("X = 1\n")  # a checkout there and back: a new mtime, the same code
    assert c.pid(2) == first


def test_an_unchanged_tree_is_looked_at_without_listing_its_directories(tmp_path, monkeypatch):
    from ddflow.mcpshim import stale as ST

    for d in ("a", "b/c"):
        (tmp_path / d).mkdir(parents=True)
        (tmp_path / d / "m.py").write_text("1")
    for d in ("a", "b/c", "b", "."):  # settled: a directory written just now is listed again
        os.utime(tmp_path / d, ns=(10**18, 10**18))
    src = ST.Source(tmp_path)
    listed = []
    real = os.scandir
    monkeypatch.setattr(ST.os, "scandir", lambda p: (listed.append(p), real(p))[1])
    assert src.changed() == [] and listed == []
    (tmp_path / "b/c/new.py").write_text("1")
    assert src.changed() == ["b/c/new.py"]
    (tmp_path / "a/m.py").write_text("2")
    assert "a/m.py" in src.changed()


def test_two_writes_in_one_clock_tick_are_told_apart(tmp_path, monkeypatch):
    """B38ad4b6cbd: a second write of the same size within a tick of the filesystem's clock leaves
    size, mtime and ctime as they were. A stat that young is not trusted: the content is read."""
    from ddflow.mcpshim import stale as ST

    (tmp_path / "m.py").write_text("1")
    tick = (time.time_ns(), 1, time.time_ns())
    monkeypatch.setattr(ST, "_seen", lambda _path: tick)
    src = ST.Source(tmp_path)
    assert src.changed() == []
    (tmp_path / "m.py").write_text("2")
    assert src.changed() == ["m.py"]


def test_a_settled_file_is_not_read_again(tmp_path, monkeypatch):
    from ddflow.mcpshim import stale as ST

    (tmp_path / "m.py").write_text("1")
    old = time.time_ns() - 2 * ST.SETTLE_NS
    monkeypatch.setattr(ST, "_seen", lambda _path: (old, 1, old))
    src, read = ST.Source(tmp_path), []
    real = ST._content
    monkeypatch.setattr(ST, "_content", lambda path: (read.append(path), real(path))[1])
    assert src.changed() == [] and read == []


def test_an_added_file_stays_a_change_on_every_later_look(tmp_path):
    """Its directory is settled after the first look: the listing must not be forgotten, or a
    worker that could not be replaced would serve the call on old code the second time."""
    from ddflow.mcpshim import stale as ST

    (tmp_path / "m.py").write_text("1")
    os.utime(tmp_path, ns=(10**18, 10**18))
    src = ST.Source(tmp_path)
    (tmp_path / "new.py").write_text("1")
    os.utime(tmp_path, ns=(10**18 + 1, 10**18 + 1))
    assert [src.changed() for _ in range(3)] == [["new.py"]] * 3
    (tmp_path / "new.py").unlink()
    assert src.changed() == [], "gone again: the code is what the worker started on"


def test_a_file_added_to_a_directory_written_a_moment_ago_is_seen(tmp_path):
    """Two writes in one clock tick leave a directory's mtime alone: it is not trusted yet."""
    from ddflow.mcpshim import stale as ST

    (tmp_path / "m.py").write_text("1")
    src = ST.Source(tmp_path)
    st = tmp_path.stat()
    (tmp_path / "new.py").write_text("1")
    os.utime(tmp_path, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert src.changed() == ["new.py"]


def _shim_code(c, text):
    own = c.src / "mcpshim"
    own.mkdir(exist_ok=True)
    (own / "shim.py").write_text(text)


def _soon(look, want):
    """What `look` says once it is `want`, or at last: the shim writes its record just after the
    new worker became current, so an answer of that worker may be a moment ahead of it."""
    end = time.monotonic() + 10
    while (got := look()) != want and time.monotonic() < end:
        time.sleep(0.02)
    return got


def _classes(c):
    rows = upgrade_live.servers(c.shim.repo)
    assert [r["pid"] for r in rows] == [os.getpid()]
    return [r["class"] for r in rows]


def test_a_change_to_the_shims_own_code_stays_flagged_after_the_worker_was_swapped(
    conn, tmp_path, capfd
):
    (tmp_path / "pkg" / "mcpshim").mkdir(parents=True)
    (tmp_path / "pkg" / "mcpshim" / "shim.py").write_text("S = 1\n")
    c = conn()
    first = c.pid(1)
    assert _classes(c) == ["current"]
    _shim_code(c, "S = 22\n")
    second = c.pid(2)
    assert second != first, "the worker is swapped as for any change"
    [rec] = ST.records(c.shim.repo)
    assert _soon(lambda: ST.records(c.shim.repo)[0]["stamp"], ST.stamp(ST.scan(rec["src_root"])))
    assert _classes(c) == ["hard"], "the worker is current, the shim is not"
    c.edit()
    c.pid(3)
    assert _classes(c) == ["hard"], "still true after another swap"
    assert capfd.readouterr().err.count("the shim's own code changed") == 1, "said once"
    _shim_code(c, "S = 1\n")  # reverted: the running shim is the code on disk again
    c.pid(4)
    assert _soon(lambda: _classes(c), ["current"]) == ["current"]


def test_a_change_outside_the_shim_does_not_flag_the_shim(conn):
    c = conn()
    c.pid(1)
    c.edit()
    c.pid(2)
    assert _soon(lambda: _classes(c), ["current"]) == ["current"]


def test_the_real_shim_watches_the_files_it_runs():
    from ddflow.mcpshim import stale as ST

    own = ST.own_scan(ST.package_root())
    assert "mcpshim/shim.py" in own and "__init__.py" in own
    assert all(k == "__init__.py" or k.startswith("mcpshim") for k in own)
