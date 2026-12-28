"""Small helpers of the shim: its log, bounded line reading, typed errors, finding the project.

Stdlib only. Nothing here ever writes a message body anywhere.
"""

from __future__ import annotations

import math
import os
import select
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

WORKER_LOST, WORKER_UNAVAILABLE, INCOMPATIBLE = -32001, -32002, -32003


def log(text: str) -> None:
    """Static words and numbers only (never a message): stderr is the client's log."""
    try:
        sys.stderr.write(f"ddflow-mcp-shim: {text}\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


def find_repo(start: Path, env: Mapping[str, str]) -> Path:
    """The PRIMARY checkout of `start` (or `DDFLOW_REPO`), else `start` itself."""
    where = Path(env.get("DDFLOW_REPO") or start)
    try:
        r = subprocess.run(
            ["git", "-C", str(where), "rev-parse", "--git-common-dir"],
            capture_output=True,  # bytes: a path is the filesystem's, decoded as the filesystem does
            stdin=subprocess.DEVNULL,  # never the client's stream
            timeout=10,
        )
        text = os.fsdecode(r.stdout).strip()
        if r.returncode == 0 and text:
            common = Path(text)
            found = (common if common.is_absolute() else where / common).resolve().parent
            if found.is_dir():
                return found
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return where.resolve()


#: `read_line`'s oversize kinds: the whole line was read / its rest is still unread.
OVERSIZE_DONE, OVERSIZE_PENDING = 1, 2


def read_line(stream: Any, limit: int) -> tuple[str | None, int]:
    """`(line, 0)`, `(None, 0)` at EOF, or `("", n)` for a line over `limit` BYTES: `n` is 1 when
    the whole line was read, 2 when its rest is still unread (`discard_line` skips it, after the
    caller has said so). A text stream's `readline(size)` counts characters (up to 4 bytes each),
    so the size is measured on the encoded line."""
    line = stream.readline(limit + 1)
    if not line:
        return None, 0
    complete = line.endswith("\n")
    size = len(line.encode("utf-8", "replace"))
    if size - complete > limit or (len(line) > limit and not complete):
        return "", OVERSIZE_DONE if complete else OVERSIZE_PENDING
    return line, 0


def discard_line(stream: Any) -> None:
    """Skip to the end of the current line, in chunks (memory stays bounded)."""
    while True:
        rest = stream.readline(65536)
        if not rest or rest.endswith("\n"):
            return


#: The most `LineInput` reads at once.
CHUNK = 65536


def in_place() -> bool:
    """Whether an exec keeps the process, and so the client's connection. Windows cannot: its
    exec starts another process and ends this one."""
    return os.name == "posix"


class LineInput:
    """The client's stdin read from its descriptor, with nothing hidden in a stream's buffer.

    A text stream reads ahead, and what it holds is lost when the process is replaced
    (`mcpshim.restart`). This one holds what it read in `buf`, in the open: what the client sent
    meanwhile is still in the pipe, where the next process finds it. POSIX only (`select.poll` on
    a pipe): elsewhere the shim keeps the text stream.

    `readline(limit)` as `wire.read_line` uses it, counting BYTES. `idle()` is called each time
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


def request(rid: Any, method: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "method": method}


def answer(rid: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def fail(rid: Any, code: int, message: str, ddflow: str, **extra: Any) -> dict[str, Any]:
    data = {"ddflow": {"code": ddflow, **extra}}
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message, "data": data}}


def lost(rid: Any, unknown: bool = False) -> dict[str, Any]:
    """The answer to a call whose worker is gone. `unknown`: it was handed to the worker and may
    have done its work before the reply was lost (a merge lands, then the reply goes missing), so
    it must be checked, not repeated. Otherwise it never ran or only read: repeat it."""
    if unknown:
        return fail(
            rid,
            WORKER_LOST,
            "ddflow's worker stopped while serving this call and its reply was lost, so the "
            "outcome is unknown: it may have taken effect. First check the item (ddflow_show with "
            "its id, or ddflow_brief); repeat the call only if its effect is missing",
            "worker_lost",
            retry=False,
            outcome="unknown",
        )
    return fail(
        rid,
        WORKER_LOST,
        "ddflow's worker stopped while serving this call, so it was not completed: retry the call",
        "worker_lost",
        retry=True,
    )
