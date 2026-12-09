"""Deferred MCP progress writer ordering and completion regressions."""

from __future__ import annotations

import json
import threading

from test_mcp_progress_every_call import _call

from ddflow.core.outcome import Outcome
from ddflow.surfaces import mcp
from ddflow.surfaces.tools import TOOLS


def test_deferred_frames_precede_a_later_direct_emit(repo):
    from ddflow.surfaces.mcp_heartbeat import ProgressSender

    first_started, release_first = threading.Event(), threading.Event()
    second_issued, release_second, writer_at_lock = (threading.Event() for _ in range(3))
    third_sent = threading.Event()
    delivered = []

    class PausingOutputLock:
        """Hold only the writer before it takes the real output lock, never a caller."""

        def __init__(self):
            self.actual = threading.Lock()

        def acquire(self, blocking=True, timeout=-1):
            if blocking and second_issued.is_set() and not release_second.is_set():
                writer_at_lock.set()
                assert release_second.wait(2)
            return self.actual.acquire(blocking)

        def release(self):
            self.actual.release()

        def __enter__(self):
            return self.acquire()

        def __exit__(self, *exc):
            self.release()

    def delivered_frame(frame):
        params = frame["params"]
        delivered.append((params["message"], params["progress"]))
        if params["message"] == "first":
            first_started.set()
            assert release_first.wait(2)
        elif params["message"] == "third":
            third_sent.set()

    sender = ProgressSender("ordered-worker", delivered_frame)
    sender._lock = PausingOutputLock()
    first_errors = []

    def run_first():
        try:
            sender("first")
        except BaseException as exc:
            first_errors.append(exc)

    first = threading.Thread(target=run_first, daemon=True)
    first.start()
    assert first_started.wait(2)
    second_issued.set()
    sender.relay(
        {
            "params": {
                "progressToken": "worker-local-counter",
                "message": "second",
                "progress": 90,
                "total": 99,
            }
        }
    )
    assert writer_at_lock.wait(2)
    release_first.set()
    first.join(2)
    assert not first.is_alive()
    assert first_errors == [], "direct emit must still be live behind the deferred writer gate"
    writer = sender._io_thread
    assert writer is not None and sender._deferred.maxsize == 1

    sender("third")

    assert delivered == [("first", 1)], "a live deferred writer must precede a direct emit"
    release_second.set()
    assert third_sent.wait(2)
    sender.cancel()
    writer.join(2)
    assert not writer.is_alive()
    assert delivered == [("first", 1), ("second", 2), ("third", 3)]


def test_deferred_writer_stops_after_ordered_delivery_and_completion(repo):
    from ddflow.surfaces.mcp_heartbeat import ProgressSender

    delivered = []
    first_started, release_first, deferred_sent = (threading.Event() for _ in range(3))

    def notify(frame):
        value = frame["params"]["progress"]
        if value == 1:
            first_started.set()
            assert release_first.wait(2)
        delivered.append(value)
        if value == 2:
            deferred_sent.set()

    srv = mcp.Server(repo, called_from=repo)
    srv.notify = notify
    request = _call(42, "ordered")
    calls = srv._progress_calls
    assert calls.begin(request, running=False)
    sender = calls.sender(request["params"])
    assert isinstance(sender, ProgressSender)
    calls.calls[calls.key(42)][1].stop()
    first = threading.Thread(target=lambda: sender("first"), daemon=True)
    first.start()
    assert first_started.wait(2)
    sender("second")
    writer = sender._io_thread
    assert writer is not None
    release_first.set()
    first.join(2)
    assert not first.is_alive()
    assert deferred_sent.wait(2)

    calls.end(request)
    writer.join(1)
    sender("after completion")
    assert not writer.is_alive()
    assert sender._io_thread in (None, writer), "terminal send must not start a replacement writer"
    assert delivered == [1, 2]


def test_refused_deferred_writer_drops_progress_without_escaping(monkeypatch):
    from ddflow.surfaces.mcp_heartbeat import ProgressSender

    def fail_start(_thread):
        raise RuntimeError("host refuses a thread")

    monkeypatch.setattr(threading.Thread, "start", fail_start)
    delivered = []
    sender = ProgressSender("bounded", delivered.append)
    sender._lock.acquire(False)
    try:
        assert sender("optional") is None
    finally:
        sender._lock.release()
    assert sender._io_thread is None
    assert sender._deferred.empty()
    assert delivered == []


def test_arbitrary_notification_failure_never_changes_tool_result(repo, monkeypatch):
    def tool(_repo, _args, _agent, on_progress):
        on_progress("best effort")
        return Outcome(kind="status", data={"text": "ok"})

    def broken_notify(_frame):
        raise LookupError("injected client output failure")

    monkeypatch.setitem(
        TOOLS,
        "ddflow_next",
        {**TOOLS["ddflow_next"], "wants_progress": True, "api": tool},
    )
    srv = mcp.Server(repo, called_from=repo)
    srv.notify = broken_notify
    response = srv.handle(_call(1, "fault"))
    assert response is not None
    assert response["result"]["isError"] is False
    assert json.loads(response["result"]["content"][0]["text"]) == {
        "schema": "next@1",
        "text": "ok",
    }


def test_queue_knob_bounds_what_a_call_retains(repo):
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text("[mcp]\nprogress_queue_max = 3\n")
    srv = mcp.Server(repo, called_from=repo)
    srv.notify = lambda frame: None
    request = _call(7, "knob")
    try:
        sender = srv._progress_calls.sender(request["params"])
        assert sender._deferred.maxsize == 3
    finally:
        srv._progress_calls.close()


def test_queue_knob_is_one_by_default_and_never_unbounded(repo):
    from ddflow.surfaces.mcp_heartbeat import ProgressSender

    srv = mcp.Server(repo, called_from=repo)
    srv.notify = lambda frame: None
    sender = srv._progress_calls.sender(_call(8, "dflt")["params"])
    assert sender._deferred.maxsize == 1
    srv._progress_calls.close()
    for bad in (0, -1, True):
        try:
            ProgressSender("t", lambda f: None, queue_maxsize=bad)
        except ValueError:
            continue
        raise AssertionError(f"queue_maxsize={bad!r} accepted")


def test_a_waiting_frame_is_queued_before_a_later_one_may_go_direct():
    """The wait-or-direct decision and the queueing are one step (no overtake)."""
    from ddflow.surfaces.mcp_heartbeat import ProgressSender

    gate, in_send = threading.Event(), threading.Event()
    got = []

    def send(frame):
        got.append(frame["params"]["message"])
        if frame["params"]["message"] == "a":
            in_send.set()
            assert gate.wait(3)

    sender = ProgressSender("t", send, queue_maxsize=8)
    first = threading.Thread(target=lambda: sender("a"), daemon=True)
    first.start()
    assert in_send.wait(3)
    sender("b")  # sink busy: must wait in the queue, behind "a"
    sender("c")  # a writer is live, so "c" cannot go direct either
    gate.set()
    first.join(3)
    writer = sender._io_thread
    if writer is not None:
        writer.join(3)
    assert got == ["a", "b", "c"]
