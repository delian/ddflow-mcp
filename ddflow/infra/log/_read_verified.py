"""Exact consumed-prefix evidence for one uncached event-log read."""

from __future__ import annotations

import threading
from pathlib import Path

from ...core.events import Event
from ...core.gcpause import paused
from .. import fsio
from ._memo import _READ_MEMO
from ._parse import _Delta

#: `read_all` hands its stamps to a verified read of the SAME log on the same thread: a
#: thread-local keyed by the log's directory, so neither another thread nor another log in the
#: process can reset or overwrite them.
_HANDOFF = threading.local()

#: One lock per log directory serializes verified reads of one log, whose `skipped_lines` and
#: snapshot bookkeeping live on the shared object; verified reads of different logs run freely.
_LOCKS: dict[Path, threading.RLock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(log) -> threading.RLock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(Path(log.dir), threading.RLock())


def hand_over(log, stamps: dict[str, tuple[int, str, int]]) -> None:
    """Record the stamps of the read this thread just finished (called by `read_all`)."""
    if not hasattr(_HANDOFF, "by_log"):
        _HANDOFF.by_log = {}
    _HANDOFF.by_log[Path(log.dir)] = stamps


def _verified_stamps(deltas: list[tuple[Path, _Delta]]) -> dict[str, tuple[int, str, int]]:
    return {
        p.name: (
            d.stamp[0],
            d.stamp[1],
            d.whole[-1].lamport if d.whole else 0,
        )
        for p, d in deltas
        if d.stamp is not None
    }


def _unterminated_shards(log, live: list[Path]) -> int:
    """Count unreadable or unterminated shards without replaying their histories."""
    skipped = 0
    for path in live:
        try:
            tail, size = fsio.read_tail_nofollow(path, 1)
            if size and tail != b"\n":
                skipped += 1
        except (OSError, ValueError):
            # An unread shard must not hide a later shard's missing terminator.
            skipped += 1
    return skipped


def read_verified(log, *, snapshot: bool = False) -> tuple[list[Event], list[list], dict[str, str]]:
    """Read events and their exact consumed-prefix marks/digests from one uncached pass.

    A metadata-only mark cannot show that the parsed bytes are still current. Returning
    both from the same deltas lets a transactional publisher revalidate that exact read
    without a second history parse. Torn/suspect shards are omitted as in ``read_all``.
    """
    with _lock_for(log):
        log.skipped_lines = 0
        log._discard_disabled_snapshots()
        live = log.shards()
        _HANDOFF.by_log = getattr(_HANDOFF, "by_log", {})
        _HANDOFF.by_log[Path(log.dir)] = {}
        memo = _READ_MEMO.get()
        if memo is not None:
            memo.pop((log.dir, snapshot), None)
        with paused():
            events = log.read_all(snapshot=snapshot)
        # Proof consumers must not mistake a complete JSON fragment for a committed
        # JSONL record. Only the final byte is read for every live shard, outside locks.
        log.skipped_lines += _unterminated_shards(log, live)
        stamps = _HANDOFF.by_log.pop(Path(log.dir), {})
        marks: list[list] = [[name, size, high] for name, (size, _digest, high) in stamps.items()]
        return events, marks, {name: value[1] for name, value in stamps.items()}
