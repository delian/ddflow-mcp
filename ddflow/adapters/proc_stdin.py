"""Feeding a child's stdin from a daemon thread (a piece of the `Proc` family, split out of
`ddflow.adapters.proc_server` for r-small-files). It starts no process and imports nothing of
ddflow; `proc_server.run_shell` is its one caller, through the `_feed_stdin` name."""

from __future__ import annotations

import contextlib
import threading
from typing import Any


def feed_stdin(p: Any, text: str | bytes) -> None:
    """Write ``text`` to ``p``'s stdin on a daemon thread, then close it (end of file).

    The pipe is taken off ``p`` so `communicate` leaves it alone (it would close it before
    the first write, or, resumed, fail to keep writing: B-proc-stdin-resume). The text is
    encoded HERE, on the caller's thread, so a character the pipe's codec refuses raises to
    the caller as `communicate(input=)` did, never inside the writer where nobody sees it.
    Only a broken pipe ends the writer quietly: the child exited, or was killed, before it
    read everything.
    """
    pipe = p.stdin
    p.stdin = None
    if pipe is None:
        return
    raw = getattr(pipe, "buffer", pipe)
    data = text
    if isinstance(text, str):
        if raw is pipe:  # a binary pipe: what `communicate(input=str)` refused, loudly
            raise TypeError("run_shell: a str on stdin needs text mode (text=True)")
        data = text.encode(pipe.encoding, pipe.errors)

    def write() -> None:
        with contextlib.suppress(OSError):
            try:
                raw.write(data)
                raw.flush()
            finally:
                with contextlib.suppress(OSError):
                    pipe.close()

    threading.Thread(target=write, name="run_shell-stdin", daemon=True).start()
