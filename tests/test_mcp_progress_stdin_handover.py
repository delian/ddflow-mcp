"""The read-ahead reader must never take a request between the exec decision and the exec."""

from __future__ import annotations

import os
import select
import time

from ddflow.surfaces.mcp import _serve
from ddflow.surfaces.mcp_upgrade import StdinLines

REQUEST = b'{"jsonrpc":"2.0","id":2,"method":"ping"}\n'


def test_a_line_is_counted_while_it_is_still_in_the_buffer():
    r, w = os.pipe()
    r2 = w2 = None
    try:
        src = StdinLines(r)
        seen = []
        src.handover(lambda: seen.append(bytes(src.buf)))
        r2, w2 = os.pipe()  # its own pipe: a second reader would steal this test's request
        wrapped = StdinLines(r2)
        lines = _serve._ObservedLines(wrapped, lambda m: None, 1)
        assert wrapped._handover == lines._count, "the consumer counts through the handover"
        os.write(w2, REQUEST)
        assert next(iter(lines)) == REQUEST.decode()
        assert lines.pulled == 1, "the wrapper counted the line through the source's handover"
        lines.close()
        os.write(w, REQUEST)
        assert next(iter(src)) == REQUEST.decode()
        assert seen == [REQUEST], "the consumer is told before the line leaves the buffer"
    finally:
        for fd in (r, w, r2, w2):
            if fd is not None:
                os.close(fd)


def test_a_request_arriving_after_the_readiness_check_stays_in_the_pipe_for_the_exec():
    r, w = os.pipe()
    try:
        lines = _serve._ObservedLines(StdinLines(r), lambda msg: None, 4)
        time.sleep(0.1)  # the reader is waiting for input, outside the lock
        with _serve._quiesced(lines) as quiet:
            assert quiet and lines.idle()  # the exec decision
            os.write(w, REQUEST)  # the next request arrives before the exec
            time.sleep(0.3)  # the reader wakes and wants to read
            assert select.select([r], [], [], 0)[0], "it must still be in the pipe, not memory"
            assert lines.pulled == 0
        assert next(iter(lines)) == REQUEST.decode(), "released, the reader serves it normally"
        lines.close()
    finally:
        os.close(r)
        os.close(w)


def test_a_reader_inside_a_read_defers_the_decision():
    r, w = os.pipe()
    try:
        lines = _serve._ObservedLines(StdinLines(r), lambda msg: None, 4)
        with lines.read_lock:  # the reader is mid-read
            with _serve._quiesced(lines) as quiet:
                assert quiet is False
        lines.close()
    finally:
        os.close(r)
        os.close(w)


def test_idle_is_false_when_a_complete_request_is_buffered_unserved():
    r, w = os.pipe()
    try:
        src = StdinLines(r)
        lines = _serve._ObservedLines(src, lambda msg: None, 1)
        os.write(w, REQUEST + REQUEST)
        iterator = iter(lines)
        assert next(iterator) == REQUEST.decode()  # the first is served
        deadline = time.time() + 5
        while lines.pulled < 2 and time.time() < deadline:
            time.sleep(0.01)
        assert lines.pulled == 2 and lines.yielded == 1
        assert lines.idle() is False, "the second request is read ahead and not yet served"
        assert next(iterator) == REQUEST.decode()
        assert lines.idle() is True
        lines.close()
    finally:
        os.close(r)
        os.close(w)


def test_a_descriptor_select_cannot_handle_is_still_waited_on_outside_the_lock(monkeypatch):
    from ddflow.surfaces import mcp_upgrade

    def refuse(*args, **kwargs):
        raise ValueError("filedescriptor out of range in select()")

    monkeypatch.setattr(mcp_upgrade.select, "select", refuse)  # what a fd >= FD_SETSIZE does
    r, w = os.pipe()
    try:
        lines = _serve._ObservedLines(StdinLines(r), lambda msg: None, 4)
        time.sleep(0.1)
        with _serve._quiesced(lines) as quiet:
            assert quiet, "the reader waits outside the lock, so the exec decision can take it"
            os.write(w, REQUEST)  # arrives after the decision, before the exec
            time.sleep(0.3)
            assert lines.pulled == 0, (
                "the reader could not take it while the decision held the lock"
            )
        assert next(iter(lines)) == REQUEST.decode(), "not selectable is not end of input"
        lines.close()
    finally:
        os.close(r)
        os.close(w)


def test_a_negative_wait_returns_at_once_instead_of_blocking():
    r, w = os.pipe()
    try:
        assert StdinLines(r)._readable(-0.5) is False, "nothing to read, and it did not block"
    finally:
        os.close(r)
        os.close(w)
