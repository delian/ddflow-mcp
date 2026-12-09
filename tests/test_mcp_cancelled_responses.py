"""Cancellation at client-visible response commitment and request-generation ownership."""

from __future__ import annotations

import json
import threading

import pytest
from test_mcp_progress_every_call import _call, _fast_progress, _Output

from ddflow.surfaces import mcp


def test_cancel_after_handle_but_before_reply_commit_suppresses_direct_answer(repo, monkeypatch):
    from ddflow.surfaces import mcp_heartbeat
    from ddflow.surfaces.mcp import _serve

    def capture_server(*args, **kwargs):
        server = mcp.Server(*args, **kwargs)
        real_handle = server.handle

        def handle(msg):
            reply = real_handle(msg)
            target = (msg.get("params") or {}).get("_meta") or {}
            if target.get("progressToken") == "answer" and "result" in reply:
                # Handle has returned; StdioServer.serve has not asked permission yet.
                reply_entered.set()
                server._progress_observe(
                    {
                        "jsonrpc": "2.0",
                        "method": "notifications/cancelled",
                        "params": {"requestId": 1},
                    }
                )
                assert cancellation_seen.wait(3)
            return reply

        server.handle = handle
        return server

    monkeypatch.setattr(_serve, "Server", capture_server)
    _fast_progress(repo)
    reply_entered = threading.Event()
    cancellation_seen = threading.Event()
    response_decided = threading.Event()
    real_permit = mcp_heartbeat.ProgressCalls.response_permitted
    real_cancel = mcp_heartbeat.ProgressCalls.cancel

    def observed_cancel(self, mid):
        real_cancel(self, mid)
        if mid == 1:
            cancellation_seen.set()

    def observed_permission(self, frame, msg=None):
        permitted = real_permit(self, frame, msg)
        target = ((msg or {}).get("params") or {}).get("_meta") or {}
        if target.get("progressToken") == "answer":
            response_decided.set()
        return permitted

    monkeypatch.setattr(mcp_heartbeat.ProgressCalls, "cancel", observed_cancel)
    monkeypatch.setattr(mcp_heartbeat.ProgressCalls, "response_permitted", observed_permission)
    out = _Output()

    def inputs():
        yield json.dumps(_call(1, "answer")) + "\n"
        assert reply_entered.wait(3)
        assert cancellation_seen.wait(3)
        assert response_decided.wait(3), "the old response is decided before the next ping"
        yield '{"jsonrpc":"2.0","id":1,"method":"ping"}\n'

    server = threading.Thread(
        target=mcp.serve,
        args=(repo,),
        kwargs={"stdin": inputs(), "stdout": out, "offload": False},
        daemon=True,
    )
    server.start()
    server.join(8)
    assert not server.is_alive()
    answers = [frame for frame in out.frames() if "id" in frame]
    assert answers == [{"jsonrpc": "2.0", "id": 1, "result": {}}]


def test_offloaded_response_commit_honors_late_cancel(repo, monkeypatch):
    from ddflow.surfaces import mcp_heartbeat
    from ddflow.surfaces.mcp import _serve

    server_instances = []

    def capture_server(*args, **kwargs):
        server = mcp.Server(*args, **kwargs)
        server_instances.append(server)
        return server

    monkeypatch.setattr(_serve, "Server", capture_server)
    _fast_progress(repo)
    reply_entered, cancelled_seen, response_decided = (threading.Event() for _ in range(3))
    real_cancel = mcp_heartbeat.ProgressCalls.cancel

    def observed_cancel(self, mid):
        real_cancel(self, mid)
        if mid == 1:
            cancelled_seen.set()

    class FinishedWorker:
        def is_alive(self):
            return False

        def join(self, timeout=None):
            pass

    def offload(srv, msg, send, busy):
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"isError": False}})
        return FinishedWorker()

    real_relay = mcp_heartbeat.ProgressCalls.relay

    def cancelled_relay(self, msg, frame):
        target = (msg.get("params") or {}).get("_meta") or {}
        if target.get("progressToken") == "offloaded" and "result" in frame:
            # The worker has returned its terminal result, before reply permission is checked.
            reply_entered.set()
            server_instances[0]._progress_observe(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/cancelled",
                    "params": {"requestId": 1},
                }
            )
            assert cancelled_seen.wait(3)
            permitted = real_relay(self, msg, frame)
            response_decided.set()
            return permitted
        return real_relay(self, msg, frame)

    monkeypatch.setattr(mcp_heartbeat.ProgressCalls, "cancel", observed_cancel)
    monkeypatch.setattr(mcp_heartbeat.ProgressCalls, "relay", cancelled_relay)
    monkeypatch.setattr(_serve, "_offload", offload)
    out = _Output()

    def inputs():
        yield (
            json.dumps(
                _call(
                    1,
                    "offloaded",
                    name="ddflow_ci",
                    arguments={"action": "run", "command": "true"},
                )
            )
            + "\n"
        )
        assert reply_entered.wait(3)
        assert cancelled_seen.wait(3)
        assert response_decided.wait(3), "old relay decision precedes the next ping"
        yield '{"jsonrpc":"2.0","id":1,"method":"ping"}\n'

    server = threading.Thread(
        target=mcp.serve,
        args=(repo,),
        kwargs={"stdin": inputs(), "stdout": out, "offload": True},
        daemon=True,
    )
    server.start()
    server.join(8)
    assert not server.is_alive()
    answers = [frame for frame in out.frames() if "id" in frame]
    assert answers == [{"jsonrpc": "2.0", "id": 1, "result": {}}]


