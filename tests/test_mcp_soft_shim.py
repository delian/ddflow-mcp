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


def test_ping_is_answered_without_waking_a_worker(tmp_path, conn):
    c = conn()
    assert c.call("ping", 5) == {"jsonrpc": "2.0", "id": 5, "result": {}}
    c.close()
    assert c.started() == 0


def test_a_fresh_snapshot_answers_initialize_and_the_lists_without_a_worker(tmp_path, conn):
    c = conn()
    data = put_snapshot(c.repo)
    r = c.call("initialize", 1, **INIT)
    assert r["id"] == 1 and r["result"]["instructions"] == "FROM SNAPSHOT"
    assert r["result"] == S.initialize_result(data, "2025-11-25")
    c.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    assert c.call("tools/list", 2)["result"] == S.tools_list_result(data)
    assert c.call("prompts/list", 3)["result"] == S.prompts_list_result(data)
    c.close()
    assert c.started() == 0, "a worker was started for what the snapshot answers"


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


@pytest.mark.parametrize(
    "edit,why",
    [
        ({"version": "0.0.1"}, "another version wrote it"),
        ({"client": "someone-else"}, "another client's tier"),
        ({"client": ""}, "no client recorded"),
        ({"written_at": 1.0}, "too old"),
        ({"written_at": "yesterday"}, "bad age"),
        ({"form": 99}, "unknown form"),
    ],
)
def test_a_snapshot_that_is_not_for_this_connection_is_not_served(tmp_path, conn, edit, why):
    c = conn()
    put_snapshot(c.repo, **edit)
    r = c.call("initialize", 1, **INIT)
    assert r["result"]["echo"]["method"] == "initialize", why
    assert c.started() == 1
    c.close()


def test_a_corrupt_snapshot_file_is_ignored(tmp_path, conn):
    c = conn()
    S.path(c.repo).parent.mkdir(parents=True)
    S.path(c.repo).write_text("{broken")
    assert c.call("initialize", 1, **INIT)["result"]["echo"]["method"] == "initialize"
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


def test_the_handshake_notification_and_cancellations_are_not_forwarded(tmp_path, conn):
    c = conn()
    c.call("x/y", 1)
    c.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    c.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}})
    c.call("ping", 2)
    c.close()
    assert "notifications/" not in c.log.read_text()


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


# ---- finding the project ----------------------------------------------------------------------------------


def _git(path: Path):
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path


def test_the_project_is_the_primary_checkout_from_inside_a_linked_worktree(tmp_path):
    primary = _git(tmp_path / "primary")
    (primary / "f").write_text("x")
    subprocess.run(["git", "-C", str(primary), "add", "f"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(primary),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-qm",
            "m",
        ],
        check=True,
    )
    wt = tmp_path / "wt"
    subprocess.run(["git", "-C", str(primary), "worktree", "add", "-q", str(wt)], check=True)
    assert SH.find_repo(wt, {}) == primary.resolve()
    assert SH.find_repo(primary, {}) == primary.resolve()


def test_ddflow_repo_overrides_and_a_non_repository_is_served_in_place(tmp_path):
    other = tmp_path / "other"
    other.mkdir()
    assert SH.find_repo(tmp_path, {"DDFLOW_REPO": str(other)}) == other
    plain = tmp_path / "plain"
    plain.mkdir()
    assert SH.find_repo(plain, {}) == plain.resolve()


# ---- the fallback and the real thing -----------------------------------------------------------------------


def test_the_one_line_fallback_runs_the_previous_entry(monkeypatch):
    seen = {}
    monkeypatch.setattr(os, "execv", lambda exe, argv: seen.update(exe=exe, argv=argv))
    monkeypatch.setenv(SH.FALLBACK_ENV, "0")
    SH.main([])
    assert seen["argv"][-2:] == ["-m", "ddflow.surfaces.mcp"] and seen["exe"] == sys.executable


def _frames(*msgs) -> str:
    return "".join(json.dumps(m) + "\n" for m in msgs)


def _real(repo: Path, msgs, timeout=180):
    env = {**os.environ, "DDFLOW_REPO": str(repo)}
    env.pop(SH.FALLBACK_ENV, None)
    return subprocess.run(
        [sys.executable, "-m", "ddflow.mcpshim.shim"],
        input=_frames(*msgs),
        capture_output=True,
        text=True,
        cwd=str(repo),
        env=env,
        timeout=timeout,
    )


