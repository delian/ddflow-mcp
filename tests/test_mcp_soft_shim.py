"""SU-shim: the stdlib-only stdio shim that holds the client's connection in front of a worker.

Fixture workers (tests/fixtures/mcp_shim/fake_worker.py) and temp projects only: nothing here
talks to a running MCP server or to an operator's session. The shim owns line framing, answers
what the interface snapshot can, forwards the rest to a worker child over `ddflow.mcpshim.proto`
frames, and turns a lost worker into a typed error for the call it was serving, never a dead
connection.
"""

from __future__ import annotations

import ast
import io
import json
import os
import queue
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from ddflow import __version__
from ddflow.mcpshim import shim as SH
from ddflow.mcpshim import snapshot as S

ROOT = Path(__file__).resolve().parents[1]
FAKE = str(ROOT / "tests" / "fixtures" / "mcp_shim" / "fake_worker.py")
SHIM_FILE = ROOT / "ddflow" / "mcpshim" / "shim.py"
FAST = {"restart_max": 2, "restart_window_s": 60.0, "hello_timeout_s": 3.0, "drain_timeout_s": 3.0}


# ---- harness -----------------------------------------------------------------------------------


class Conn:
    """One shim connection over pipes, driven from the test like an MCP client."""

    def __init__(
        self, tmp_path, mode="", *, limits=None, repo=None, env=None, called_from=None, pump=True
    ):
        self.repo = repo or tmp_path / "proj"
        self.repo.mkdir(exist_ok=True)
        self.log = tmp_path / "worker.log"
        wenv = {**os.environ, "FAKE_MODE": mode, "FAKE_LOG": str(self.log), **(env or {})}
        self.shim = SH.Shim(
            self.repo,
            [sys.executable, FAKE],
            limits={**FAST, **(limits or {})},
            env=wenv,
            called_from=called_from or self.repo,
        )
        in_r, in_w = os.pipe()
        out_r, out_w = os.pipe()
        self.stdin = os.fdopen(in_w, "w", encoding="utf-8")
        self.out_r = out_r
        self.stdout = os.fdopen(out_r, "r", encoding="utf-8") if pump else None
        self.replies: queue.Queue = queue.Queue()
        self.code: list[int] = []

        def serve():
            reader = os.fdopen(in_r, "r", encoding="utf-8")
            writer = os.fdopen(out_w, "w", encoding="utf-8")
            try:
                self.code.append(self.shim.run(reader, writer))
            finally:
                try:
                    writer.close()
                except OSError:
                    pass

        self.t = threading.Thread(target=serve, daemon=True)
        self.t.start()
        if pump:
            threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        for line in self.stdout:
            self.replies.put(json.loads(line))
        self.replies.put(None)

    def send(self, obj):
        self.stdin.write((obj if isinstance(obj, str) else json.dumps(obj)) + "\n")
        self.stdin.flush()

    def rpc(self, method, id=1, **params):
        self.send({"jsonrpc": "2.0", "id": id, "method": method, "params": params})

    def recv(self, timeout=15):
        item = self.replies.get(timeout=timeout)
        assert item is not None, "the shim closed the connection"
        return item

    def call(self, method, id=1, **params):
        self.rpc(method, id, **params)
        return self.recv()

    def close(self, timeout=15):
        try:
            self.stdin.close()
        except OSError:
            pass
        self.t.join(timeout)
        assert not self.t.is_alive(), "the shim did not exit at EOF"
        return self.code[0]

    def started(self) -> int:
        return self.log.read_text().count("start") if self.log.exists() else 0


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


def snap(version=__version__, **kw):
    data = {
        "form": S.FORM,
        "version": version,
        "digest": "d" * 64,
        "tier": "lean",
        "client": "tc",
        "protocols": ["2025-11-25", "2025-06-18"],
        "modern_protocols": ["2026-07-28"],
        "capabilities": {"tools": {"listChanged": False}},
        "server_info": {"name": "ddflow", "version": version},
        "instructions": "FROM SNAPSHOT",
        "tools": [{"name": "ddflow_x", "description": "d", "inputSchema": {"type": "object"}}],
        "prompts": [{"name": "p"}],
        "written_at": time.time(),
    }
    data.update(kw)
    return data


