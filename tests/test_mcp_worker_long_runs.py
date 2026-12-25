"""How the shim's worker hands a long tool to a process of its own (B469ba6143b): what it relays,
how many it starts and which calls it keeps. That the run outlives everybody is
`test_mcp_offload.py`, with real processes."""

from __future__ import annotations

import threading
import time

import pytest
from conftest import run_cli

from ddflow.mcpshim.shim import Shim
from ddflow.surfaces import mcp_protocol as protocol
from ddflow.surfaces import worker as W
from ddflow.surfaces.mcp._offload import MAX_WORKERS

CONN = {"agent": "lane", "connection": "shim:1:1", "protocol": "2025-06-18", "client_info": {}}
MODERN = protocol.MODERN_PROTOCOLS[0]


def _call(rid=7, name="ddflow_gate_run", meta=None, **arguments):
    params = {"name": name, "arguments": arguments, **({"_meta": meta} if meta else {})}
    return {"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": params}


def _answer(rid):
    return {"jsonrpc": "2.0", "id": rid, "result": {"content": [{"type": "text", "text": "done"}]}}


def _until(check, why: str, timeout_s: float = 30.0) -> None:
    end = time.monotonic() + timeout_s
    while not check():
        assert time.monotonic() < end, why
        time.sleep(0.005)


@pytest.fixture
def started(monkeypatch):
    """The calls handed over, each answered by its own fake process after one progress frame."""
    seen = []

    def fake(srv, msg, send, busy):
        seen.append((msg["id"], srv.agent, srv.connection, busy))

        def run():
            send({"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progress": 1}})
            send(_answer(msg["id"]))

        thread = threading.Thread(target=run)
        thread.start()
        return thread

    monkeypatch.setattr(W, "_offload", fake)
    return seen


def test_the_answer_and_the_progress_frames_come_through(tmp_path, started):
    notes = []
    reply = W.server_handler(tmp_path)(CONN, _call(), notes.append)
    assert reply == _answer(7)
    assert [n["method"] for n in notes] == ["notifications/progress"]
    assert started == [(7, "lane", "shim:1:1", 0)]


def test_a_family_call_is_as_long_as_the_member_it_names(tmp_path, started):
    handle = W.server_handler(tmp_path)
    handle(CONN, _call(1, "ddflow_gate", action="run", id="T", gate="ci"), lambda _f: None)
    handle(CONN, _call(2, "ddflow_gate", action="status", id="T"), lambda _f: None)
    assert [s[0] for s in started] == [1]


def test_a_burst_beyond_the_cap_is_answered_busy_and_starts_nothing(tmp_path, monkeypatch):
    """The real `_offload` with the number this worker counted, so no process is started here."""
    real, free, counted = W._offload, threading.Event(), []

    def holds(srv, msg, send, busy):
        counted.append(busy)
        if busy >= MAX_WORKERS:
            return real(srv, msg, send, busy)
        thread = threading.Thread(target=lambda: (free.wait(30), send(_answer(msg["id"]))))
        thread.start()
        return thread

    monkeypatch.setattr(W, "_offload", holds)
    handle, replies = W.server_handler(tmp_path), {}
    calls = [
        threading.Thread(target=lambda n=n: replies.update({n: handle(CONN, _call(n), print)}))
        for n in range(MAX_WORKERS)
    ]
    try:
        for n, thread in enumerate(calls):
            thread.start()
            _until(lambda n=n: len(counted) > n, f"call {n} never reached _offload")
        over = handle(CONN, _call(99), print)
        assert over["id"] == 99 and "long calls are already running" in str(over["result"])
    finally:
        free.set()
        for thread in calls:
            if thread.ident is not None:
                thread.join(30)
    assert sorted(replies) == list(range(MAX_WORKERS)) and counted == [0, 1, 2, 3, 4]
    assert handle(CONN, _call(100), print) == _answer(100)  # the places are free again


def test_the_cap_counts_the_calls_a_replaced_worker_still_serves(tmp_path, started):
    """The shim swaps its worker under a live connection; the cap is the connection's."""
    shim = Shim(tmp_path, ["unused"])
    old, shim.worker = object(), object()
    assert shim.conn()["retiring_calls"] == 0
    shim.pending = {n: (n, True, "tools/call", old) for n in range(3)}
    shim.pending[9] = (9, True, "tools/call", shim.worker)  # the current worker counts its own
    assert shim.conn()["retiring_calls"] == 3
    W.server_handler(tmp_path)({**CONN, "retiring_calls": 3}, _call(), print)
    assert started[0][3] == 3


def test_a_call_the_protocol_check_refuses_costs_no_process(tmp_path, started):
    refused = _call(meta={protocol.META_VERSION: "1999-01-01"})
    reply = W.server_handler(tmp_path)(CONN, refused, print)
    assert reply["error"]["code"] == protocol.UNSUPPORTED_PROTOCOL_VERSION
    assert started == []


def test_a_modern_call_gets_a_modern_answer(tmp_path, started):
    meta = {protocol.META_VERSION: MODERN, protocol.META_CLIENT_CAPS: {}}
    reply = W.server_handler(tmp_path)(CONN, _call(meta=meta), print)
    assert reply == protocol.modernize("tools/call", _answer(7)) and len(started) == 1


def test_a_call_that_becomes_a_task_stays_in_the_worker(repo, started, monkeypatch):
    run_cli(repo, "init")
    monkeypatch.setattr(W._TASKS, "wants_worker_task", lambda srv, msg: True)
    reply = W.server_handler(repo)(CONN, _call(id="NOPE", gate="unit_tests"), print)
    assert started == [] and reply["id"] == 7
