# ruff: noqa: F811  -- `conn` is the fixture imported from the harness module, used as a test argument
"""SU-shim, continued: finding the project, the fallback and the real worker, and the review-finding
regressions (split out of `test_mcp_soft_shim.py`, r-small-files). Same fixture workers."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_mcp_soft_shim import FAKE, FAST, INIT, Conn, conn, put_snapshot  # noqa: F401  (the harness)

from ddflow.mcpshim import shim as SH
from ddflow.mcpshim import snapshot as S

ROOT = Path(__file__).resolve().parents[1]
SHIM_FILE = ROOT / "ddflow" / "mcpshim" / "shim.py"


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
    assert (
        seen["argv"][-3:] == ["-P", "-m", "ddflow.surfaces.mcp"] and seen["exe"] == sys.executable
    )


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


def test_an_unencodable_notification_is_dropped_not_answered(tmp_path):
    sh = SH.Shim(tmp_path, [sys.executable, FAKE])
    sh.out = io.StringIO()

    sh.write(
        {
            "jsonrpc": "2.0",
            "method": "notifications/progress",
            "params": {"progressToken": "opaque", "progress": float("nan")},
        }
    )

    assert sh.out.getvalue() == "", "JSON-RPC forbids a response to a notification"
    assert not sh.gone, "dropping one unencodable notification leaves the connection available"


@pytest.mark.parametrize("bad_id", [[], {"nested": 1}])
def test_malformed_worker_ids_do_not_break_commit_or_cancellation_cleanup(tmp_path, bad_id):
    from ddflow.mcpshim import responses as R

    sh = SH.Shim(tmp_path, [sys.executable, FAKE])
    sh.out = io.StringIO()
    response = {"jsonrpc": "2.0", "id": "client", "result": {"kept": True}}
    R.expect_client_response(sh, "client", bad_id)
    R.commit_client_response(sh, "client", bad_id, response, True)
    R.forget_client_cancellation(sh, "client", bad_id)
    assert [json.loads(line) for line in sh.out.getvalue().splitlines()] == [response]
    assert sh._committed_client_responses == set()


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


# ---- served without a worker (continued from the base shim module) --------------------------------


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


def _assert_blocked_write_does_not_hold_shim_condition(repo, monkeypatch, frame):
    from ddflow.mcpshim.shim import Shim

    shim = Shim(repo, ["unused"])
    worker = object()
    shim.pending[1] = (9, True, "x/y", worker)
    entered, release, probed, writer_done = (threading.Event() for _ in range(4))

    def blocked_write(_reply):
        entered.set()
        release.wait()  # the test releases this port in finally; no scheduler-expiry shortcut
        writer_done.set()

    monkeypatch.setattr(shim, "write", blocked_write)
    writer = threading.Thread(target=lambda: shim.on_frame(worker, frame), daemon=True)
    probe = None
    try:
        writer.start()

        def acquire_condition():
            with shim.cv:
                # A self-expiring fake port could not prove lock ordering here.
                if not writer_done.is_set():
                    shim.pending[2] = (10, True, "x/y", worker)
                    probed.set()

        assert entered.wait(2), "the existing client-output port must be blocked"
        probe = threading.Thread(target=acquire_condition, daemon=True)
        probe.start()
        assert probed.wait(2), (
            "a competing reader must proceed while client output is backpressured"
        )
    finally:
        release.set()
        if writer.ident is not None:
            writer.join(3)
        if probe is not None and probe.ident is not None:
            probe.join(3)
    assert not writer.is_alive() and not probe.is_alive()


def test_blocked_reply_write_does_not_hold_shim_condition(repo, monkeypatch):
    _assert_blocked_write_does_not_hold_shim_condition(
        repo, monkeypatch, {"t": "res", "id": 1, "msg": {"result": {}}}
    )


def test_blocked_notification_write_does_not_hold_shim_condition(repo, monkeypatch):
    notice = {"method": "notifications/progress", "params": {"progressToken": "p"}}
    _assert_blocked_write_does_not_hold_shim_condition(
        repo, monkeypatch, {"t": "note", "id": None, "msg": notice}
    )


def test_a_corrupt_snapshot_file_is_ignored(tmp_path, conn):
    c = conn()
    S.path(c.repo).parent.mkdir(parents=True)
    S.path(c.repo).write_text("{broken")
    assert c.call("initialize", 1, **INIT)["result"]["echo"]["method"] == "initialize"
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


def test_nested_nonfinite_response_ids_are_replaced_with_null(repo):
    from ddflow.mcpshim.shim import Shim

    shim = Shim(repo, ["unused"])
    output = io.StringIO()
    shim.out = output
    client_id = [{"nan": float("nan"), "inf": [float("inf"), {"neg": float("-inf")}]}]
    shim.write({"jsonrpc": "2.0", "id": client_id, "result": {}})
    text = output.getvalue()
    parsed = json.JSONDecoder(
        parse_constant=lambda token: (_ for _ in ()).throw(ValueError(token))
    ).decode(text)
    assert parsed["id"] == [{"nan": None, "inf": [None, {"neg": None}]}]


def test_real_shim_writes_worker_result_and_notification(repo, monkeypatch):
    from ddflow.mcpshim.shim import Shim

    worker = SimpleNamespace(dead=False, send=lambda frame: True)
    shim = Shim(repo, ["unused"])
    monkeypatch.setattr(shim, "ensure_worker", lambda: (worker, None))
    shim.out = io.StringIO()
    shim.forward(
        {"jsonrpc": "2.0", "id": 17, "method": "tools/call", "params": {}},
        17,
        True,
        "tools/call",
    )

    def serve():
        shim.on_frame(
            worker,
            {"t": "note", "id": None, "msg": {"method": "notifications/ready", "params": {}}},
        )
        shim.on_frame(
            worker,
            {"t": "res", "id": 1, "msg": {"jsonrpc": "2.0", "id": 99, "result": {"ok": True}}},
        )

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    thread.join(2)
    frames = [json.loads(raw) for raw in shim.out.getvalue().splitlines()]
    assert not thread.is_alive(), "real output must complete, not recurse on the response lock"
    assert [frame.get("method") for frame in frames] == ["notifications/ready", None]
    assert frames[1]["id"] == 17 and frames[1]["result"] == {"ok": True}
    assert shim._cancelled_completed_clients == {} and shim._awaiting_client_replies == {}


# ---- a reply lost with its worker (Bworker-stopped-landed) ------------------------------------------------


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
