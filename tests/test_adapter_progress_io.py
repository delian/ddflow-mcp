"""Conformance of the ProgressQueue port: the real adapter and its fake behave alike."""

from __future__ import annotations

import queue
import threading
import time

import pytest

from ddflow.adapters.fakes.progress_io import FakeProgressQueue
from ddflow.adapters.progress_io import bounded_progress_queue

MAKERS = [bounded_progress_queue, FakeProgressQueue]


@pytest.mark.parametrize("make", MAKERS)
@pytest.mark.parametrize("size", [1, 3])
def test_fifo_identity_and_bounded_errors(make, size):
    q = make(size)
    frames = [{"n": n} for n in range(size)]
    assert q.empty()
    for frame in frames:
        q.put_nowait(frame)
    with pytest.raises(queue.Full):
        q.put_nowait({"extra": True})
    got = [q.get_nowait() for _ in frames]
    assert all(a is b for a, b in zip(got, frames, strict=True)), "frames keep their identity"
    assert q.empty()
    with pytest.raises(queue.Empty):
        q.get_nowait()


@pytest.mark.parametrize("make", MAKERS)
def test_zero_is_never_an_unbounded_queue(make):
    with pytest.raises(ValueError):
        make(0)


def test_the_fake_records_only_successful_operations():
    q = FakeProgressQueue(1)
    q.put_nowait("a")
    with pytest.raises(queue.Full):
        q.put_nowait("b")
    assert q.get_nowait() == "a"
    assert q.put_records == ["a"] and q.get_records == ["a"]


@pytest.mark.parametrize("make", MAKERS)
def test_blocking_put_and_get_really_wait_for_their_timeout(make):
    q = make(1)
    q.put("a", timeout=0.01)
    start = time.monotonic()
    with pytest.raises(queue.Full):
        q.put("b", timeout=0.2)
    assert time.monotonic() - start >= 0.15, "put waits for room, it does not fail at once"
    assert q.get(timeout=0.01) == "a"
    start = time.monotonic()
    with pytest.raises(queue.Empty):
        q.get(timeout=0.2)
    assert time.monotonic() - start >= 0.15, "get waits for a frame"


@pytest.mark.parametrize("make", MAKERS)
def test_a_blocked_get_wakes_when_a_frame_arrives(make):
    q = make(1)
    timer = threading.Timer(0.05, q.put_nowait, args=("late",))
    start = time.monotonic()
    timer.start()
    assert q.get(timeout=2) == "late"
    assert time.monotonic() - start >= 0.04, "get waited for the frame"
    timer.join()