def put_snapshot(repo: Path, **kw) -> dict:
    data = snap(**kw)
    p = S.path(repo)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data))
    return data


INIT = {"protocolVersion": "2025-11-25", "clientInfo": {"name": "tc", "version": "1"}}

# ---- the budget: a small stdlib-only module --------------------------------------------------------


def test_the_shim_is_under_400_lines():
    assert len(SHIM_FILE.read_text().splitlines()) < 400


def test_the_shim_imports_the_standard_library_and_its_own_package_only():
    mods = {
        "shim": SHIM_FILE,
        "proto": ROOT / "ddflow/mcpshim/proto.py",
        "snapshot": ROOT / "ddflow/mcpshim/snapshot.py",
        "child": ROOT / "ddflow/mcpshim/child.py",
        "limits": ROOT / "ddflow/mcpshim/limits.py",
        "wire": ROOT / "ddflow/mcpshim/wire.py",
    }
    stdlib = sys.stdlib_module_names
    for name, path in mods.items():
        for n in ast.walk(ast.parse(path.read_text())):
            if isinstance(n, ast.ImportFrom):
                if n.level == 0:
                    assert n.module.split(".")[0] in stdlib, (name, n.module)
                else:  # a sibling of the shim, or the package's own version
                    assert n.level == 1 or (n.level == 2 and n.module is None), (name, n.module)
                    assert all(a.name in ("__version__", None) or n.level == 1 for a in n.names)
            elif isinstance(n, ast.Import):
                assert all(a.name.split(".")[0] in stdlib for a in n.names), (name, n.names)


def test_importing_the_shim_pulls_in_no_ddflow_module_but_its_own_package():
    code = (
        "import sys, ddflow.mcpshim.shim;"
        "print(sorted(m for m in sys.modules if m.startswith('ddflow')))"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT, check=True
    ).stdout
    mods = ast.literal_eval(out.strip())
    assert all(m.split(".")[:2] in (["ddflow"], ["ddflow", "mcpshim"]) for m in mods), mods


# ---- served without a worker ------------------------------------------------------------------------


def test_a_call_after_a_snapshot_handshake_wakes_the_worker_with_the_connection_state(
    tmp_path, conn
):
    c = conn()
    put_snapshot(c.repo)
    c.call("initialize", 1, **INIT)
    r = c.call("tools/call", 2, name="ddflow_x", arguments={})
    assert c.started() == 1
    assert r["id"] == 2 and r["result"]["echo"]["method"] == "tools/call"
    conn_state = r["result"]["conn"]
    assert conn_state["protocol"] == "2025-11-25"
    assert conn_state["client_info"] == INIT["clientInfo"]
    assert conn_state["called_from"] == str(c.repo)
    c.close()


def test_the_age_cap_comes_from_the_snapshot_limits_when_it_has_them(tmp_path, conn):
    c = conn()
    put_snapshot(c.repo, written_at=time.time() - 50, limits={"init_max_age_s": 10})
    assert c.call("initialize", 1, **INIT)["result"]["echo"]["method"] == "initialize"
    c.close()
    c2 = conn()
    put_snapshot(c2.repo, written_at=time.time() - 50, limits={"init_max_age_s": 1000})
    assert c2.call("initialize", 1, **INIT)["result"]["instructions"] == "FROM SNAPSHOT"
    c2.close()


def test_an_older_negotiated_protocol_and_a_modern_request_go_to_the_worker(tmp_path, conn):
    c = conn()
    put_snapshot(c.repo)
    old = {"protocolVersion": "2025-06-18", "clientInfo": INIT["clientInfo"]}
    assert c.call("initialize", 1, **old)["result"]["echo"]["method"] == "initialize"
    r = c.call("tools/list", 2)  # tools built for the newest protocol: not served for this one
    assert r["result"]["echo"]["method"] == "tools/list"
    meta = {"_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28"}}
    assert c.call("server/discover", 3, **meta)["result"]["echo"]["method"] == "server/discover"
    c.close()


