"""The last line of a shard and the clock a shard mark reads off it (`EventLog.mark`)."""

from __future__ import annotations

import json
from pathlib import Path

from ...core.events import TAIL_MAX_BYTES, TAIL_WINDOW_BYTES


def _line_clock(line: str) -> int:
    """The clock a shard mark reads off a line; 0 when there is none to read."""
    try:
        return int(json.loads(line).get("lamport", 0))
    except (ValueError, TypeError, AttributeError, OverflowError):  # 1e999 parses to inf
        return 0


def _window(before: bytes, more: bytes) -> bytes:
    """The final `TAIL_MAX_BYTES` of ``before + more``: all a last line is looked for in."""
    if len(more) >= TAIL_MAX_BYTES:
        return more[-TAIL_MAX_BYTES:]
    return (before + more)[-TAIL_MAX_BYTES:]


def _pick(chunk: bytes, whole: bool) -> str | None:
    """The last non-empty line of a window, or None while the window may have cut it."""
    lines = [ln for ln in chunk.split(b"\n") if ln.strip()]
    if lines and (whole or len(lines) > 1):
        return lines[-1].decode("utf-8", "replace")
    return None


def _last_of(tail: bytes, size: int) -> str:
    """`_last_line` of ``size`` bytes already read, given their `_window`."""
    window = TAIL_WINDOW_BYTES
    while window <= TAIL_MAX_BYTES:
        line = _pick(tail[-window:], size <= window)
        if line is not None:
            return line
        window *= 2
    return ""


def _last_line(path: Path) -> str:
    """Read the final non-empty line without reading the file.

    Seeks a small window from the end and grows it. Bounded at 64 KiB: an event larger
    than that is a bug elsewhere, and the bounded read keeps the clock cheap on NFS.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return ""
    if size == 0:
        return ""
    window = TAIL_WINDOW_BYTES
    with path.open("rb") as fh:
        while window <= TAIL_MAX_BYTES:
            fh.seek(max(0, size - window))
            line = _pick(fh.read(), size <= window)
            if line is not None:
                return line
            window *= 2
    return ""
