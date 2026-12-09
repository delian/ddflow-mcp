"""MCP shim response cancellation and failure-before-commit regressions."""

from __future__ import annotations

import io
import json
import threading

import pytest


def test_cancel_after_pending_removal_but_before_reply_commit_suppresses_response(repo):
    from ddflow.mcpshim.responses import expect_client_response
    from ddflow.mcpshim.shim import Shim

    shim = Shim(repo, ["unused"])
    worker = object()
    shim.pending[1] = (17, True, "tools/call", worker)
    expect_client_response(shim, 17, 1)
    at_commit, continue_response = threading.Event(), threading.Event()

    class CommitGate:
        def __init__(self, original):
            self.original = original
            self.owner = None
            self.triggered = False

        def __enter__(self):
            if not self.triggered and threading.current_thread() is self.owner:
                self.triggered = True
                at_commit.set()
                continue_response.wait()  # main finally releases this intentional admission gate
            self.original.acquire()
            return self

        def __exit__(self, *args):
            self.original.release()

        def notify_all(self):
            self.original.notify_all()

    commit_gate = CommitGate(shim.out_lock)
    shim.out_lock = commit_gate
    written = []
    shim.write = written.append
    errors = []

    def response():
        try:
            shim.on_frame(worker, {"t": "res", "id": 1, "msg": {"result": {"ok": True}}})
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=response, daemon=True)
    commit_gate.owner = thread
    try:
        thread.start()
        assert at_commit.wait(5)
        shim.cancel({"requestId": 17})
        continue_response.set()
        thread.join(2)
    finally:
        continue_response.set()
        if thread.ident is not None:
            thread.join(2)
    assert errors == [] and not thread.is_alive()
    assert written == [], "cancel before the client-visible reply commit suppresses the response"
    assert shim._cancelled_completed_clients == {}, "terminal denial retires its pending state"
    assert shim._awaiting_client_replies == {}
    for cid in (990, 991, 992, 17):
        shim.cancel({"requestId": cid})
    assert not shim._cancelled_completed_clients and not shim._awaiting_client_replies, (
        "unknown and committed cancellations cannot accumulate pending-reply state"
    )


def test_commit_client_response_cleans_failed_write_state(repo):
    from ddflow.mcpshim.responses import commit_client_response, expect_client_response
    from ddflow.mcpshim.shim import Shim

    shim = Shim(repo, ["unused"])
    worker = object()
    shim.pending[1] = (42, True, "tools/call", worker)
    expect_client_response(shim, 42, 1)
    shim.write = lambda reply: (_ for _ in ()).throw(BrokenPipeError("client disconnected"))

    with pytest.raises(BrokenPipeError):
        commit_client_response(shim, 42, 1, {"jsonrpc": "2.0", "id": 42, "result": {}}, True)

    assert 1 not in shim._committed_client_responses, (
        "a failed write must not remain an authorized pending response"
    )
    assert shim.pending[1] == (42, True, "tools/call", worker), (
        "an undelivered reply remains owned, rather than being discarded as completed"
    )
    assert shim._awaiting_client_replies == {}
    assert shim._cancelled_completed_clients == {}


def test_notification_permission_and_write_share_out_lock_without_holding_cancellation_lock(
    repo, monkeypatch
):
    from ddflow.mcpshim.shim import Shim

    shim = Shim(repo, ["unused"])
    worker = object()
    worker_context = {"release": threading.Event(), "entered": threading.Event()}
    written = []
    shim.pending[1] = (42, True, "tools/call", worker)

    def blocked_write(frame):
        assert shim.out_lock._is_owned(), "notification permission and write must share out_lock"
        assert not shim.cv._is_owned(), "client I/O must not hold the cancellation lock"
        worker_context["entered"].set()
        worker_context["release"].wait()
        written.append(frame)

    monkeypatch.setattr(shim, "write", blocked_write)
    server = threading.Thread(
        target=lambda: shim.on_frame(
            worker,
            {
                "t": "note",
                "id": 1,
                "msg": {
                    "jsonrpc": "2.0",
                    "method": "notifications/progress",
                    "params": {"progressToken": "p"},
                },
            },
        ),
        daemon=True,
    )
    cancelling = None
    try:
        server.start()
        assert worker_context["entered"].wait(2), "the write must be backpressured"
        cancelling = threading.Thread(
            target=lambda: (shim.cancel({"requestId": 42}), worker_context["cancelled"].set()),
            daemon=True,
        )
        worker_context["cancelled"] = threading.Event()
        cancelling.start()
        cancelling.join(2)
        assert not cancelling.is_alive(), "cancellation must not wait on the output writer"
    finally:
        worker_context["release"].set()
        if server.ident is not None:
            server.join(2)
        if cancelling is not None and cancelling.ident is not None:
            cancelling.join(2)
    assert not server.is_alive() and not cancelling.is_alive()
    assert written, "the already-authorized notification may complete after cancellation"
    assert written[0]["method"] == "notifications/progress"