def test_the_list_is_forwarded_when_the_handshake_itself_was(tmp_path, conn):
    c = conn()
    r = c.call("initialize", 1, **INIT)
    assert r["result"]["echo"]["method"] == "initialize"
    assert c.call("tools/list", 2)["result"]["echo"]["method"] == "tools/list"
    c.close()


# ---- forwarding --------------------------------------------------------------------------------------


def test_the_clients_ids_come_back_untouched_whatever_their_type(tmp_path, conn):
    c = conn()
    for rid in (1, "1", 0, -5, "a b", 2**40, 1.5):
        r = c.call("x/y", rid)
        assert r["id"] == rid and type(r["id"]) is type(rid)
    c.close()


def test_two_calls_with_the_same_client_id_never_collide(tmp_path, conn):
    c = conn("slow:x/slow", env={"FAKE_SLOW_S": "0.3"})
    c.rpc("x/slow", 7)
    c.rpc("x/fast", 7)
    got = sorted(c.recv()["result"]["echo"]["method"] for _ in range(2))
    assert got == ["x/fast", "x/slow"]
    c.close()


def test_concurrent_calls_are_answered_out_of_order_to_the_right_ids(tmp_path, conn):
    c = conn("slow:x/slow", env={"FAKE_SLOW_S": "0.5"})
    c.rpc("x/slow", 1)
    for i in range(2, 8):
        c.rpc("x/fast", i)
    ids = [c.recv()["id"] for _ in range(7)]
    assert sorted(ids) == list(range(1, 8)) and ids[-1] == 1, ids
    c.close()


def test_a_notification_is_forwarded_and_owed_no_reply(tmp_path, conn):
    c = conn()
    c.send({"jsonrpc": "2.0", "method": "x/note", "params": {}})
    assert c.call("ping", 2)["id"] == 2  # the next reply is the ping's: nothing came for the note
    c.close()
    assert "req x/note" in c.log.read_text()


def test_shim_cancel_and_notification_forwarding_are_linearized(repo):
    from ddflow.mcpshim.shim import Shim

    shim = Shim(repo, [sys.executable, "--worker-for-test"])
    shim.out = io.StringIO()
    worker = object()

    class Pending(dict):
        def get(self, key, default=None):
            entry = super().get(key, default)
            if entry is not None and entry[1]:
                shim.cancel({"requestId": entry[0]})
            return entry

    shim.pending = Pending({0: (7, True, "tools/call", worker)})
    original_write = shim.write

    def checked_write(msg):
        assert not shim.cv._is_owned(), "committed output must not hold the cancellation lock"
        return original_write(msg)

    shim.write = checked_write
    notice = {
        "jsonrpc": "2.0",
        "method": "notifications/progress",
        "params": {"progressToken": "p", "progress": 1},
    }
    shim.on_frame(worker, {"t": "note", "id": 0, "msg": notice})
    assert shim.pending[0][1] is False
    written = [json.loads(line) for line in shim.out.getvalue().splitlines() if line]
    assert written == [notice]
    shim.on_frame(worker, {"t": "note", "id": 0, "msg": notice})
    shim.on_frame(worker, {"t": "res", "id": 0, "msg": {"jsonrpc": "2.0", "id": 0, "result": {}}})
    shim.on_frame(worker, {"t": "note", "id": 0, "msg": notice})
    written = [json.loads(line) for line in shim.out.getvalue().splitlines() if line]
    assert written == [notice], "no frames follow cancellation, even after the late answer"


