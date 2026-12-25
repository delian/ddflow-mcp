"""The client's stdin read from its descriptor, with nothing hidden in a stream's buffer.

A text stream reads ahead, and what it holds is lost when the process is replaced. `LineInput`
holds what it read in `buf`, in the open, and calls `idle` only when that is empty: what the client
sent meanwhile is still in the pipe, where the next process finds it (SU-hard-restart).

Ports and adapters: none, by design (`mcpshim/restart.py` says why): this is the shim's one place
that reads the client's descriptor. Stdlib only. POSIX only (`select.poll` on a pipe): elsewhere the shim keeps the text stream.
"""

from __future__ import annotations

import math
import os
import select
from collections.abc import Callable

CHUNK = 65536


class LineInput:
    """`readline(limit)` as `wire.read_line` uses it, counting BYTES. `idle()` is called each time
    nothing is buffered, the last line was handed out whole and the next read would wait; it says in how many seconds to call it
    again (None: only after more input or a `wake`)."""

    def __init__(self, fd: int, idle: Callable[[], float | None] | None = None):
        self.fd, self.idle = fd, idle
        self.buf = bytearray()
        self.within = False  # the last piece handed out did not end its line
        self.wake_r, self.wake_w = os.pipe()  # not inherited by a child nor across an exec
        os.set_blocking(self.wake_r, False)
        os.set_blocking(self.wake_w, False)
        self.poll = select.poll()
        self.poll.register(fd, select.POLLIN)
        self.poll.register(self.wake_r, select.POLLIN)

    def wake(self) -> None:
        """Have `idle` called soon (any thread)."""
        try:
            os.write(self.wake_w, b"x")
        except OSError:  # full: a wake is already waiting
            pass

    def readline(self, limit: int) -> str:
        start = 0
        while (at := self.buf.find(b"\n", start, limit)) < 0:
            if len(self.buf) >= limit:
                return self._take(limit)
            start = len(self.buf)
            if not self._fill():
                return self._take(start)  # the end: an unterminated last line, or ""
        return self._take(at + 1)

    def _take(self, n: int) -> str:
        self.within = n > 0 and self.buf[n - 1] != ord("\n")
        line = self.buf[:n].decode("utf-8", "replace")
        del self.buf[:n]
        return line

    def _fill(self) -> bool:
        """Read once, waiting for input; False at the end of it."""
        while True:
            again = self.idle() if self.idle and not self.buf and not self.within else None
            ready = self.poll.poll(None if again is None else math.ceil(max(again, 0) * 1000))
            fds = {fd for fd, _event in ready}
            if self.wake_r in fds:
                os.read(self.wake_r, CHUNK)
            if self.fd in fds:
                chunk = os.read(self.fd, CHUNK)
                self.buf += chunk
                return bool(chunk)
