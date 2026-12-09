"""Best-effort MCP progress delivery for calls that can run silent for minutes.

The interval remains the generic ``[mcp].progress_s`` knob. A tokened call can be
noticed by the input reader while another call still runs, so its one heartbeat moves
through queued -> running -> finished/cancelled without starting a second emitter.
Some clients reset an idle timer on progress; others have an independent wall clock or
ignore it. Progress therefore never changes the tool result and never promises that a
client stays alive. A closed notification channel is deliberately ignored.
"""

from __future__ import annotations

import contextlib
import math
import queue
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from ..adapters import progress_io as PROGRESS_IO
from ..config import Config


def _interval(repo, every: float | None) -> float | None:
    if every is None:
        try:
            every = float(Config.load(repo).mcp.progress_s)
        except Exception:  # a broken config must not fail the call it reports on
            every = 20.0
    # nan would make wait() return at once (a spin); zero disables background progress.
    return every if math.isfinite(every) and every > 0 else None


def _queue_max(repo) -> int:
    """`mcp.progress_queue_max`, falling back to the default on a broken config."""
    try:
        value = Config.load(repo).mcp.progress_queue_max
    except (OSError, ValueError, KeyError, TypeError):  # a broken config: keep the default
        return 1
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 1 else 1


def _message_chars(repo) -> int:
    """`mcp.progress_max_message_chars`, falling back to the default on a broken config."""
    try:
        value = Config.load(repo).mcp.progress_max_message_chars
    except (OSError, ValueError, KeyError, TypeError):  # a broken config: keep the default
        return 500
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 1 else 500


class ProgressSender:
    """One monotonically increasing counter shared by a call, its tools and its proxy."""

    def __init__(
        self,
        token: str | int,
        send: Callable[[dict[str, Any]], None],
        *,
        message_chars: int = 500,
        queue_maxsize: int = 1,
    ) -> None:
        if isinstance(queue_maxsize, bool) or not isinstance(queue_maxsize, int):
            raise ValueError("queue_maxsize must be a positive integer")
        if queue_maxsize < 1:
            raise ValueError("queue_maxsize must be a positive integer")
        if isinstance(message_chars, bool) or not isinstance(message_chars, int):
            raise ValueError("message_chars must be a positive integer")
        if message_chars < 1:
            raise ValueError("message_chars must be a positive integer")
        self.token = token
        self._send = send
        self._message_chars = message_chars
        self._count = 0
        self._cancelled = (
            threading.Event()
        )  # set without the send lock: a wedged sink cannot block it
        self._lock = threading.Lock()
        # Frames that met a busy sink wait here, bounded; a full queue coalesces (drops the
        # newest): progress is optional, and the caller never waits on the client's pipe.
        self._deferred = PROGRESS_IO.bounded_progress_queue(maxsize=queue_maxsize)
        self._io_thread: threading.Thread | None = None
        self._writer_guard = threading.Lock()

    def __call__(self, line: str) -> None:
        self._emit({"message": line.strip()[: self._message_chars]})

    def relay(self, frame: dict[str, Any]) -> None:
        """Forward a worker's progress through THIS counter, not the worker's fresh one."""
        params = frame.get("params")
        # `total` is in the worker's units; `progress` here is the shared counter, so it goes.
        kept = {k: v for k, v in params.items() if k != "total"} if isinstance(params, dict) else {}
        if isinstance(kept.get("message"), str):
            kept["message"] = kept["message"].strip()[: self._message_chars]
        self._emit(kept)

    def cancel(self) -> None:
        """No further frame, from a heartbeat or from a tool still calling this sender."""
        self._cancelled.set()
        # Let a frame that already passed the check finish before the caller goes on to answer,
        # but never wait on a wedged sink: the wait is bounded.
        if self._lock.acquire(timeout=0.25):
            self._lock.release()

    def _send_frame(self, params: dict[str, Any]) -> None:
        """Number and write one frame; the caller owns `_lock`."""
        if self._cancelled.is_set():
            return
        self._count += 1
        with contextlib.suppress(Exception):  # best effort: a closed pipe cannot fail the call
            self._send(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/progress",
                    "params": {
                        **params,
                        "progressToken": self.token,
                        "progress": self._count,
                    },
                }
            )

    def _emit(self, params: dict[str, Any]) -> None:
        # Decide and publish under one guard: a later frame cannot go direct past an earlier
        # one that has decided to wait but not yet been queued.
        with self._writer_guard:
            direct = (
                self._io_thread is None
                and self._deferred.empty()
                and self._lock.acquire(blocking=False)
            )
            if not direct:
                self._defer_locked(params)
                return
        try:  # number and write together: a later value cannot overtake an earlier
            self._send_frame(params)
        finally:
            self._lock.release()

    def _defer_locked(self, params: dict[str, Any]) -> None:
        """Queue one frame for the writer; the caller holds `_writer_guard`."""
        if self._cancelled.is_set():
            return
        try:
            self._deferred.put_nowait(dict(params))
        except queue.Full:
            return  # optional progress coalesces under client backpressure
        if self._io_thread is None:  # published first: the writer cannot exit on empty
            self._io_thread = threading.Thread(
                target=self._drain_deferred, name="ddflow-mcp-progress-writer", daemon=True
            )
            try:
                self._io_thread.start()
            except RuntimeError:  # no thread to spare: the frame is simply not sent
                self._io_thread = None
                with contextlib.suppress(queue.Empty):
                    self._deferred.get_nowait()

    def _drain_deferred(self) -> None:
        try:
            while not self._cancelled.is_set():
                with self._writer_guard:
                    try:
                        params = self._deferred.get_nowait()
                    except queue.Empty:
                        self._io_thread = None  # handed off atomically with the emptiness test
                        return
                with self._lock:
                    self._send_frame(params)
        finally:
            with self._writer_guard:
                if self._io_thread is threading.current_thread():
                    self._io_thread = None