def test_cancelled_results_and_errors_do_not_accumulate_tombstones(tmp_path, conn, monkeypatch):
    c = conn()
    shim = c.shim
    raw_on_frame = shim.on_frame
    terminal = queue.Queue()
    registrations = queue.Queue()
    state = {"kind": None, "ready": None, "arrived": None, "release": None, "capture": None}
    callback_errors = []
    raw_forward = shim.forward

    def registered_forward(msg, cid, has_id, method):
        result = raw_forward(msg, cid, has_id, method)
        if has_id and state["capture"] is not None:
            with shim.cv:
                matches = [rid for rid, entry in shim.pending.items() if entry[0] == cid]
            assert len(matches) == 1
            registrations.put((cid, matches[0]))
            state["capture"] = None
        return result

    def terminal_barrier(worker, frame):
        if frame.get("t") not in ("res", "error") or state["ready"] is None:
            return raw_on_frame(worker, frame)
        assert state["ready"].wait(2)
        kind = state["kind"]
        if kind == "error":
            frame = {**frame, "t": "error", "code": "valid-terminal-error"}
        state["arrived"].set()
        try:
            assert state["release"].wait(2)
            result = raw_on_frame(worker, frame)
            terminal.put((frame["id"], kind))
            return result
        except BaseException as exc:
            callback_errors.append(exc)
            raise

    monkeypatch.setattr(shim, "forward", registered_forward)
    monkeypatch.setattr(shim, "on_frame", terminal_barrier)
    for index in range(12):
        client_id = 100 + index
        state.update(kind="res" if index % 2 == 0 else "error", ready=threading.Event())
        state.update(arrived=threading.Event(), release=threading.Event(), capture=client_id)
        c.rpc("x/y", client_id)
        registered_cid, rid = registrations.get(timeout=2)
        assert registered_cid == client_id
        state["ready"].set()
        assert state["arrived"].wait(2)
        shim.cancel({"requestId": client_id})
        raw_on_frame(object(), {"t": "error", "id": rid, "code": "wrong-worker"})
        assert rid in shim._cancelled
        assert shim.pending[rid][1] is False
        state["release"].set()
        assert terminal.get(timeout=2) == (rid, state["kind"])
        assert rid not in shim.pending
        assert rid not in shim._cancelled, "a valid terminal response must retire its tombstone"

        state["ready"] = None
        assert c.call("x/y", 9000 + index)["id"] == 9000 + index

    assert callback_errors == []
    assert shim.pending == {}
    assert shim._cancelled == set()
    assert terminal.empty()
    assert c.close() == 0


def test_terminal_cleanup_cannot_cross_request_or_worker_lifetimes(repo):
    from ddflow.mcpshim.shim import Shim

    shim = Shim(repo, [sys.executable, "--state-probe"])
    shim.out = io.StringIO()
    worker = types.SimpleNamespace(dead=False, ready=threading.Event())
    wrong_worker = object()
    shim.pending = {
        1: (21, False, "x/y", worker),  # cancelled in-flight answer still pending
        2: (21, True, "x/y", worker),  # same client id: later retry with a distinct shim id
    }
    shim._cancelled.add(1)
    shim.next_rid = 3

    shim.on_frame(wrong_worker, {"t": "error", "id": 1, "code": "wrong-worker"})
    assert shim.pending[1][1] is False and shim._cancelled == {1}
    shim.on_frame(worker, {"t": "res", "id": 1, "msg": {"result": {}}})
    assert 1 not in shim.pending and 1 not in shim._cancelled
    assert shim.pending[2][1] is True

    shim.cancel({"requestId": 21})
    assert shim._cancelled == {2} and shim.pending[2][1] is False
    shim.on_frame(wrong_worker, {"t": "error", "id": 2, "code": "wrong-worker"})
    shim.on_frame(worker, {"t": "res", "id": 1, "msg": {"result": {}}})
    assert shim.pending[2][1] is False and shim._cancelled == {2}
    shim.on_frame(worker, {"t": "error", "id": 2, "code": "valid-terminal-error"})
    assert shim.pending == {} and shim._cancelled == set()

    shim.pending[3] = (44, True, "x/y", worker)
    shim.on_frame(worker, {"t": "res", "id": 3, "msg": {"result": {"ok": True}}})
    assert shim.pending == {} and shim._cancelled == set()
    frames = [json.loads(line) for line in shim.out.getvalue().splitlines() if line]
    assert len(frames) == 1 and frames[0]["id"] == 44
    assert frames[0]["result"] == {"ok": True}

    shim.pending[4] = (52, True, "x/y", worker)
    shim.cancel({"requestId": 52})
    shim.on_exit(worker)
    assert shim.pending == {}
    assert shim._cancelled == set(), "worker-loss cleanup must also clear live orphans"


