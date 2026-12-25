"""MCP 2026-07-28 progress for every tokened tools/call, including a queued one.

A request opts in with ``params._meta.progressToken``; each notification carries the
same token as ``params.progressToken`` (the schema has no separate relatedRequestID).
Progress is best-effort delivery, not a promise that every client's hard deadline moves.
"""

from __future__ import annotations

import io
import json
import threading
import time
from collections.abc import Callable

import pytest

from ddflow.core.outcome import Outcome
from ddflow.surfaces import mcp
from ddflow.surfaces.tools import TOOLS


class _Output(io.StringIO):
    """A StringIO that a test can read while the server's writer thread is active."""

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()

    def write(self, text: str) -> int:
        with self._lock:
            return super().write(text)

    def frames(self) -> list[dict]:
        with self._lock:
            raw = self.getvalue()
        return [json.loads(line) for line in raw.splitlines() if line.strip()]


def _call(mid: int, token: str, *, name: str = "ddflow_next", arguments=None) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": mid,
        "method": "tools/call",
        "params": {
            "name": name,
            "arguments": arguments or {},
            "_meta": {"progressToken": token},
        },
    }


def _beats(frames: list[dict], token: str) -> list[dict]:
    return [
        frame
        for frame in frames
        if frame.get("method") == "notifications/progress"
        and frame.get("params", {}).get("progressToken") == token
    ]


def _assert_increasing(beats: list[dict]) -> None:
    values = [beat["params"]["progress"] for beat in beats]
    assert values == sorted(set(values)), values


#: How long a wait may take before it is a failure. Every wait ends as soon as what it waits for is
#: there, so this is no speed the host must keep: an offloaded call starts a whole interpreter, and
#: under the whole suite that alone took more than the 8 s once allowed (Bc7551d88de).
LONG_S = 120.0


def _wait_for(predicate: Callable[[], bool], seconds: float = LONG_S) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _fast_progress(repo) -> None:
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text(
        '[mcp]\nprogress_s = 0.05\n[ci]\ncommand = "true"\n'
    )


def _slow_next(monkeypatch, started: threading.Event, release: threading.Event, calls: list):
    def slow(repo_, args, agent):
        calls.append(args)
        if len(calls) == 1:
            started.set()
            if not release.wait(LONG_S):
                raise RuntimeError("test did not release the slow call")
        return Outcome(kind="status", data={"text": "ok"})

    monkeypatch.setitem(TOOLS, "ddflow_next", {**TOOLS["ddflow_next"], "api": slow})


def test_read_ahead_backpressure_is_a_bounded_configurable_queue(repo, monkeypatch):
    from ddflow.config import _KNOB_CHECKS
    from ddflow.surfaces.mcp import _serve

    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text(
        '[mcp]\nprogress_s = 0.05\nread_ahead_max = 3\n[ci]\ncommand = "true"\n'
    )
    seen = {}
    real = _serve._ObservedLines

    class Captured(real):
        def __init__(self, lines, observe, limit):
            seen["limit"] = limit
            super().__init__(lines, observe, limit)

    monkeypatch.setattr(_serve, "_ObservedLines", Captured)
    _serve.serve(repo, stdin=io.StringIO(""), stdout=_Output(), offload=False)
    assert seen == {"limit": 3}, "serve passes the configured read_ahead_max"
    assert _KNOB_CHECKS["mcp.read_ahead_max"](0)
    assert not _KNOB_CHECKS["mcp.read_ahead_max"](1)
    # The bound is real, not just passed along: one slot, so the second line waits.
    lines = real(["a\n", "b\n", "c\n"], lambda msg: None, 1)
    assert lines.queue.maxsize == 1
    lines.close()


