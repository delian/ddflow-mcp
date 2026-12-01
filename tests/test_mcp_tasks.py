"""XA-mcp-tasks: MCP Tasks (io.modelcontextprotocol/tasks, stable at 2026-07-28) for long calls.

Driven over a real stdio server with the raw wire client: no LLM, no agent. The falsifier is the
first test: a `tools/call` of a long operation from a client that declared the extension must
answer a `CreateTaskResult`, not a plain result and not a block until the run ends.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent / "compat" / "mcp"))
from stdio_wire import META_CAPS, META_VERSION, Wire, init_repo

from ddflow.api import task_jobs as TJ
from ddflow.core.outcome import Outcome
from ddflow.surfaces import mcp
from ddflow.surfaces import mcp_tasks as T
from ddflow.surfaces.tools import TOOLS

REV = "2026-07-28"
EXT = "io.modelcontextprotocol/tasks"
GATE_RUN = {"name": "ddflow_gate_run", "arguments": {"id": "no-such-item", "gate": "ci"}}


def _repo(tmp_path: Path, tasks: str = "auto", extra: str = "") -> Path:
    repo = init_repo(tmp_path / "repo")
    (repo / ".ddflow").mkdir()
    (repo / ".ddflow" / "config.toml").write_text(f'[mcp]\ntasks = "{tasks}"\n{extra}')
    return repo


def _meta(ext: bool = True, version: str = REV) -> dict:
    caps = {"extensions": {EXT: {}}} if ext else {}
    return {META_VERSION: version, META_CAPS: caps}


@pytest.fixture
def wire(tmp_path):
    w = Wire(_repo(tmp_path))
    yield w
    w.close()


def _poll(w: Wire, task_id: str, meta: dict, want: tuple[str, ...], tries: int = 60) -> dict:
    res: dict = {}
    for _ in range(tries):
        reply = w.request("tasks/get", {"taskId": task_id}, meta=meta)
        res = reply["result"]
        if res["status"] in want:
            return res
        time.sleep(0.5)
    raise AssertionError(f"task never reached {want}: {res}")


def test_a_long_call_from_a_task_client_returns_a_create_task_result(wire):
    """The falsifier: today this answers a plain result (the call ran to its end)."""
    reply = wire.request("tools/call", GATE_RUN, meta=_meta())
    res = reply["result"]
    assert res["resultType"] == "task", res
    assert res["taskId"] and res["status"] in ("working", "completed")
    assert res["pollIntervalMs"] > 0 and res["ttlMs"] > 0
    assert res["createdAt"] and res["lastUpdatedAt"]


def test_tasks_get_reaches_completed_with_the_calls_own_result(wire):
    task = wire.request("tools/call", GATE_RUN, meta=_meta())["result"]
    done = _poll(wire, task["taskId"], _meta(), ("completed", "failed"))
    assert done["resultType"] == "complete"
    assert done["status"] == "completed"
    # the call's own answer: an unknown item is a tool error, carried as the result
    assert done["result"]["isError"] is True
    assert "no-such-item" in done["result"]["content"][0]["text"]


def test_a_client_without_the_extension_never_gets_a_task(wire):
    res = wire.request("tools/call", GATE_RUN, meta=_meta(ext=False))["result"]
    assert res.get("resultType") == "complete"
    assert "taskId" not in res
    err = wire.request("tasks/get", {"taskId": "J1"}, meta=_meta(ext=False))["error"]
    assert err["code"] == -32601


def test_a_legacy_revision_never_gets_a_task(wire):
    wire.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
    wire.notify("notifications/initialized")
    res = wire.request("tools/call", GATE_RUN)["result"]
    assert "taskId" not in res


def test_off_by_default_returns_no_task(tmp_path):
    w = Wire(_repo(tmp_path, tasks="off"))
    try:
        res = w.request("tools/call", GATE_RUN, meta=_meta())["result"]
        assert "taskId" not in res
    finally:
        w.close()


def test_a_task_id_survives_a_reconnect(tmp_path):
    repo = _repo(tmp_path)
    first = Wire(repo)
    task = first.request("tools/call", GATE_RUN, meta=_meta())["result"]
    first.close()
    second = Wire(repo)
    try:
        got = _poll(second, task["taskId"], _meta(), ("completed", "failed"))
        assert got["taskId"] == task["taskId"]
    finally:
        second.close()


def test_an_unknown_task_id_is_invalid_params(wire):
    err = wire.request("tasks/get", {"taskId": "J-nope"}, meta=_meta())["error"]
    assert err["code"] == -32602


def test_discover_advertises_the_extension_only_when_on(tmp_path):
    on = Wire(_repo(tmp_path / "a"))
    off = Wire(_repo(tmp_path / "b", tasks="off"))
    try:
        got = on.request("server/discover", meta=_meta())["result"]["capabilities"]
        assert EXT in got.get("extensions", {})
        got = off.request("server/discover", meta=_meta())["result"]["capabilities"]
        assert EXT not in got.get("extensions", {})
    finally:
        on.close()
        off.close()


def test_tasks_cancel_stops_the_run_and_get_says_cancelled(tmp_path):
    repo = _repo(tmp_path)
    w = Wire(repo)
    try:
        task = T.launch_task(repo, "", "sleep 60", agent="t")
        assert _poll(w, task, _meta(), ("working",))["status"] == "working"
        assert (
            w.request("tasks/cancel", {"taskId": task}, meta=_meta())["result"]["resultType"]
            == "complete"
        )
        got = _poll(w, task, _meta(), ("cancelled",), tries=20)
        assert got["status"] == "cancelled"
    finally:
        w.close()


def test_the_task_cap_falls_back_to_a_blocking_call(tmp_path, monkeypatch):
    repo = _repo(tmp_path, extra="task_max = 1\n")
    spec = dict(TOOLS["ddflow_gate_run"])

    def slow_gate(*_args, **_kwargs):
        time.sleep(0.1)
        return Outcome(kind="gate.run", data={"text": "completed"})

    spec["api"] = slow_gate
    monkeypatch.setitem(TOOLS, "ddflow_gate_run", spec)
    T.launch_task(repo, "", "sleep 60", agent="t")
    srv = mcp.Server(repo, called_from=repo)
    reply = srv.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                **GATE_RUN,
                "_meta": {META_VERSION: REV, META_CAPS: {"extensions": {EXT: {}}}},
            },
        }
    )
    result = reply["result"]
    assert result.get("isError") is not True
    assert "taskId" not in result
    assert "task_max" not in str(result)


def test_add_op_is_one_line_per_operation():
    assert "ddflow_gate_run" in T.OPS and "ddflow_review" in T.OPS and "ddflow_job_run" in T.OPS
    T.add_op("ddflow_probe_op")
    try:
        assert "ddflow_probe_op" in T.OPS
    finally:
        T.OPS.pop("ddflow_probe_op")


def test_a_task_result_carries_no_secret(tmp_path):
    text = json.dumps(
        T.redacted_result(
            {"content": [{"type": "text", "text": "key sk-ant-api03-" + "a" * 40}]}, None
        )
    )
    assert "sk-ant-api03" not in text


def test_a_job_run_reply_becomes_a_task_over_its_job(tmp_path):
    from types import SimpleNamespace

    repo = _repo(tmp_path)
    jid = T.launch_task(repo, "", "true", agent="t")
    reply = {
        "jsonrpc": "2.0",
        "id": 5,
        "result": {"content": [{"type": "text", "text": json.dumps({"id": jid})}]},
    }
    out = T.job_reply(SimpleNamespace(repo=repo), reply, "t")
    assert out["result"]["resultType"] == "task" and out["result"]["taskId"] == jid
    refused = {"jsonrpc": "2.0", "id": 5, "result": {"isError": True, "content": []}}
    assert T.job_reply(SimpleNamespace(repo=repo), refused, "t") == refused


def test_a_job_that_is_no_task_is_not_reachable_through_tasks(tmp_path):
    from ddflow.api import jobs as JA

    repo = _repo(tmp_path)
    plain = JA.job_detach(repo, "", "sleep 30", cwd=str(repo), agent="t").data["id"]
    w = Wire(repo)
    try:
        for method in ("tasks/get", "tasks/cancel"):
            err = w.request(method, {"taskId": plain}, meta=_meta())["error"]
            assert err["code"] == -32602
    finally:
        w.close()


def test_a_cancel_that_did_not_stop_the_process_is_not_recorded_cancelled(tmp_path, monkeypatch):
    from ddflow.services import jobs as J

    repo = _repo(tmp_path)
    task = T.launch_task(repo, "", "sleep 30", agent="t")
    _log, _cfg, st = TJ._state(repo, "t")
    pid = st.jobs[task].pid
    real_alive = J.alive
    monkeypatch.setattr(J, "alive", lambda p: True if p == pid else real_alive(p))
    monkeypatch.setattr(TJ, "CANCEL_WAIT_S", 0.3)
    T.cancel(repo, task, "t")  # the signal was sent, the process is reported still alive
    monkeypatch.setattr(J, "alive", real_alive)
    _log, _cfg, st = TJ._state(repo, "t")
    assert not st.jobs[task].ended_at, "a cancel that did not stop the process recorded an end"


def test_a_pending_approval_of_another_item_is_not_this_tasks_input():
    from types import SimpleNamespace

    job = SimpleNamespace(by="a", item="X1")
    st = SimpleNamespace()
    assert TJ._pending_ask(st, SimpleNamespace(by="a", item="")) is False
    assert TJ._pending_ask(st, job) is False  # no approvals state: not input_required


def test_a_worker_error_frame_is_redacted_and_bounded(tmp_path):
    from types import SimpleNamespace

    log = tmp_path / "t.log"
    secret = "sk-ant-api03-" + "a" * 40
    frame = {"id": "task", "error": {"code": -1, "message": "boom " + secret + "x" * 200_000}}
    log.write_text(json.dumps(frame) + "\n")
    status, body = TJ._worker_outcome(None, SimpleNamespace(log=str(log)), 0)
    assert status == "failed"
    assert secret not in body["error"]["message"]
    assert len(body["error"]["message"]) <= TJ.RESULT_MAX_CHARS


def test_a_boolean_error_code_in_a_worker_frame_is_not_passed_on(tmp_path):
    from types import SimpleNamespace

    log = tmp_path / "t.log"
    log.write_text(json.dumps({"id": "task", "error": {"code": True, "message": "boom"}}) + "\n")
    _status, body = TJ._worker_outcome(None, SimpleNamespace(log=str(log)), 0)
    assert body["error"]["code"] == -32603 and type(body["error"]["code"]) is int