def test_unassociated_worker_notification_survives_cancelled_request_ids(repo):
    from ddflow.mcpshim import proto as WP
    from ddflow.mcpshim.shim import Shim

    shim = Shim(repo, [sys.executable, "--notification-probe"])
    shim.out = io.StringIO()
    worker = object()
    notice = {
        "jsonrpc": "2.0",
        "method": "notifications/logMessage",
        "params": {"data": "unassociated worker notification"},
    }
    shim.pending[1] = (9, False, "tools/call", worker)
    shim._cancelled.add(1)

    associated = {**notice, "params": {"data": "associated cancelled-request notification"}}
    forged = {**notice, "params": {"data": "forged unregistered notification"}}
    shim.on_frame(worker, WP.note(999, forged))  # unknown numeric ids are not untied notes
    assert shim.out.getvalue() == ""
    shim.on_frame(worker, WP.note(None, notice))
    shim.on_frame(worker, WP.note(1, associated))

    delivered = [json.loads(line) for line in shim.out.getvalue().splitlines()]
    assert delivered == [notice]
    assert delivered[0]["params"]["data"] == "unassociated worker notification"
    assert shim.pending[1][1] is False
    assert shim._cancelled == {1}


def test_handshake_stays_local_and_cancelled_answer_is_suppressed_without_forwarding(
    tmp_path, conn, monkeypatch
):
    c = conn(mode="slow:x/y", env={"FAKE_SLOW_S": "0.5"})
    cancelled, worker_answer, allow_decision = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    cancel = c.shim.cancel
    on_frame = c.shim.on_frame
    write_answer = c.shim.write
    client_answers = []
    callback_errors = []

    def recorded_answer(msg):
        client_answers.append(msg)
        return write_answer(msg)

    def observed_cancel(params):
        cancel(params)
        cancelled.set()  # the real route has now marked the matching generation canceled

    def observed_worker_answer(worker, frame):
        msg = frame.get("msg")
        if frame.get("t") in ("res", "error") and isinstance(msg, dict) and msg.get("id") == 1:
            worker_answer.set()
            allow_decision.wait()  # guaranteed test cleanup releases the late answer
        return on_frame(worker, frame)

    monkeypatch.setattr(c.shim, "cancel", observed_cancel)
    monkeypatch.setattr(c.shim, "write", recorded_answer)
    monkeypatch.setattr(c.shim, "on_frame", observed_worker_answer)
    try:
        c.rpc("x/y", 1)
        c.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        c.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}})
        assert cancelled.wait(2), "the shim must process cancellation before the local ping"
        assert c.call("ping", 2) == {"jsonrpc": "2.0", "id": 2, "result": {}}
        assert worker_answer.wait(2), "the slow worker must actually emit its canceled answer"
        allow_decision.set()  # decision is now after both cancellation and the local ping
        assert c.call("x/fast", 3).get("id") == 3, "a normal worker answer must still be forwarded"
        assert c.close() == 0
        assert c.replies.get(timeout=2) is None, "only EOF follows the legitimate next response"
    finally:
        allow_decision.set()
    assert callback_errors == [], "no scheduling-delay assertion may escape on a callback thread"
    assert all(reply.get("id") != 1 for reply in client_answers), (
        "cancelled answer never reaches client"
    )
    log = c.log.read_text()
    assert not any("req ping" in line for line in log.splitlines()), "handshake stays local"
    assert not any("notifications/" in line for line in log.splitlines() if line.startswith("req "))


def test_completed_request_cancellation_is_not_an_unmatched_forward(tmp_path, conn):
    c = conn()
    c.call("x/y", 1)  # request is completed before this cancellation arrives
    c.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    c.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}})
    assert c.call("ping", 2).get("id") == 2
    c.close()
    log = c.log.read_text()
    assert not any("notifications/" in line for line in log.splitlines() if line.startswith("req "))