def test_a_real_worker_serves_a_session_and_the_next_one_needs_none(tmp_path):
    repo = _git(tmp_path / "real")
    (repo / ".ddflow").mkdir()
    (repo / ".ddflow" / "config.toml").write_text("# adopted\n")
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": INIT}
    first = _real(
        repo,
        [
            init,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "ping"},
        ],
    )
    assert first.returncode == 0, first.stderr[-2000:]
    out = {r["id"]: r for r in map(json.loads, first.stdout.splitlines())}
    assert out[1]["result"]["serverInfo"]["name"] == "ddflow"
    assert any(t["name"] == "ddflow_brief" for t in out[2]["result"]["tools"])
    assert out[3]["result"] == {}
    assert S.read(repo) is not None, "the worker wrote the interface snapshot"
    again = _real(repo, [init, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}])
    assert again.returncode == 0
    assert "worker started" not in again.stderr, again.stderr[-1000:]
    out2 = {r["id"]: r for r in map(json.loads, again.stdout.splitlines())}
    assert out2[1]["result"]["instructions"] == out[1]["result"]["instructions"]
    assert out2[2]["result"] == out[2]["result"]


def test_stdout_is_protocol_frames_only(tmp_path):
    repo = _git(tmp_path / "plain")
    r = _real(repo, [{"jsonrpc": "2.0", "id": 1, "method": "ping"}])
    assert [json.loads(x) for x in r.stdout.splitlines()] == [
        {"jsonrpc": "2.0", "id": 1, "result": {}}
    ]
    assert isinstance(io.StringIO(r.stderr).read(), str)


@pytest.mark.parametrize(
    "params", [{"_meta": 5}, {"_meta": "x"}, {"_meta": [1]}, "nope", 5, None, [1, 2]]
)
def test_odd_params_are_forwarded_for_the_worker_to_judge_not_a_crash(tmp_path, conn, params):
    c = conn()
    for method in ("x/y", "initialize", "tools/list"):
        c.send({"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        r = c.recv()
        assert r["id"] == 1 and r["result"]["echo"]["method"] == method
    c.close()


# ---- review findings: a wedged worker, hostile frames, cancel, limits ---------------------------------------


def test_a_worker_that_stops_reading_is_killed_not_waited_on_forever(tmp_path, conn):
    c = conn("deaf", limits={"hello_timeout_s": 0.5})
    r = c.call("x/y", 1, blob="A" * 300000)  # far more than a pipe holds
    assert r["error"]["data"]["ddflow"]["code"] in ("worker_lost", "worker_unavailable")
    assert c.call("ping", 2)["result"] == {}
    c.close()


def test_an_oversize_unterminated_line_is_refused_at_once_and_never_blocks_the_answers(
    tmp_path, conn
):
    c = conn("slow:x/slow", env={"FAKE_SLOW_S": "0.6"}, limits={"max_line_bytes": 1024})
    c.rpc("x/slow", 1)
    c.stdin.write("A" * 4000)  # no newline, and none is coming yet
    c.stdin.flush()
    got = {}
    for _ in range(2):  # the refusal and the slow call's answer, both before any newline
        r = c.recv(10)
        got[r["id"]] = r
    assert got[None]["error"]["code"] == -32600 and "result" in got[1]
    c.stdin.write("\n")
    c.stdin.flush()
    assert c.call("ping", 2)["result"] == {}
    c.close()


def test_a_worker_note_that_is_an_answer_is_dropped_not_sent_as_one(tmp_path, conn):
    c = conn("evilnote:x/n")
    c.rpc("x/n", 7)
    r = c.recv()
    assert r["id"] == 7 and "echo" in r["result"], "only the real answer, once"
    assert c.call("ping", 8)["id"] == 8
    c.close()


def test_the_answer_carries_the_clients_id_whatever_the_worker_put_in_it(tmp_path, conn):
    c = conn("evilid:x/e")
    r = c.call("x/e", 41)
    assert r["id"] == 41
    c.close()


def test_a_cancelled_call_gets_no_late_answer(tmp_path, conn):
    c = conn("slow:x/slow", env={"FAKE_SLOW_S": "0.6"})
    c.rpc("x/slow", 5)
    time.sleep(0.2)
    c.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 5}})
    time.sleep(1.0)
    assert c.call("ping", 6)["id"] == 6, "the next reply is the ping's: nothing came for 5"
    c.close()
    rest = []
    while (item := c.replies.get(timeout=5)) is not None:
        rest.append(item)
    assert rest == [], "no late answer for the cancelled call, before or after"


