"""Content-aware bounded caches and one-listing reuse for approval transcripts."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from pathlib import Path
from typing import Any

from ....adapters.digest import hasher
from ....infra.docindex import read_transcript_bytes

#: Pending listings share only parsed results, not every file's decoded text.
_SCANS: ContextVar[dict[tuple, Any] | None] = ContextVar("approval_scans", default=None)
#: A content snapshot belongs to one _scan_page, never to the whole corpus listing.
_PAGE_CONTENT: ContextVar[dict[str, Any] | None] = ContextVar("approval_page_content", default=None)
_READ_ROOTS: ContextVar[tuple[Path, ...] | None] = ContextVar("approval_read_roots", default=None)


@contextmanager
def _page_snapshot(roots: list[Path] | tuple[Path, ...] | None = None) -> Iterator[None]:
    token = _PAGE_CONTENT.set({})
    roots_token = _READ_ROOTS.set(None if roots is None else tuple(roots))
    try:
        yield
    finally:
        _READ_ROOTS.reset(roots_token)
        _PAGE_CONTENT.reset(token)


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


def _read_content_source(
    path: str,
) -> tuple[int, int, int, bytes, tuple[str, ...]]:
    """One read yields stat, digest and decoded lines -- bytes are never re-read on a miss."""
    roots = _READ_ROOTS.get()
    try:
        if roots is None:
            content = Path(path).read_bytes()
        else:
            content = read_transcript_bytes(Path(path), roots)
    except FileNotFoundError:
        content = b""
    digest = hasher(content, "blake2b", size=16).digest()
    return (
        *_stat_key(path),
        digest,
        tuple(content.decode(errors="replace").splitlines()),
    )


def _listed_content_source(
    path: str,
) -> tuple[int, int, int, bytes, tuple[str, ...] | None]:
    """Read once per listing, retaining only stat/digest metadata after the first page."""
    memo = _SCANS.get()
    if memo is None:
        return _read_content_source(path)
    key = ("content-source", path)
    source = _batch_get(key, lambda: _read_content_source(path))
    # Parsed answer rows are useful across the listing, but its decoded corpus is not.
    memo[key] = (*source[:4], None)
    return source


def _content_source(
    path: str,
) -> tuple[int, int, int, bytes, tuple[str, ...] | None]:
    """Share one content generation per listing; decoded lines live only for this file's page."""
    page = _PAGE_CONTENT.get()
    if page is None:
        return _listed_content_source(path)
    if path not in page:
        page[path] = _listed_content_source(path)
    return page[path]


def _content_key(path: str) -> tuple[int, int, int, bytes]:
    """Stat plus one content digest per listing/Memoired generation; reread on a rewrite."""
    return _content_source(path)[:4]


@lru_cache(maxsize=64)
def _read_lines_cached(
    path: str,
    mtime_ns: int,
    size: int,
    ctime_ns: int,
    content_digest: bytes,
    bound: tuple[Path, ...] | None = None,
) -> tuple[str, ...]:
    """Cache only bounded disk reads for this exact allowed-root scope."""
    try:
        if bound is not None:
            return tuple(
                read_transcript_bytes(Path(path), bound).decode("utf-8", "replace").splitlines()
            )
        return tuple(Path(path).read_text(encoding="utf-8", errors="replace").splitlines())
    except FileNotFoundError:
        return ()  # rotation is no answer; unrelated read errors are NOT cacheable negatives


def _lines_cached(
    path: str,
    mtime_ns: int,
    size: int,
    ctime_ns: int = -1,
    content_digest: bytes = b"",
    content_lines: tuple[str, ...] | None = None,
) -> tuple[str, ...]:
    if content_lines is not None:
        return content_lines  # do not retain the whole listing in the disk-read cache key
    return _read_lines_cached(path, mtime_ns, size, ctime_ns, content_digest, _READ_ROOTS.get())


_lines_cached.cache_info = _read_lines_cached.cache_info  # type: ignore[attr-defined]
_lines_cached.cache_clear = _read_lines_cached.cache_clear  # type: ignore[attr-defined]


def _lines(path: str) -> tuple[str, ...]:
    """Parse once for a content generation; every rewrite gets a distinct cache key."""
    source = _content_source(path)
    return _lines_cached(path, *source)