def test_a_slow_non_offloaded_call_sends_progress(repo, monkeypatch):
    _fast_progress(repo)
    spec = {
        **TOOLS["ddflow_next"],
        "api": lambda *a: (time.sleep(0.24), Outcome(kind="status", data={"text": "ok"}))[1],
    }
    monkeypatch.setitem(TOOLS, "ddflow_next", spec)
    srv = mcp.Server(repo, called_from=repo)
    sent: list[dict] = []
    srv.notify = sent.append

    reply = srv.handle(_call(1, "active"))

    beats = _beats(sent, "active")
    assert len(beats) >= 2, (reply, sent)
    _assert_increasing(beats)
    assert all("running" in beat["params"]["message"] for beat in beats)


def test_a_separately_queued_call_beats_before_the_slow_call_finishes(repo, monkeypatch):
    """This is read-side backpressure, not two completion replies polled at the end."""
    _fast_progress(repo)
    started, release = threading.Event(), threading.Event()
    calls: list = []
    _slow_next(monkeypatch, started, release, calls)
    inp = io.StringIO(
        "\n".join(json.dumps(_call(i, t)) for i, t in [(1, "slow"), (2, "queued")]) + "\n"
    )
    out = _Output()
    server = threading.Thread(
        target=mcp.serve,
        args=(repo,),
        kwargs={"stdin": inp, "stdout": out, "offload": False},
        daemon=True,
    )
    server.start()
    try:
        assert started.wait(LONG_S)
        assert _wait_for(lambda: _beats(out.frames(), "slow") and _beats(out.frames(), "queued")), (
            out.frames()
        )
        assert calls == [{}], "the queued call must still be waiting, not running concurrently"
        assert any("queued" in b["params"]["message"] for b in _beats(out.frames(), "queued"))
    finally:
        release.set()
        server.join(LONG_S)

    assert not server.is_alive()
    frames = out.frames()
    assert [frame["id"] for frame in frames if "id" in frame] == [1, 2]
    for token in ("slow", "queued"):
        _assert_increasing(_beats(frames, token))


def test_offload_proxy_renumbers_queued_and_worker_progress_as_one_stream(repo, monkeypatch):
    """A queued parent heartbeat and the worker's heartbeat must not both restart at one."""
    _fast_progress(repo)
    started, release = threading.Event(), threading.Event()
    calls: list = []
    _slow_next(monkeypatch, started, release, calls)
    ci = _call(
        2, "offloaded", name="ddflow_ci", arguments={"action": "run", "command": "sleep 0.2"}
    )
    inp = io.StringIO(json.dumps(_call(1, "slow")) + "\n" + json.dumps(ci) + "\n")
    out = _Output()
    server = threading.Thread(
        target=mcp.serve,
        args=(repo,),
        kwargs={"stdin": inp, "stdout": out, "offload": True},
        daemon=True,
    )
    server.start()
    try:
        assert started.wait(LONG_S)
        assert _wait_for(
            lambda: any(
                "queued" in b["params"]["message"] for b in _beats(out.frames(), "offloaded")
            )
        ), out.frames()
    finally:
        release.set()
        server.join(LONG_S)

    assert not server.is_alive()
    beats = _beats(out.frames(), "offloaded")
    assert len(beats) >= 2
    _assert_increasing(beats)
    assert [frame["id"] for frame in out.frames() if "id" in frame] == [1, 2]


def test_queued_cancellation_skips_work_and_suppresses_a_late_answer(repo, monkeypatch):
    _fast_progress(repo)
    started, release = threading.Event(), threading.Event()
    calls: list = []
    _slow_next(monkeypatch, started, release, calls)
    cancel = {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2}}
    ping = {"jsonrpc": "2.0", "id": 3, "method": "ping"}
    messages = [_call(1, "running"), _call(2, "cancelled"), cancel, ping]
    inp = io.StringIO("\n".join(json.dumps(message) for message in messages) + "\n")
    out = _Output()
    server = threading.Thread(
        target=mcp.serve,
        args=(repo,),
        kwargs={"stdin": inp, "stdout": out, "offload": False},
        daemon=True,
    )
    server.start()
    try:
        assert started.wait(LONG_S)
        # Cancellation may legitimately win before the cancelled call's first interval.
        assert _wait_for(lambda: _beats(out.frames(), "running")), out.frames()
    finally:
        release.set()
        server.join(LONG_S)

    assert not server.is_alive()
    assert len(calls) == 1, "a call cancelled while queued must never start"
    assert [frame["id"] for frame in out.frames() if "id" in frame] == [1, 3]
    assert all(
        i < next(j for j, f in enumerate(out.frames()) if f.get("id") == 3)
        for i, f in enumerate(out.frames())
        if f.get("method") == "notifications/progress"
    )