class CallHeartbeat:
    """A single bounded-cadence thread for one request's whole progress lifecycle."""

    def __init__(
        self,
        repo,
        name: str,
        say: Callable[[str], None] | None,
        every: float | None = None,
    ) -> None:
        self.name = name
        self.say = say
        self.every = _interval(repo, every)
        self.done = threading.Event()
        self._phase = "queued"
        self._cancelled = False
        self._state_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._start = time.monotonic()

    def start(self) -> None:
        if self.say is None or self.every is None or self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._beat, name=f"ddflow-heartbeat-{self.name}", daemon=True
        )
        self._thread.start()

    def running(self) -> None:
        with self._state_lock:
            self._phase = "running"

    def cancel(self) -> None:
        with self._state_lock:
            self._cancelled = True
        self.stop()

    def stop(self) -> None:
        self.done.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1)  # a wedged notification sink cannot wedge the call itself

    def _beat(self) -> None:
        assert self.every is not None
        while not self.done.wait(self.every):
            with self._state_lock:
                if self._cancelled:
                    return
                phase = self._phase
            elapsed = time.monotonic() - self._start
            message = (
                f"{self.name} queued behind another call ({elapsed:.0f}s)"
                if phase == "queued"
                else f"{self.name} still running ({elapsed:.0f}s)"
            )
            if self.say is not None:
                self.say(message)


