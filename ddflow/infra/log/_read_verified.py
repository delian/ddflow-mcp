"""Exact consumed-prefix evidence for one uncached event-log read."""

from __future__ import annotations

import threading
from pathlib import Path

from ...core.events import Event
from ...core.gcpause import paused
from .. import fsio
from ._parse import _Delta

#: The uncached read hands its evidence to a verified read on the same thread through this single slot
#: (the log directory it belongs to, the stamps, the ids no stamp covers): one slot is
#: overwritten by the next read, so nothing accumulates, and `read_verified` resets it before its
#: own read, so no other thread's or log's read can stand in for it.
_HANDOFF = threading.local()

#: The one re-entrant lock of every read that touches the process-wide parse and merge caches
#: (`read_all`, `_read_shard`, `read_verified`): two log objects of one directory share those
#: caches, and there is no per-directory registry to grow.
READ_LOCK = threading.RLock()

_Stamps = dict[str, tuple[int, str, int, bool]]


def hand_over(log, deltas: list[tuple[Path, _Delta]]) -> None:
    """Record the evidence of the read this thread just finished (called by the uncached read)."""
    _HANDOFF.slot = (Path(log.dir), _verified_stamps(deltas), _uncommitted(deltas))


def _take(log) -> tuple[_Stamps, set[str]]:
    slot = getattr(_HANDOFF, "slot", None)
    _HANDOFF.slot = None
    return slot[1:] if slot is not None and slot[0] == Path(log.dir) else ({}, set())


def _verified_stamps(deltas: list[tuple[Path, _Delta]]) -> _Stamps:
    return {
        p.name: (
            d.stamp[0],
            d.stamp[1],
            d.whole[-1].lamport if d.whole else 0,
            d.skipped > d.stamp[2],  # the torn tail is already in `skipped`
        )
        for p, d in deltas
        if d.stamp is not None
    }


def _uncommitted(deltas: list[tuple[Path, _Delta]]) -> set[str]:
    """Ids of events read only from an unterminated fragment: no mark or digest covers them."""
    torn = {e.id or e.compute_id() for _, d in deltas for e in d.torn}
    if torn:
        torn.difference_update(e.id or e.compute_id() for _, d in deltas for e in d.whole)
    return torn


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
    without a second history parse. Only events inside a consumed prefix are returned: one
    from an unterminated fragment, which ``read_all`` does show, has no evidence.
    """
    with READ_LOCK:
        log.skipped_lines = 0
        log._discard_disabled_snapshots()
        live = log.shards()
        _HANDOFF.slot = None
        with paused():  # never through the read memo: a memo hit carries no evidence
            events = log._read_all_uncached(live, snapshot)
        # Proof consumers must not mistake a complete JSON fragment for a committed
        # JSONL record. Only the final byte is read for every live shard, without the events lock.
        stamps, uncommitted = _take(log)
        if uncommitted:
            events = [e for e in events if (e.id or e.compute_id()) not in uncommitted]
        # A shard whose torn tail the parse already counted is not counted a second time.
        counted = {name for name, value in stamps.items() if value[3]}
        log.skipped_lines += _unterminated_shards(log, [p for p in live if p.name not in counted])
        marks: list[list] = [[name, value[0], value[2]] for name, value in stamps.items()]
        return events, marks, {name: value[1] for name, value in stamps.items()}
