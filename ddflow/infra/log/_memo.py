"""The per-command read memo of `EventLog.read_all` (B7d27cdbbcf)."""

from __future__ import annotations

import contextlib
import contextvars
import functools
from collections.abc import Iterator
from pathlib import Path

#: The merged answer of one `read_all`, valid only inside `read_memo()`: (dir, snapshot flag)
#: -> (signature of every live shard, events, skipped lines). None outside any scope.
_READ_MEMO: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "ddflow_read_memo", default=None
)


@contextlib.contextmanager
def read_memo() -> Iterator[None]:
    """Within it, `read_all` of an unchanged log returns the earlier merge instead of
    re-reading every shard: one read command (`brief`, `status`) asks the log several times
    (load, projection, health, progress, contests) and each used to re-hash and re-merge
    all of it. Honest, not assumed: a call re-stats every shard and re-reads when any
    shard's size, mtime, ctime (which no write or `utime` can hide) or inode differs from what the memo was made on, so an append
    (this process's or another's) is never missed. Gone when the scope exits."""
    if _READ_MEMO.get() is not None:  # nested: the outer scope's memo keeps serving
        yield
        return
    token = _READ_MEMO.set({})
    try:
        yield
    finally:
        _READ_MEMO.reset(token)


def reads_once(fn):
    """Decorator: `fn` runs inside `read_memo()` (signature and docstring kept)."""

    @functools.wraps(fn)
    def inner(*args, **kwargs):
        with read_memo():
            return fn(*args, **kwargs)

    return inner


def _signature(live: list[Path]) -> tuple | None:
    sig = []
    for p in live:
        try:
            st = p.stat()
        except OSError:
            return None
        sig.append((p.name, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino))
    return tuple(sig)