def test_progress_notes_from_the_worker_reach_the_client_before_the_answer(tmp_path, conn):
    c = conn()
    c.rpc("progress", 4)
    first, second = c.recv(), c.recv()
    assert first["method"] == "notifications/progress" and "id" not in first
    assert second["id"] == 4
    c.close()


def test_the_worker_is_started_once_for_many_calls(tmp_path, conn):
    c = conn()
    for i in range(5):
        c.call("x/y", i)
    c.close()
    assert c.started() == 1


# ---- a lost worker is a typed error, not a dead connection ------------------------------------------


def test_a_crash_mid_call_answers_that_call_with_a_typed_error_and_the_next_call_works(
    tmp_path, conn
):
    c = conn("crash:x/die")
    assert c.call("x/ok", 1)["result"]["echo"]["method"] == "x/ok"
    r = c.call("x/die", 2)
    assert r["id"] == 2 and "result" not in r
    err = r["error"]
    assert err["code"] == SH.WORKER_LOST and err["data"]["ddflow"]["code"] == "worker_lost"
    assert err["data"]["ddflow"]["retry"] is True
    assert c.call("x/ok", 3)["result"]["echo"]["method"] == "x/ok"  # a new worker
    assert c.started() == 2
    c.close()


def test_a_lost_tool_call_says_its_outcome_is_unknown_and_never_asks_for_a_retry(tmp_path, conn):
    """Bworker-stopped-landed: a merge that landed was answered "not completed: retry the call"."""
    c = conn("crash:tools/call")
    err = c.call("tools/call", 1)["error"]
    assert err["code"] == SH.WORKER_LOST
    assert "outcome is unknown" in err["message"] and "check the item" in err["message"]
    assert "not completed" not in err["message"] and "retry the call" not in err["message"]
    assert err["data"]["ddflow"] == {"code": "worker_lost", "retry": False, "outcome": "unknown"}
    c.close()


def test_a_lost_read_may_simply_be_repeated(tmp_path, conn):
    c = conn("crash:resources/list")
    err = c.call("resources/list", 1)["error"]
    assert "retry the call" in err["message"]
    assert err["data"]["ddflow"] == {"code": "worker_lost", "retry": True}
    c.close()


def test_a_tool_call_whose_send_failed_part_way_is_unknown_too(tmp_path, conn):
    c = conn()
    c.call("x/ok", 1)
    c.shim.worker.send = lambda frame: False  # the pipe broke: how much was read is not known
    err = c.call("tools/call", 2)["error"]
    assert err["data"]["ddflow"]["outcome"] == "unknown"
    c.close()


def test_every_call_in_flight_when_the_worker_dies_is_answered(tmp_path, conn):
    c = conn("crash:x/die,slow:x/slow", env={"FAKE_SLOW_S": "5"})
    for i in (1, 2, 3):
        c.rpc("x/slow", i)
    c.rpc("x/die", 9)
    got = {}
    for _ in range(4):
        r = c.recv()
        got[r["id"]] = r["error"]["data"]["ddflow"]["code"]
    assert got == {1: "worker_lost", 2: "worker_lost", 3: "worker_lost", 9: "worker_lost"}
    c.close()


def test_a_crash_loop_is_bounded_and_the_connection_stays_up(tmp_path, conn):
    c = conn("crash:x/die", limits={"restart_max": 2})
    codes = [c.call("x/die", i)["error"]["data"]["ddflow"]["code"] for i in range(1, 6)]
    assert codes[:3] == ["worker_lost"] * 3 and set(codes[3:]) == {"worker_unavailable"}
    assert c.started() == 3, "initial start plus restart_max restarts, then no more spawns"
    assert c.call("ping", 99)["result"] == {}, "the connection itself is alive"
    c.close()


def test_a_worker_that_never_says_hello_is_a_typed_error_and_is_killed(tmp_path, conn):
    c = conn("silent", limits={"hello_timeout_s": 0.5})
    r = c.call("x/y", 1)
    assert r["error"]["data"]["ddflow"]["code"] == "worker_unavailable"
    assert c.call("ping", 2)["result"] == {}
    c.close()