def test_an_internal_error_finishes_progress_and_does_not_break_the_next_request(repo, monkeypatch):
    _fast_progress(repo)

    def broken(*a):
        time.sleep(0.12)
        raise RuntimeError("deliberate test failure")

    monkeypatch.setitem(TOOLS, "ddflow_next", {**TOOLS["ddflow_next"], "api": broken})
    ping = {"jsonrpc": "2.0", "id": 2, "method": "ping"}
    inp = io.StringIO(json.dumps(_call(1, "broken")) + "\n" + json.dumps(ping) + "\n")
    out = _Output()
    mcp.serve(repo, stdin=inp, stdout=out, offload=False)

    frames = out.frames()
    error = next(i for i, frame in enumerate(frames) if frame.get("id") == 1)
    assert frames[error]["error"]["code"] == -32603
    assert frames[-1] == {"jsonrpc": "2.0", "id": 2, "result": {}}
    beats = _beats(frames, "broken")
    assert beats
    assert all(
        i < error
        for i, frame in enumerate(frames)
        if frame.get("method") == "notifications/progress"
    )
    _assert_increasing(beats)


def test_a_finished_or_failed_direct_call_does_not_leak_its_sender(repo, monkeypatch):
    _fast_progress(repo)
    srv = mcp.Server(repo, called_from=repo)
    sent: list[dict] = []
    srv.notify = sent.append

    def fail(*a):
        time.sleep(0.06)
        raise RuntimeError("first call")

    monkeypatch.setitem(TOOLS, "ddflow_next", {**TOOLS["ddflow_next"], "api": fail})
    with pytest.raises(RuntimeError, match="first call"):
        srv.handle(_call(1, "reused"))
    assert _beats(sent, "reused"), "a sender existed and beat while the failing call ran"
    assert srv._says == {}
    settled = len(sent)
    time.sleep(0.2)  # several intervals: a leaked beat loop would keep writing
    assert len(sent) == settled, "delivery stops when the failing call ends"

    monkeypatch.setitem(
        TOOLS,
        "ddflow_next",
        {**TOOLS["ddflow_next"], "api": lambda *a: Outcome(kind="status", data={"text": "ok"})},
    )
    srv.handle(_call(2, "reused"))
    assert srv._says == {}
    settled = len(sent)
    time.sleep(0.2)
    assert len(sent) == settled, "delivery stops after a successful call too"


def test_unavailable_notification_delivery_does_not_change_the_tool_result(repo, monkeypatch):
    """Best effort only: this does not assert that a client deadline is extended."""
    _fast_progress(repo)
    monkeypatch.setitem(
        TOOLS,
        "ddflow_next",
        {
            **TOOLS["ddflow_next"],
            "api": lambda *a: (time.sleep(0.12), Outcome(kind="status", data={"text": "ok"}))[1],
        },
    )
    srv = mcp.Server(repo, called_from=repo)

    attempts = []

    def unavailable(frame):
        attempts.append(frame)
        raise OSError("client stream closed")

    srv.notify = unavailable
    reply = srv.handle(_call(1, "closed"))
    assert attempts, "delivery was attempted and refused, which is what this test is about"
    assert reply["id"] == 1
    assert "error" not in reply
    assert not reply["result"].get("isError")