def _assert_reply_write_owns_cancellation_lock(repo, monkeypatch, *, offloaded):
    from ddflow.surfaces import mcp_heartbeat
    from ddflow.surfaces.mcp import _serve

    transports = []
    real_stdio = _serve.StdioServer
    write_ownership = []

    def capture_stdio(*args, **kwargs):
        transport = real_stdio(*args, **kwargs)
        transport._write_lock = threading.RLock()  # expose output ownership to the probe
        real_write = transport._write

        def witnessed_write(text):
            if json.loads(text).get("id") == 1:
                write_ownership.append(transport._write_lock._is_owned())
            return real_write(text)

        transport._write = witnessed_write
        transports.append(transport)
        return transport

    monkeypatch.setattr(_serve, "StdioServer", capture_stdio)
    _fast_progress(repo)
    real_permit = mcp_heartbeat.ProgressCalls.response_permitted
    permitted_under_transport_lock = []

    def observed_permission(self, frame, msg=None):
        if frame.get("id") == 1:
            permitted_under_transport_lock.append(transports[0]._write_lock._is_owned())
        return real_permit(self, frame, msg)

    monkeypatch.setattr(mcp_heartbeat.ProgressCalls, "response_permitted", observed_permission)

    class FinishedWorker:
        def is_alive(self):
            return False

        def join(self, timeout=None):
            pass

    if offloaded:

        def offload(srv, msg, send, busy):
            send({"jsonrpc": "2.0", "id": msg["id"], "result": {"ok": True}})
            return FinishedWorker()

        monkeypatch.setattr(_serve, "_offload", offload)
    name = "ddflow_ci" if offloaded else "ddflow_next"
    arguments = {"action": "run", "command": "true"} if offloaded else {}
    request = _call(1, "commit-lock", name=name, arguments=arguments)
    out = _Output()
    mcp.serve(repo, stdin=iter([json.dumps(request) + "\n"]), stdout=out, offload=offloaded)
    assert [frame["id"] for frame in out.frames() if "id" in frame] == [1]
    assert permitted_under_transport_lock == [True], (
        "permission and terminal output must share one cancellation lock"
    )
    assert write_ownership == [True], "the client-visible write also runs under that lock"


def test_direct_reply_write_owns_cancellation_lock(repo, monkeypatch):
    _assert_reply_write_owns_cancellation_lock(repo, monkeypatch, offloaded=False)


def test_offloaded_reply_write_owns_cancellation_lock(repo, monkeypatch):
    _assert_reply_write_owns_cancellation_lock(repo, monkeypatch, offloaded=True)


def test_cancellation_reader_uses_the_transport_commit_lock(repo, monkeypatch):
    from ddflow.surfaces import mcp_heartbeat
    from ddflow.surfaces.mcp import _serve

    transports = []
    real_stdio = _serve.StdioServer

    def capture_stdio(*args, **kwargs):
        transport = real_stdio(*args, **kwargs)
        transport._lock = threading.RLock()
        transports.append(transport)
        return transport

    monkeypatch.setattr(_serve, "StdioServer", capture_stdio)
    _fast_progress(repo)
    cancelled = threading.Event()
    observed = []
    real_cancel = mcp_heartbeat.ProgressCalls.cancel

    def observed_cancel(self, mid):
        real_cancel(self, mid)
        if mid == 1:
            observed.append(transports[0]._lock._is_owned())
            cancelled.set()

    monkeypatch.setattr(mcp_heartbeat.ProgressCalls, "cancel", observed_cancel)
    request = _call(1, "cancel-commit-lock")
    cancel = {
        "jsonrpc": "2.0",
        "method": "notifications/cancelled",
        "params": {"requestId": 1},
    }
    out = _Output()
    reader = threading.Thread(
        target=mcp.serve,
        args=(repo,),
        kwargs={
            "stdin": iter([json.dumps(request) + "\n", json.dumps(cancel) + "\n"]),
            "stdout": out,
            "offload": False,
        },
        daemon=True,
    )
    try:
        reader.start()
        assert cancelled.wait(3), "read-ahead must observe the actual cancellation frame"
        reader.join(6)
    finally:
        cancelled.set()
        reader.join(2)
    assert not reader.is_alive()
    assert observed == [True], "read-ahead cancellation shares the terminal-response commit lock"
    assert not [frame for frame in out.frames() if "id" in frame]