def test_a_worker_of_another_protocol_major_is_a_hard_typed_error(tmp_path, conn):
    c = conn("proto99")
    r = c.call("x/y", 1)
    ddflow = r["error"]["data"]["ddflow"]
    assert ddflow["code"] == "incompatible_worker_proto" and ddflow["restart_agent"] is True
    assert "restart" in r["error"]["message"].lower()
    r2 = c.call("x/y", 2)  # not retried in a loop: the same answer without another spawn
    assert r2["error"]["data"]["ddflow"]["code"] == "incompatible_worker_proto"
    assert c.started() == 1
    c.close()


def test_a_request_answered_with_nothing_is_an_internal_error(tmp_path, conn):
    c = conn("nores:x/n")
    r = c.call("x/n", 1)
    assert r["id"] == 1 and r["error"]["code"] == -32603
    c.close()


# ---- hostile input from the client -----------------------------------------------------------------


@pytest.mark.parametrize(
    "line,code",
    [
        ("{broken", -32700),
        ("", None),
        ("   ", None),
        ("[1,2,3]", -32600),
        ('[{"jsonrpc":"2.0","id":1,"method":"ping"}]', -32600),
        ("42", -32600),
        ('"str"', -32600),
        ("null", -32600),
        ('{"jsonrpc":"2.0","id":1}', -32600),
        ('{"jsonrpc":"2.0","id":1,"method":7}', -32600),
        ('{"jsonrpc":"2.0","id":{"a":1},"method":"ping"}', -32600),
        ('{"jsonrpc":"2.0","id":[1],"method":"ping"}', -32600),
        ('{"jsonrpc":"2.0","id":true,"method":"ping"}', -32600),
        ('{"jsonrpc":"2.0","id":1e999,"method":"ping"}', -32600),
        ('{"jsonrpc":"2.0","id":-1e999,"method":"ping"}', -32600),
        ("[" * 100000, -32700),
        ('{"a":' * 5000, -32700),
    ],
)
def test_a_malformed_line_gets_a_json_rpc_error_and_the_connection_carries_on(
    tmp_path, conn, line, code
):
    c = conn()
    c.send(line)
    if code is not None:
        r = c.recv()
        assert r["error"]["code"] == code and r["id"] is None
    assert c.call("ping", 3)["result"] == {}
    c.close()
    assert c.started() == 0


def test_an_oversize_line_is_refused_whole_and_the_next_line_is_served(tmp_path, conn):
    c = conn(limits={"max_line_bytes": 1024})
    c.send('{"jsonrpc":"2.0","id":1,"method":"x/y","params":{"a":"' + "A" * 5000 + '"}}')
    r = c.recv()
    assert r["error"]["code"] == -32600 and "too large" in r["error"]["message"]
    assert c.call("ping", 2)["result"] == {}
    c.close()


def test_a_client_response_or_unknown_shape_is_dropped_quietly(tmp_path, conn):
    c = conn()
    c.send({"jsonrpc": "2.0", "id": 5, "result": {"ok": True}})
    assert c.call("ping", 2)["id"] == 2
    c.close()
    assert c.started() == 0


def test_unicode_nul_and_surrogates_are_carried_not_crashed_on(tmp_path, conn):
    c = conn()
    r = c.call("x/y", 1, text="héllo ☃ \x00 😀")
    assert r["result"]["echo"]["params"]["text"].startswith("héllo")
    c.close()


# ---- hostile input from the worker -------------------------------------------------------------------


def test_garbage_and_unknown_frames_from_the_worker_are_ignored(tmp_path, conn):
    c = conn("garbage")
    assert c.call("x/y", 1)["result"]["echo"]["method"] == "x/y"
    assert c.call("x/y", 2)["id"] == 2
    c.close()