def test_no_token_or_no_transport_means_no_background_progress(repo, monkeypatch):
    _fast_progress(repo)
    monkeypatch.setitem(
        TOOLS,
        "ddflow_next",
        {
            **TOOLS["ddflow_next"],
            "api": lambda *a: (time.sleep(0.12), Outcome(kind="status", data={"text": "ok"}))[1],
        },
    )
    srv = mcp.Server(repo, called_from=repo)
    sent: list[dict] = []
    srv.notify = sent.append
    request = _call(1, "unused")
    del request["params"]["_meta"]["progressToken"]
    srv.handle(request)
    assert sent == []

    bare = mcp.Server(repo, called_from=repo)  # bare handle / in-process proxy has no notify
    started = []
    real_start = threading.Thread.start
    monkeypatch.setattr(
        threading.Thread, "start", lambda self: (started.append(self.name), real_start(self))
    )
    bare.handle(_call(2, "not-deliverable"))
    assert bare._says == {}
    assert not [n for n in started if "heartbeat" in n.lower()], "no emitter thread was started"
    assert bare._progress({"_meta": {"progressToken": "x"}}) is None, "no transport, no sender"


@pytest.mark.parametrize("token", [True, ["token"], {"token": 1}, float("inf"), float("nan")])
def test_nonconforming_progress_tokens_do_not_start_an_emitter(repo, token):
    # MCP ProgressToken is `string | number`: booleans, containers and non-finite numbers are not.
    srv = mcp.Server(repo, called_from=repo)
    srv.notify = lambda frame: None
    assert srv._progress({"_meta": {"progressToken": token}}) is None


@pytest.mark.parametrize("token", [1.5, 2.0, 7, "t"])
def test_any_string_or_finite_number_is_a_progress_token(repo, token):
    srv = mcp.Server(repo, called_from=repo)
    srv.notify = lambda frame: None
    assert srv._progress({"_meta": {"progressToken": token}}) is not None


def test_a_cancel_of_an_unknown_or_finished_id_is_not_kept_and_the_id_can_be_reused(repo):
    srv = mcp.Server(repo, called_from=repo)
    srv.notify = lambda frame: None
    calls = srv._progress_calls
    calls.cancel(99)  # never seen
    assert not calls.cancelled
    request = _call(5, "a")
    assert calls.begin(request, running=True)
    assert calls.end(request) is False
    calls.cancel(5)  # late cancel of a finished call
    assert not calls.cancelled
    assert calls.begin(_call(5, "b"), running=True), "a reused id is a new request"
    calls.close()


def test_idle_is_false_while_the_reader_carries_a_line(repo):
    from ddflow.surfaces.mcp import _serve

    gate, seen = threading.Event(), threading.Event()

    class Source:
        def __iter__(self):
            yield '{"jsonrpc":"2.0","id":1,"method":"ping"}\n'

        def idle(self):
            return True

    def slow_observe(msg):
        seen.set()
        gate.wait(LONG_S)

    lines = _serve._ObservedLines(Source(), slow_observe, 4)
    assert seen.wait(LONG_S)
    assert lines.idle() is False, "a pulled but unqueued request is not drained input"
    gate.set()
    assert next(iter(lines)).startswith("{")
    assert lines.idle() is True, "once delivered and the descriptor is drained it is idle"


def test_a_cancel_of_a_call_still_queued_behind_a_slow_one_is_kept(repo):
    srv = mcp.Server(repo, called_from=repo)
    sent: list[dict] = []
    srv.notify = sent.append
    calls = srv._progress_calls
    queued = _call(7, "q")
    srv._progress_observe(queued)  # the reader sees it long before the handler does
    srv._progress_observe({"method": "notifications/cancelled", "params": {"requestId": 7}})
    assert calls.begin(queued, running=True) is False, "the abandoned call is not executed"
    assert srv.handle(queued) is None, "the handler answers nothing for a cancelled call"
    assert not calls.cancelled and not calls.inflight and not calls.calls, "nothing is left behind"
    quiet = len(sent)
    time.sleep(0.2)
    assert len(sent) == quiet, "a cancelled queued call goes quiet"
    calls.close()


