"""The per-command read memo of `EventLog.read_all` (B7d27cdbbcf)."""

from __future__ import annotations

import contextlib
import contextvars
import functools
import threading
from collections.abc import Iterator
from pathlib import Path

from ._parse import _MERGED, _PARSE_CACHE

#: The one re-entrant lock of every read and write of the process-wide parse and merge caches
#: (`read_all`, `_read_shard`, `read_verified`, the eviction below): two log objects of one
#: directory share those caches, and there is no per-directory registry to grow.
READ_LOCK = threading.RLock()

#: The merged answer of one `read_all`, valid only inside `read_memo()`: (dir, snapshot flag)
#: -> (signature of every live shard, events, skipped lines). None outside any scope.
_READ_MEMO: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "ddflow_read_memo", default=None
)


class _Over:
    """What one `read_memo` scope kept in the parse cache past `[log].max_cached_events`:
    the shards, and whether the scope is still open (a context copied into a task that
    outlives it still sees this object, and must not add to it)."""

    __slots__ = ("is_open", "paths")

    def __init__(self) -> None:
        self.paths: set[Path] = set()
        self.is_open = True


#: The open scope's `_Over`; None outside any scope.
_OVER_CEILING: contextvars.ContextVar[_Over | None] = contextvars.ContextVar(
    "ddflow_over_ceiling", default=None
)


def keep_past_ceiling(path: Path) -> bool:
    """Whether a shard may stay in the parse cache although the process-wide ceiling is
    reached: only inside a `read_memo` scope, whose own memo already holds every event of the
    command, so keeping the parse adds no events and a re-read after an append (this command's
    own or another agent's) re-parses only the appended tail instead of the whole log. The
    shard is remembered and evicted when the scope exits, so a long-lived MCP server still
    ends every call at the ceiling."""
    over = _OVER_CEILING.get()
    if over is None or not over.is_open:
        return False
    over.paths.add(path)
    return True


def _evict_over_ceiling(over: _Over) -> None:
    """Drop what a scope kept past the ceiling: the parsed shards and the merged order of
    their directories (which holds every event too). The scope is closed first: nothing
    that still holds a copy of its context can add to it afterwards."""
    with READ_LOCK:
        over.is_open = False
        for path in over.paths:
            _PARSE_CACHE.pop(path, None)
            _MERGED.pop(path.parent, None)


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
    over = _Over()
    over_token = _OVER_CEILING.set(over)
    try:
        yield
    finally:
        _OVER_CEILING.reset(over_token)
        _READ_MEMO.reset(token)
        _evict_over_ceiling(over)


def seed_read(directory: Path, signature: tuple | None, events: list, skipped: int) -> None:
    """Give the open `read_memo` scope a read made just before it: ``events`` of the log in
    ``directory``, whose shards had ``signature`` before the read ended. Checked at every use
    like the scope's own reads; nothing outside a scope, or when a shard could not be stated."""
    memo = _READ_MEMO.get()
    if memo is not None and signature is not None:
        memo[(directory, True)] = (signature, list(events), skipped)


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