def test_an_answer_for_an_unknown_request_id_is_dropped_and_the_call_is_not_lost(tmp_path, conn):
    c = conn("badid:x/bad", limits={"drain_timeout_s": 1.0})
    c.rpc("x/bad", 1)
    assert c.call("ping", 2)["id"] == 2
    c.stdin.close()  # the worker never answered id 1 under its own id: it is lost at the drain
    r = c.recv()
    assert r["id"] == 1 and r["error"]["data"]["ddflow"]["code"] == "worker_lost"


def test_an_oversize_worker_line_kills_that_worker_and_answers_the_call(tmp_path, conn):
    c = conn("huge", limits={"max_line_bytes": 100000})
    r = c.call("huge", 1)
    assert r["error"]["data"]["ddflow"]["code"] == "worker_lost"
    assert c.call("x/ok", 2)["result"]["echo"]["method"] == "x/ok"
    c.close()


# ---- shutdown -------------------------------------------------------------------------------------------


def test_eof_lets_the_calls_in_flight_finish_and_the_worker_drain(tmp_path, conn):
    c = conn("slow:x/slow", env={"FAKE_SLOW_S": "0.5"})
    c.rpc("x/slow", 1)
    time.sleep(0.2)
    c.stdin.close()
    assert c.recv()["id"] == 1, "the call in flight is answered before the shim exits"
    c.t.join(10)
    assert c.code == [0]


def test_a_hung_worker_does_not_hold_the_shim_past_the_drain_timeout(tmp_path, conn):
    c = conn("slow:x/slow", env={"FAKE_SLOW_S": "30"}, limits={"drain_timeout_s": 0.5})
    c.rpc("x/slow", 1)
    time.sleep(0.2)
    t0 = time.monotonic()
    c.stdin.close()
    r = c.recv()
    assert r["error"]["data"]["ddflow"]["code"] == "worker_lost"
    c.t.join(10)
    assert not c.t.is_alive() and time.monotonic() - t0 < 8


def test_a_client_that_vanishes_ends_the_shim_without_hanging(tmp_path, conn):
    c = conn(pump=False)
    c.rpc("x/y", 1)
    time.sleep(1)
    os.close(c.out_r)  # nobody reads the replies any more
    for i in range(3):
        try:
            c.rpc("x/y", 10 + i)
        except OSError:
            break
    c.stdin.close()
    c.t.join(15)
    assert not c.t.is_alive()


# ---- limits ------------------------------------------------------------------------------------------------


def test_limits_come_from_the_snapshot_and_garbage_falls_back_to_the_defaults(tmp_path):
    put_snapshot(tmp_path, limits={"restart_max": 7, "hello_timeout_s": "x", "bogus": 1})
    got = SH.limits_for(tmp_path)
    assert got["restart_max"] == 7
    assert got["hello_timeout_s"] == SH.DEFAULTS["hello_timeout_s"]
    assert "bogus" not in got


@pytest.mark.parametrize("bad", [-1, 0, 10**12, float("nan"), float("inf"), True, None, [], {}])
def test_a_hostile_limit_is_clamped_to_something_safe(tmp_path, bad):
    put_snapshot(
        tmp_path, limits={"max_line_bytes": bad, "restart_max": bad, "drain_timeout_s": bad}
    )
    got = SH.limits_for(tmp_path)
    assert 1024 <= got["max_line_bytes"] <= SH.CEILINGS["max_line_bytes"]
    assert 0 <= got["restart_max"] <= SH.CEILINGS["restart_max"]
    assert 0 < got["drain_timeout_s"] <= SH.CEILINGS["drain_timeout_s"]


# ---- what it never says -----------------------------------------------------------------------------------


def test_message_bodies_never_reach_the_log(tmp_path, conn, capfd):
    c = conn("garbage,crash:x/die")
    c.call("x/y", 1, secret="SECRET-TOKEN-123")
    c.call("x/die", 2, secret="SECRET-TOKEN-123")
    c.send("SECRET-TOKEN-123 {broken")
    c.recv()
    c.close()
    err = capfd.readouterr().err
    assert "SECRET-TOKEN-123" not in err
    assert "SECRET-TOKEN-123" not in c.log.read_text(), "the worker's own log is methods only"