def test_older_shim_generation_cannot_clear_newer_response_cancel(repo, monkeypatch):
    from ddflow.mcpshim.shim import Shim

    class Worker:
        dead = False

        def send(self, frame):
            return True

    first, second = Worker(), Worker()
    shim = Shim(repo, ["unused"])
    for worker in (first, second):
        monkeypatch.setattr(shim, "ensure_worker", lambda w=worker: (w, None))
        shim.forward(
            {"method": "tools/call", "id": 17, "params": {}, "jsonrpc": "2.0"},
            17,
            True,
            "tools/call",
        )
    shim.pending[1] = (17, False, "tools/call", first)  # canceled A before finishing
    at_commit, continue_response = threading.Event(), threading.Event()

    class CommitGate:
        def __init__(self, original):
            self.original = original
            self.owner = None
            self.triggered = False

        def __enter__(self):
            if not self.triggered and threading.current_thread() is self.owner:
                self.triggered = True
                at_commit.set()
                continue_response.wait()  # main finally releases this intentional admission gate
            self.original.acquire()
            return self

        def __exit__(self, *args):
            self.original.release()

        def notify_all(self):
            self.original.notify_all()

    commit_gate = CommitGate(shim.out_lock)
    shim.out_lock = commit_gate
    written = []
    shim.write = written.append
    errors = []

    def second_response():
        try:
            shim.on_frame(second, {"t": "res", "id": 2, "msg": {"result": {"ok": True}}})
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=second_response, daemon=True)
    commit_gate.owner = thread
    try:
        thread.start()
        assert at_commit.wait(5), "B must be inside its commit gate before A retires"
        shim.cancel({"requestId": 17})  # cancel B before A's retirement, never afterward
        shim.on_frame(first, {"t": "res", "id": 1, "msg": {"result": {"ok": True}}})
        assert shim.pending == {}  # both terminal responses have released pending ownership
        continue_response.set()
        thread.join(2)
    finally:
        continue_response.set()
        if thread.ident is not None:
            thread.join(2)
    assert errors == [] and not thread.is_alive()
    assert written == [], "finishing old A cannot erase B's cancellation before its commit"
    assert shim._cancelled_completed_clients == {} and shim._awaiting_client_replies == {}


def test_worker_lost_reply_honors_cancel_after_orphan_removal(repo):
    from types import SimpleNamespace

    from ddflow.mcpshim.responses import expect_client_response
    from ddflow.mcpshim.shim import Shim

    shim = Shim(repo, ["unused"])
    written = []
    shim.write = written.append

    class CancelBeforeReady(threading.Event):
        def set(self):
            assert shim.pending == {}, "the worker's orphan has already been removed"
            cancelling = threading.Thread(
                target=shim.cancel,
                args=({"requestId": 42},),
                daemon=True,
            )
            try:
                cancelling.start()
                if cancelling.ident is not None:
                    cancelling.join(2)
                assert not cancelling.is_alive(), (
                    "cancellation completes before the loss-frame loop"
                )
                assert 1 in shim._cancelled_completed_clients.get(42, set())
            finally:
                super().set()
                if cancelling.ident is not None:
                    cancelling.join(2)

    worker = SimpleNamespace(dead=False, ready=CancelBeforeReady())
    shim.pending[1] = (42, True, "tools/call", worker)
    expect_client_response(shim, 42, 1)

    shim.on_exit(worker)

    assert worker.dead and worker.ready.is_set()
    assert written == [], "cancellation after orphan removal must win over the loss reply"
    assert shim._cancelled_completed_clients == {}
    assert shim._awaiting_client_replies == {}