@pytest.mark.parametrize("exc", [RecursionError, UnicodeDecodeError])
def test_a_line_json_cannot_parse_is_still_delivered_to_the_handler(repo, monkeypatch, exc):
    from ddflow.surfaces.mcp import _serve

    attempts = []

    def boom(raw):
        attempts.append(raw)
        if exc is UnicodeDecodeError:
            raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")
        raise RecursionError("too deep")

    monkeypatch.setattr(_serve.json, "loads", boom)
    lines = _serve._ObservedLines(["{}\n", "{}\n"], lambda msg: None, 4)
    assert list(lines) == ["{}\n", "{}\n"], "the reader never stops on a line it cannot observe"
    assert len(attempts) == 2, "the failing parse really was attempted for both lines"


def test_a_reader_blocked_on_a_full_queue_ends_when_the_consumer_closes(repo):
    from ddflow.surfaces.mcp import _serve

    lines = _serve._ObservedLines(["a\n", "b\n", "c\n"], lambda msg: None, 1)
    assert next(iter(lines)) == "a\n"  # then the consumer stops draining
    assert _wait_for(lambda: lines.pulled == 3), "the reader is now blocked on the full queue"
    assert lines.thread.is_alive(), "it is blocked on the bounded queue, not finished"
    lines.close()
    lines.thread.join(LONG_S)
    assert not lines.thread.is_alive()
    lines.thread.join(LONG_S)
    assert not lines.thread.is_alive(), "the reader must not hang on a queue nobody drains"


def test_an_offloaded_call_cancelled_while_queued_never_starts_a_worker(repo, monkeypatch):
    from importlib import import_module

    _fast_progress(repo)
    offload_module = import_module("ddflow.surfaces.mcp._offload")
    serve_module = import_module("ddflow.surfaces.mcp._serve")
    spawned: list = []
    monkeypatch.setattr(serve_module, "_offload", lambda *a, **k: spawned.append(a) or None)
    assert offload_module is not None
    started, release = threading.Event(), threading.Event()
    calls: list = []
    _slow_next(monkeypatch, started, release, calls)
    ci = _call(2, "off", name="ddflow_ci", arguments={"action": "run", "command": "true"})
    cancel = {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2}}
    ping = {"jsonrpc": "2.0", "id": 3, "method": "ping"}
    messages = [_call(1, "running"), ci, cancel, ping]
    inp = io.StringIO("\n".join(json.dumps(m) for m in messages) + "\n")
    out = _Output()
    server = threading.Thread(
        target=mcp.serve,
        args=(repo,),
        kwargs={"stdin": inp, "stdout": out, "offload": True},
        daemon=True,
    )
    server.start()
    try:
        assert started.wait(LONG_S)
        assert _wait_for(lambda: _beats(out.frames(), "running")), out.frames()
    finally:
        release.set()
        server.join(LONG_S)
    assert not server.is_alive()
    assert spawned == [], "a cancelled queued call must not spend a worker"
    assert [f["id"] for f in out.frames() if "id" in f] == [1, 3]


def test_a_relayed_worker_frame_loses_its_total_because_the_counter_is_shared(repo):
    from ddflow.surfaces.mcp_heartbeat import ProgressSender

    sent: list[dict] = []
    sender = ProgressSender("t", sent.append)
    sender("queued")
    sender.relay({"params": {"progressToken": "w", "progress": 1, "total": 10, "message": "step"}})
    assert [f["params"]["progress"] for f in sent] == [1, 2]
    assert [f["params"]["progressToken"] for f in sent] == ["t", "t"], (
        "the call's token, not the worker's"
    )
    assert "total" not in sent[1]["params"], "worker units cannot describe the shared counter"
    assert sent[1]["params"]["message"] == "step"


def test_a_cancelled_sender_stays_silent_for_a_tool_still_calling_it():
    from ddflow.surfaces.mcp_heartbeat import ProgressSender

    sent: list[dict] = []
    sender = ProgressSender("t", sent.append)
    sender("before")
    sender.cancel()
    sender("after cancel")
    assert [f["params"]["message"] for f in sent] == ["before"]


