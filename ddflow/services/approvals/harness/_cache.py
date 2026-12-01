"""Content-aware bounded caches and one-listing reuse for approval transcripts."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from typing import Any

#: Pending listings share extraction without retaining a second process-lifetime cache.
_SCANS: ContextVar[dict[tuple, Any] | None] = ContextVar("approval_scans", default=None)


@contextmanager
def _listing_cache() -> Iterator[None]:
    if _SCANS.get() is not None:
        yield
        return
    token = _SCANS.set({})
    try:
        yield
    finally:
        _SCANS.reset(token)


def _batch_get(key: tuple, read: Callable[[], Any]) -> Any:
    memo = _SCANS.get()
    if memo is not None and key in memo:
        return memo[key]
    result = read()
    if memo is not None:
        memo[key] = result
    return result


def _stat_key(path: str) -> tuple[int, int, int]:
    try:
        st = Path(path).stat()
    except OSError:
        return (-1, -1, -1)  # no answer-bearing failed stat is claimed
    return (st.st_mtime_ns, st.st_size, st.st_ctime_ns)


def _content_key(path: str) -> tuple[int, int, int, bytes]:
    """A cheap content identity plus stat: same-stat/coarse-clock rewrites must re-read."""
    try:
        content = Path(path).read_bytes()
    except FileNotFoundError:
        content = b""
    return (*_stat_key(path), hashlib.blake2b(content, digest_size=16).digest())


@lru_cache(maxsize=64)
def _lines_cached(
    path: str,
    mtime_ns: int,
    size: int,
    ctime_ns: int = -1,
    content_digest: bytes = b"",
) -> tuple[str, ...]:
    try:
        return tuple(Path(path).read_text(errors="replace").splitlines())
    except FileNotFoundError:
        return ()  # rotation is no answer; unrelated read errors are NOT cacheable negatives


def _lines(path: str) -> tuple[str, ...]:
    """Parse once for a content generation; every rewrite gets a distinct cache key."""
    return _lines_cached(path, *_content_key(path))