def test_a_shim_bug_answers_the_call_with_an_internal_error(tmp_path, conn, monkeypatch):
    def boom(self, want):
        raise KeyError("x")

    monkeypatch.setattr(SH.Shim, "servable", boom)
    c = conn()
    r = c.call("initialize", 3, **INIT)
    assert r["id"] == 3 and r["error"]["code"] == -32603
    assert c.call("ping", 4)["result"] == {}
    c.close()


@pytest.mark.parametrize("key", ["restart_window_s", "hello_timeout_s", "drain_timeout_s"])
def test_a_limit_too_small_to_mean_anything_falls_back_to_its_default(tmp_path, key):
    put_snapshot(tmp_path, limits={key: 5e-324})
    assert SH.limits_for(tmp_path)[key] == SH.DEFAULTS[key]
    put_snapshot(tmp_path, limits={key: 1e-9})
    assert SH.limits_for(tmp_path)[key] == SH.DEFAULTS[key]


def test_git_never_reads_the_clients_stream_and_bad_bytes_do_not_crash(tmp_path, monkeypatch):
    seen = {}
    real = subprocess.run

    def spy(*a, **k):
        seen.update(k)
        return real(*a, **k)

    monkeypatch.setattr(subprocess, "run", spy)
    SH.find_repo(tmp_path, {})
    assert seen["stdin"] is subprocess.DEVNULL and "text" not in seen  # bytes, fsdecoded


@pytest.mark.skipif(sys.platform == "win32", reason="byte paths")
def test_a_repository_path_that_is_not_utf8_is_found_not_mangled(tmp_path):
    odd = tmp_path / os.fsdecode(b"proj-\xff")
    _git(odd)
    assert SH.find_repo(odd, {}) == odd.resolve()


def test_frames_of_the_right_kind_and_the_wrong_shape_never_cost_a_call(tmp_path, conn):
    c = conn("shapes")
    for i in range(1, 4):
        r = c.call("x/y", i)
        assert r["id"] == i and "echo" in r["result"]
    c.close()


def test_a_bug_in_frame_handling_never_kills_the_reader_or_loses_the_call(
    tmp_path, conn, monkeypatch
):
    real = SH.Shim.on_frame
    calls = []

    def flaky(self, w, frame):
        calls.append(frame["t"])
        if frame["t"] == "note":
            raise RuntimeError("boom")
        return real(self, w, frame)

    monkeypatch.setattr(SH.Shim, "on_frame", flaky)
    c = conn()
    c.rpc("progress", 1)  # a note (which blows up) and then the answer
    r = c.recv()
    assert r["id"] == 1 and r["result"]["echo"]["method"] == "progress"
    assert c.call("x/y", 2)["id"] == 2
    c.close()
    assert "note" in calls


def test_reaping_a_worker_closes_its_stdin_even_after_a_stalled_write(tmp_path):
    w = SH.Worker(
        SH.Shim(tmp_path, [sys.executable, FAKE], limits={**FAST, "hello_timeout_s": 30}),
        [sys.executable, FAKE],
        {**os.environ, "FAKE_MODE": "deaf"},
    )
    w.send(SH.WP.hello())
    threading.Thread(
        target=w.send,
        args=({"t": "req", "id": 1, "msg": {"x": "A" * 400000}, "conn": {}},),
        daemon=True,
    ).start()
    time.sleep(0.5)  # the write is now blocked in the pipe, holding the write lock
    t0 = time.monotonic()
    w.kill()
    w.reap()
    assert w.proc.stdin.closed and w.proc.poll() is not None and time.monotonic() - t0 < 10


def test_a_huge_integer_limit_is_cut_to_its_ceiling_not_a_crash(tmp_path):
    put_snapshot(tmp_path, limits={"max_line_bytes": -(10**400), "restart_max": -(10**400)})
    got = SH.limits_for(tmp_path)
    assert got["max_line_bytes"] == SH.DEFAULTS["max_line_bytes"]
    assert got["restart_max"] == SH.DEFAULTS["restart_max"]
    put_snapshot(tmp_path, limits={"max_line_bytes": 10**400, "restart_max": 10**400})
    got = SH.limits_for(tmp_path)
    assert got["max_line_bytes"] == SH.CEILINGS["max_line_bytes"]
    assert got["restart_max"] == SH.CEILINGS["restart_max"]