class ProgressCalls:
    """Per-CONNECTION request state; never a process-global progress callback registry."""

    def __init__(self, repo, token_of, notify) -> None:
        self.repo = repo
        self.token_of = token_of
        self.notify = notify  # a callable: Server.notify is installed after construction
        self.says: dict[str | int, ProgressSender] = {}
        self.calls: dict[str, tuple[ProgressSender, CallHeartbeat]] = {}
        self.cancelled: set[Any] = set()
        self.inflight: set[Any] = set()  # tools/call ids begun and not yet ended
        self.awaiting: set[Any] = set()  # ended calls whose answer is not yet committed
        self.late_cancelled: set[Any] = set()  # cancelled in that interval: the answer is dropped
        self.lock = threading.RLock()

    @staticmethod
    def key(mid: Any) -> str:
        """A hashable key even for a malformed, unhashable JSON-RPC id."""
        return f"{type(mid).__name__}:{mid!r}"

    @staticmethod
    def is_call(msg: dict[str, Any]) -> bool:
        return msg.get("method") == "tools/call" and "id" in msg

    def sender(self, params: dict[str, Any]) -> ProgressSender | None:
        token = self.token_of(params)
        send = self.notify()
        if token is None or send is None:
            return None
        with self.lock:
            if (known := self.says.get(token)) is not None:
                return known
            say = ProgressSender(
                token,
                send,
                message_chars=_message_chars(self.repo),
                queue_maxsize=_queue_max(self.repo),
            )
            self.says[token] = say
            return say

    def begin(self, msg: dict[str, Any], *, running: bool) -> bool:
        """Start/find this request's heartbeat. False means it was cancelled already."""
        if not self.is_call(msg):
            return True
        key = self.key(msg.get("id"))
        with self.lock:
            self.inflight.add(key)
            if key in self.cancelled:
                return False
            params = msg.get("params")
            say = self.sender(params) if isinstance(params, dict) else None
            if say is None:
                return True
            known = self.calls.get(key)
            if known is None:
                name = params.get("name", "tools/call")
                call = CallHeartbeat(self.repo, name if isinstance(name, str) else repr(name), say)
                call.start()
                self.calls[key] = (say, call)
            else:
                call = known[1]
            if running:
                call.running()
            return True

    def observe(self, msg: dict[str, Any]) -> None:
        """The reader noticed a message, possibly long before the serial handler reaches it."""
        if msg.get("method") == "notifications/cancelled":
            params = msg.get("params")
            if isinstance(params, dict) and "requestId" in params:
                self.cancel(params["requestId"])
            return
        self.begin(msg, running=False)

    def cancel(self, mid: Any) -> None:
        key = self.key(mid)
        with self.lock:
            if key in self.inflight:  # a cancel of an unknown or finished id is never kept
                self.cancelled.add(key)
            elif key in self.awaiting:  # ended, answer not yet written: decided at its commit
                self.late_cancelled.add(key)
            known = self.calls.get(key)
            shared = known is not None and any(
                other[0] is known[0] and k not in self.cancelled
                for k, other in self.calls.items()
                if k != key
            )
            if known is not None and not shared and self.says.get(known[0].token) is known[0]:
                self.says.pop(known[0].token, None)  # a later call with this token starts fresh
        if known is not None:
            if not shared:  # a sender another ACTIVE request shares must keep serving it
                known[0].cancel()
            known[1].cancel()

    def offloading(self, msg: dict[str, Any]) -> None:
        """One beat BEFORE the worker starts, so no gap and nothing out of order behind it."""
        known = self.calls.get(self.key(msg.get("id")))
        if known is not None:
            known[0]("handing the call to a worker")

    def offloaded(self, msg: dict[str, Any]) -> None:
        """The worker owns periodic beats now; the parent retains only its relay counter."""
        known = self.calls.get(self.key(msg.get("id")))
        if known is not None:
            known[1].stop()

    def relay(self, msg: dict[str, Any], frame: dict[str, Any]) -> dict[str, Any] | None:
        """One ordered stream across parent queueing and worker execution; None if handled/dropped."""
        key = self.key(msg.get("id"))
        with self.lock:
            known = self.calls.get(key)
            cancelled = key in self.cancelled
        is_answer = "method" not in frame and frame.get("id") == msg.get("id")
        if is_answer:
            return None if self.end(msg) else frame
        if cancelled:
            return None
        if known is not None and frame.get("method") == "notifications/progress":
            known[0].relay(frame)
            return None
        return frame

    def end(self, msg: dict[str, Any]) -> bool:
        """Finish delivery BEFORE an answer is written; return whether to suppress that answer."""
        if not self.is_call(msg):
            return False
        key = self.key(msg.get("id"))
        with self.lock:
            known = self.calls.pop(key, None)
            cancelled = key in self.cancelled
            self.cancelled.discard(key)
            self.inflight.discard(key)
            if not cancelled:
                self.awaiting.add(key)  # until `response_permitted` commits or drops its answer
            shared = known is not None and any(
                other[0] is known[0] for other in self.calls.values()
            )  # another active request carries the same token: keep its one counter
            if known is not None and not shared and self.says.get(known[0].token) is known[0]:
                self.says.pop(known[0].token, None)
        if known is not None:
            known[1].stop()
            if not shared:  # the answer owns the output now: no optional frame may trail it
                known[0].cancel()
        return cancelled

    def response_permitted(self, frame: dict[str, Any], msg: dict[str, Any] | None = None) -> bool:
        """Decide a tools/call answer at its commit point; False when cancelled since it ended.

        The transport calls this under its output lock, immediately before the one write, so a
        cancel observed by the reader either precedes the decision or follows a committed write."""
        if msg is None or not self.is_call(msg) or "method" in frame or "id" not in frame:
            return True
        key = self.key(frame["id"])
        with self.lock:
            if key not in self.awaiting:
                return True
            self.awaiting.discard(key)
            late = key in self.late_cancelled
            self.late_cancelled.discard(key)
            return not late

    def close(self) -> None:
        with self.lock:
            calls = list(self.calls.values())
            self.awaiting.clear()
            self.late_cancelled.clear()
            self.calls.clear()
            self.says.clear()
            self.cancelled.clear()
            self.inflight.clear()
        for _say, call in calls:
            call.stop()


@contextmanager
def heartbeat(
    repo, name: str, say: Callable[[str], None] | None, every: float | None = None
) -> Iterator[None]:
    """Call ``say`` every ``every`` seconds while the block runs (compatibility wrapper)."""
    call = CallHeartbeat(repo, name, say, every)
    call.running()
    call.start()
    try:
        yield
    finally:
        call.stop()