@pytest.mark.parametrize("custom_writer", [False, True])
def test_waiting_for_output_does_not_block_cancellation_observation(custom_writer):
    from ddflow.adapters.mcp import StdioServer

    entered_write, release_write, cancelled = (
        threading.Event(),
        threading.Event(),
        threading.Event(),
    )
    publication_started, release_publication = threading.Event(), threading.Event()
    cancelled_after_publication = threading.Event()
    delivered, errors = [], []

    def publish(frame):
        publication_started.set()
        release_publication.wait()  # cleanup releases this actual, committed client-I/O gate
        delivered.append(frame)

    class GatedWriteLock:
        def __init__(self, lock):
            self.lock = lock

        def acquire(self):
            entered_write.set()
            release_write.wait()  # test cleanup always releases this deterministic gate
            return self.lock.acquire()

        def release(self):
            self.lock.release()

        def __enter__(self):
            self.acquire()

        def __exit__(self, *_exc):
            self.release()

    transport = StdioServer(write=publish)
    owned_output = transport._write_lock
    assert owned_output.acquire()
    transport._write_lock = GatedWriteLock(owned_output)

    def emit():
        try:
            transport._permitted_notify(
                {"jsonrpc": "2.0", "id": 2, "result": {}},
                None,
                lambda _frame, _message: True,
                notify=publish if custom_writer else None,
            )
        except BaseException as exc:
            errors.append(exc)

    def observe_cancel(marked):
        try:
            transport._observe_incoming(
                {"jsonrpc": "2.0", "method": "notifications/cancelled"},
                lambda _message: marked.set(),
            )
        except BaseException as exc:
            errors.append(exc)

    writer = threading.Thread(target=emit, daemon=True)
    reader = threading.Thread(target=observe_cancel, args=(cancelled,), daemon=True)
    after = threading.Thread(
        target=observe_cancel, args=(cancelled_after_publication,), daemon=True
    )
    output_released = False
    try:
        writer.start()
        assert entered_write.wait(2), "the writer is contending for output ownership"
        reader.start()
        assert cancelled.wait(2), "a writer awaiting output must not hold cancellation state"
        release_write.set()
        owned_output.release()
        output_released = True
        assert publication_started.wait(2), "the committed write has reached actual client I/O"
        after.start()
        assert cancelled_after_publication.wait(2), "client I/O must not hold cancellation state"
    finally:
        release_write.set()
        release_publication.set()
        if not output_released:
            owned_output.release()
        for thread in (writer, reader, after):
            if thread.ident is not None:
                thread.join(2)

    assert errors == []
    assert not writer.is_alive() and not reader.is_alive() and not after.is_alive()
    assert len(delivered) == 1, "the committed output completes once output ownership resumes"


def test_late_cancel_after_end_drops_only_that_answer(repo):
    srv = mcp.Server(repo, called_from=repo)
    calls = srv._progress_calls
    request = _call(1, "completed")
    other = _call(2, "other")
    reply = {"jsonrpc": "2.0", "id": 1, "result": {"isError": False}}
    other_reply = {"jsonrpc": "2.0", "id": 2, "result": {"isError": False}}
    try:
        # positive control: with no cancel, an ended call's answer is permitted
        assert calls.begin(other, running=True)
        assert not calls.end(other)
        assert calls.response_permitted(other_reply, other)
        assert calls.begin(other, running=True) and not calls.end(other)  # re-armed, pending
        assert calls.begin(request, running=True)
        assert not calls.end(request)
        calls.cancel(1)
        assert not calls.response_permitted(reply, request)
        assert calls.response_permitted(reply, request), "the decision is spent once"
        # the other request, still awaiting its answer, is untouched by cancel(1)
        assert calls.response_permitted(other_reply, other)
        calls.cancel(314159)  # unknown id: no tombstone
        assert calls.response_permitted({"jsonrpc": "2.0", "id": 314159, "result": {}}, request)
        assert not calls.late_cancelled and not calls.awaiting
    finally:
        calls.close()