def test_a_running_call_cancelled_and_then_failing_gets_no_error_answer(repo, monkeypatch):
    srv = mcp.Server(repo, called_from=repo)
    srv.notify = lambda frame: None
    request = _call(4, "boom")

    def boom(msg):
        srv._progress_calls.cancel(4)  # the client cancels while it runs
        raise RuntimeError("tool failed after the cancel")

    monkeypatch.setattr(srv, "_handle", boom)
    assert srv.handle(request) is None
    other = _call(5, "boom2")
    monkeypatch.setattr(srv, "_handle", lambda msg: (_ for _ in ()).throw(RuntimeError("x")))
    with pytest.raises(RuntimeError):
        srv.handle(other)  # an uncancelled failure still surfaces


def test_offloading_a_queued_call_beats_once_so_the_client_does_not_go_quiet(repo):
    srv = mcp.Server(repo, called_from=repo)
    sent: list[dict] = []
    srv.notify = sent.append
    request = _call(6, "q")
    assert srv._progress_calls.begin(request, running=False)
    before = len(_beats(sent, "q"))
    srv._progress_calls.offloading(request)
    after = _beats(sent, "q")
    assert (
        len(after) == before + 1
        and after[-1]["params"]["message"] == "handing the call to a worker"
    )
    srv._progress_calls.close()


def test_cancelling_a_sender_never_waits_for_a_wedged_notification_sink():
    from ddflow.surfaces.mcp_heartbeat import ProgressSender

    entered, release = threading.Event(), threading.Event()

    def stuck(frame):
        entered.set()
        release.wait(LONG_S)

    sender = ProgressSender("t", stuck)
    thread = threading.Thread(target=sender, args=("x",), daemon=True)
    thread.start()
    assert entered.wait(LONG_S)
    done = threading.Event()
    threading.Thread(target=lambda: (sender.cancel(), done.set()), daemon=True).start()
    assert done.wait(LONG_S / 4), "cancel must not queue behind a blocked send"
    release.set()
    thread.join(LONG_S)


def test_a_closed_reader_stops_observing_what_arrives_later(repo):
    from ddflow.surfaces.mcp import _serve

    gate, observed = threading.Event(), []

    def source():
        yield "a\n"
        yield "b\n"
        gate.wait(LONG_S)
        yield '{"jsonrpc":"2.0","id":9,"method":"tools/call","params":{}}\n'

    lines = _serve._ObservedLines(source(), observed.append, 1)
    assert next(iter(lines)) == "a\n"
    lines.close()  # the consumer is gone while the source is still blocked
    gate.set()
    lines.thread.join(LONG_S)
    assert not lines.thread.is_alive()
    assert observed == [], "nothing arriving after close() is observed or kept"


def test_a_worker_progress_frame_is_renumbered_into_the_offloaded_calls_stream(repo, monkeypatch):
    from importlib import import_module

    _fast_progress(repo)
    serve_module = import_module("ddflow.surfaces.mcp._serve")

    def fake_offload(srv, msg, send, n):
        for step in (7, 9):  # the worker's own counter, not the call's
            send(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/progress",
                    "params": {
                        "progressToken": "w",
                        "progress": step,
                        "message": f"from worker {step}",
                    },
                }
            )
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"content": []}})
        done = threading.Thread(target=lambda: None)
        done.start()
        return done  # a worker did start

    monkeypatch.setattr(serve_module, "_offload", fake_offload)
    ci = _call(1, "off", name="ddflow_ci", arguments={"action": "run", "command": "true"})
    out = _Output()
    mcp.serve(repo, stdin=io.StringIO(json.dumps(ci) + "\n"), stdout=out, offload=True)
    beats = _beats(out.frames(), "off")
    worker = [b for b in beats if b["params"].get("message", "").startswith("from worker")]
    assert [b["params"]["message"] for b in worker] == ["from worker 7", "from worker 9"]
    _assert_increasing(beats)
    assert [b["params"]["progress"] for b in worker] == [2, 3], "renumbered by the call's counter"


