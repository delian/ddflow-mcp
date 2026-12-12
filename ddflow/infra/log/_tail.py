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


def _prefix_clock(path: Path, end: int) -> int:
    """`EventLog.mark`'s clock for the first ``end`` bytes of a shard."""
    try:
        return _line_clock(_last_line(path, end))
    except FileNotFoundError:
        return 0  # vanished since the parse: the consumer's revalidation cannot match anyway


def _last_line(path: Path, end: int | None = None) -> str:
    """Read the final non-empty line (of the first ``end`` bytes) without reading the file.

    Seeks a small window from the end and grows it. Bounded at 64 KiB: an event larger
    than that is a bug elsewhere, and the bounded read keeps the clock cheap on NFS.
    """
    try:
        size = path.stat().st_size
    except OSError:
        return ""
    if end is not None:
        size = min(size, end)
    if size == 0:
        return ""
    window = TAIL_WINDOW_BYTES
    with path.open("rb") as fh:
        while window <= TAIL_MAX_BYTES:
            fh.seek(max(0, size - window))
            chunk = fh.read() if end is None else fh.read(size - fh.tell())
            lines = [ln for ln in chunk.split(b"\n") if ln.strip()]
            if lines and (size <= window or len(lines) > 1):
                return lines[-1].decode("utf-8", "replace")
            window *= 2
    return ""