def test_cancel_during_blocked_worker_loss_write_still_reaches_reader(repo, monkeypatch):
    from ddflow.mcpshim.responses import expect_client_response
    from ddflow.mcpshim.shim import Shim

    shim = Shim(repo, ["unused"])
    entered = threading.Event()
    release = threading.Event()
    written = []

    class BlockingOutput:
        def write(self, text):
            if not entered.is_set():
                entered.set()
                release.wait()  # keep output blocked until the cancellation probe completes
            written.append(text)

        def flush(self):
            pass

    worker = type(
        "Worker",
        (),
        {
            "dead": False,
            "ready": threading.Event(),
            "is_alive": lambda self: False,
            "close": lambda self: None,
        },
    )()
    shim.worker = worker
    shim.pending[1] = (42, True, "tools/call", worker)
    expect_client_response(shim, 42, 1)
    out = BlockingOutput()
    shim.out = out  # establish writer ownership independent of serve-loop startup
    drained = threading.Event()
    original_cancel = shim.cancel

    def observed_cancel(params):
        original_cancel(params)
        drained.set()

    monkeypatch.setattr(shim, "cancel", observed_cancel)
    loser = threading.Thread(target=shim.on_exit, args=(worker,), daemon=True)
    reader = None
    try:
        loser.start()
        assert entered.wait(3)
        reader = threading.Thread(
            target=shim.run,
            args=(
                io.StringIO(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "method": "notifications/cancelled",
                            "params": {"requestId": 42},
                        }
                    )
                    + "\n"
                ),
                out,
            ),
            daemon=True,
        )
        reader.start()
        assert drained.wait(2), (
            "a canceled client can be read while its reply is blocked by pipe backpressure"
        )
        assert 1 in shim._committed_client_responses, (
            "this reply was already committed before the block"
        )
        assert not shim._cancelled_completed_clients, (
            "a committed emission is not canceled retroactively"
        )
    finally:
        release.set()
        if loser.ident is not None:
            loser.join(3)
        if reader is not None and reader.ident is not None:
            reader.join(3)
    assert not loser.is_alive() and not reader.is_alive()
    assert len(written) == 1 and "error" in json.loads(written[0])
    assert not shim._committed_client_responses


def test_worker_lost_reply_tolerates_unhashable_client_id(repo):
    from types import SimpleNamespace

    from ddflow.mcpshim.responses import expect_client_response
    from ddflow.mcpshim.shim import Shim

    shim = Shim(repo, ["unused"])
    written = []
    shim.write = written.append
    client_id = {"not": ["hashable"]}
    worker = SimpleNamespace(dead=False, ready=threading.Event())
    shim.pending[1] = (client_id, True, "tools/call", worker)
    expect_client_response(shim, client_id, 1)  # tolerated; malformed ids have no generation map

    shim.on_exit(worker)

    assert worker.dead and worker.ready.is_set()
    assert not shim.pending
    assert len(written) == 1 and written[0]["id"] == client_id
    assert "error" in written[0], (
        "worker loss still produces its client error, rather than a TypeError"
    )
    assert shim._cancelled_completed_clients == {}
    assert shim._awaiting_client_replies == {}


def test_fast_worker_failure_honours_cancel_before_reply_commit(repo, monkeypatch):
    from types import SimpleNamespace

    from ddflow.mcpshim import responses
    from ddflow.mcpshim.shim import Shim

    shim = Shim(repo, ["unused"])
    shim.ensure_worker = lambda: (
        SimpleNamespace(dead=True),
        {"error": True, "restart_agent": True},
    )
    written = []
    shim.write = written.append
    client_id = 7
    registered = threading.Event()
    real_commit = responses.commit_client_response

    def cancel_before_commit(shim_obj, cid, rid, reply, has_id):
        registered.set()
        shim_obj.cancel({"requestId": cid})
        return real_commit(shim_obj, cid, rid, reply, has_id)

    monkeypatch.setattr("ddflow.mcpshim.shim.commit_client_response", cancel_before_commit)
    shim.forward(
        {"jsonrpc": "2.0", "id": client_id, "method": "tools/call", "params": {}},
        client_id,
        True,
        "tools/call",
    )
    assert registered.is_set()
    assert shim._cancelled_completed_clients == {}
    assert shim._awaiting_client_replies == {}
    assert shim._committed_client_responses == set()
    assert written == []


@pytest.mark.parametrize("dead_before_lock", [False, True])
def test_worker_loss_during_forward_still_returns_a_terminal_reply(
    repo, monkeypatch, dead_before_lock
):
    from types import SimpleNamespace

    from ddflow.mcpshim.shim import Shim

    shim = Shim(repo, ["unused"])
    worker = SimpleNamespace()
    worker.dead = False

    def send(_frame):
        worker.dead = True
        return False

    worker.send = send
    worker.kill = lambda: None
    monkeypatch.setattr(shim, "ensure_worker", lambda: (worker, None))
    if dead_before_lock:
        lock = shim.lock

        class ExitBeforeRegistration:
            def __enter__(self):
                worker.dead = True
                return lock.__enter__()

            def __exit__(self, *args):
                return lock.__exit__(*args)

        monkeypatch.setattr(shim, "lock", ExitBeforeRegistration())
    written = []
    shim.write = written.append

    shim.forward(
        {"jsonrpc": "2.0", "id": 36, "method": "tools/call", "params": {}},
        36,
        True,
        "tools/call",
    )

    assert len(written) == 1, "a failed worker must get a terminal client error, not an orphan"
    assert written[0]["id"] == 36 and "error" in written[0]
    assert shim.pending == {}
    assert shim._awaiting_client_replies == {}