def test_a_refused_offload_keeps_the_parent_heartbeat(repo, monkeypatch):
    from importlib import import_module

    _fast_progress(repo)
    serve_module = import_module("ddflow.surfaces.mcp._serve")
    handed_over = []
    real = mcp.Server._progress_offloaded
    monkeypatch.setattr(
        mcp.Server,
        "_progress_offloaded",
        lambda self, msg: (handed_over.append(msg), real(self, msg)),
    )

    def busy(srv, msg, send, n):
        time.sleep(0.4)  # long enough for the parent's own heartbeat to fire
        send({"jsonrpc": "2.0", "id": msg["id"], "result": {"content": [], "isError": True}})
        # no worker was started

    monkeypatch.setattr(serve_module, "_offload", busy)
    ci = _call(1, "off", name="ddflow_ci", arguments={"action": "run", "command": "true"})
    out = _Output()
    mcp.serve(repo, stdin=io.StringIO(json.dumps(ci) + "\n"), stdout=out, offload=True)
    assert handed_over == [], "the parent keeps the beats when no worker took the call"
    assert _beats(out.frames(), "off"), "and the client does not go quiet while it waits"


def test_two_active_calls_sharing_a_token_keep_one_monotonic_counter(repo):
    srv = mcp.Server(repo, called_from=repo)
    sent: list[dict] = []
    srv.notify = sent.append
    calls = srv._progress_calls
    first, second = _call(1, "t"), _call(2, "t")
    assert calls.begin(first, running=False) and calls.begin(second, running=False)
    calls.offloading(first)
    calls.end(first)  # the first finishes while the second is still active
    sender = srv._progress(second["params"])
    sender("tool line")
    values = [f["params"]["progress"] for f in _beats(sent, "t")]
    assert values == sorted(set(values)) and len(values) >= 2, values
    calls.close()


def test_cancelling_one_of_two_calls_sharing_a_token_keeps_the_other_beating(repo):
    srv = mcp.Server(repo, called_from=repo)
    sent: list[dict] = []
    srv.notify = sent.append
    calls = srv._progress_calls
    first, second = _call(1, "t"), _call(2, "t")
    assert calls.begin(first, running=False) and calls.begin(second, running=False)
    calls.cancel(1)
    before = len(_beats(sent, "t"))
    srv._progress(second["params"])("tool line for the second")
    assert len(_beats(sent, "t")) == before + 1, "the other request still gets its progress"
    calls.close()


def test_cancel_returns_only_after_a_frame_already_in_flight_has_been_delivered():
    from ddflow.surfaces.mcp_heartbeat import ProgressSender

    entered, delivered = threading.Event(), []

    def slow(frame):
        entered.set()
        time.sleep(0.1)
        delivered.append(frame)

    sender = ProgressSender("t", slow)
    thread = threading.Thread(target=sender, args=("x",), daemon=True)
    thread.start()
    assert entered.wait(LONG_S)
    sender.cancel()
    assert len(delivered) == 1, "the in-flight frame finished before cancel returned"
    sender("after")
    thread.join(LONG_S)
    assert len(delivered) == 1, "nothing is delivered after cancel returned"


def test_a_token_freed_by_a_cancel_is_usable_again_and_two_cancels_silence_both(repo):
    srv = mcp.Server(repo, called_from=repo)
    sent: list[dict] = []
    srv.notify = sent.append
    calls = srv._progress_calls
    assert calls.begin(_call(1, "t"), running=False)
    calls.cancel(1)
    assert calls.begin(_call(2, "t"), running=False)
    before = len(_beats(sent, "t"))
    srv._progress(_call(2, "t")["params"])("fresh sender for the new call")
    assert len(_beats(sent, "t")) == before + 1, "a cancelled call's dead sender is not reused"
    calls.close()

    both = mcp.Server(repo, called_from=repo)
    seen: list[dict] = []
    both.notify = seen.append
    pc = both._progress_calls
    first, second = _call(1, "u"), _call(2, "u")
    assert pc.begin(first, running=False) and pc.begin(second, running=False)
    sender = both._progress(first["params"])
    pc.cancel(1)
    pc.cancel(2)
    mark = len(seen)
    sender("after both cancels")
    assert len(seen) == mark, "when every sharer is cancelled the sender is silent"
    pc.close()