@pytest.mark.parametrize("method", ["notifications/initialized", "notifications/cancelled"])
def test_a_notification_name_sent_as_a_request_is_still_answered(tmp_path, conn, method):
    c = conn()
    r = c.call(method, 7)
    assert r["id"] == 7 and ("result" in r or "error" in r)
    c.close()


@pytest.mark.parametrize(
    "line",
    [
        '{"jsonrpc":"2.0","id":NaN,"method":"ping"}',
        '{"id":1,"method":"ping","params":{"a":Infinity}}',
    ],
)
def test_non_json_constants_are_a_parse_error(tmp_path, conn, line):
    c = conn()
    c.send(line)
    assert c.recv()["error"]["code"] == -32700
    assert c.call("ping", 2)["result"] == {}
    c.close()


def test_a_reply_that_cannot_be_said_in_json_becomes_a_typed_error(tmp_path):
    sh = SH.Shim(tmp_path, [sys.executable, FAKE])
    sh.out = io.StringIO()
    sh.write({"jsonrpc": "2.0", "id": 3, "result": {"x": float("nan")}})
    got = json.loads(sh.out.getvalue())
    assert got["id"] == 3 and got["error"]["data"]["ddflow"]["code"] == "unencodable"
    assert not sh.gone


def test_cancel_matches_ids_by_json_number_equality(tmp_path, conn):
    c = conn("slow:x/slow", env={"FAKE_SLOW_S": "0.6"})
    c.rpc("x/slow", 1.0)
    time.sleep(0.2)
    c.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}})
    time.sleep(1.0)
    assert c.call("ping", 2)["id"] == 2
    c.close()


def test_repo_without_a_path_is_a_usage_error(capsys):
    assert SH.main(["--repo"]) == 2
    assert "--repo needs a path" in capsys.readouterr().err


def test_the_ddflow_mcp_console_script_is_the_shim_and_the_fallback_is_documented():
    import tomllib

    data = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert data["project"]["scripts"]["ddflow-mcp"] == "ddflow.mcpshim.shim:main"
    text = (ROOT / "pyproject.toml").read_text()
    assert SH.FALLBACK_ENV in text and "ddflow.surfaces.mcp" in text
    doc = (ROOT / "docs/ddflow/mcp-soft-upgrade.md").read_text()
    assert f"{SH.FALLBACK_ENV}=0" in doc


@pytest.mark.parametrize("rid", [float("nan"), float("inf"), float("-inf")])
def test_a_reply_with_a_non_finite_id_is_said_with_a_null_id_never_as_invalid_json(tmp_path, rid):
    sh = SH.Shim(tmp_path, [sys.executable, FAKE])
    sh.out = io.StringIO()
    sh.write({"jsonrpc": "2.0", "id": rid, "result": {}})
    line = sh.out.getvalue()
    assert "NaN" not in line and "Infinity" not in line
    got = json.loads(line)
    assert got["id"] is None and got["error"]["data"]["ddflow"]["code"] == "unencodable"


def test_the_line_limit_counts_bytes_not_characters(tmp_path, conn):
    c = conn(limits={"max_line_bytes": 1024})
    euro = "\u20ac"  # three bytes
    c.send('{"jsonrpc":"2.0","id":1,"method":"x/y","params":{"t":"' + euro * 300 + '"}}')
    assert c.recv()["id"] == 1  # 900 bytes: served
    c.send('{"jsonrpc":"2.0","id":2,"method":"x/y","params":{"t":"' + euro * 600 + '"}}')
    r = c.recv()
    assert r["error"]["code"] == -32600 and "too large" in r["error"]["message"]
    assert c.call("ping", 3)["result"] == {}
    c.close()


def test_read_line_reports_each_kind_of_oversize():
    from ddflow.mcpshim import wire

    assert wire.read_line(io.StringIO('{"a":1}\n'), 100) == ('{"a":1}\n', 0)
    assert wire.read_line(io.StringIO(""), 100) == (None, 0)
    assert wire.read_line(io.StringIO("x" * 20 + "\n"), 10) == ("", wire.OVERSIZE_PENDING)
    assert wire.read_line(io.StringIO("x" * 50), 10) == ("", wire.OVERSIZE_PENDING)
    assert wire.read_line(io.StringIO("\u20ac" * 5 + "\n"), 10) == ("", wire.OVERSIZE_DONE)
