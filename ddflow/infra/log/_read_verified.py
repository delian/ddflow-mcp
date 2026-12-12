"""Exact consumed-prefix evidence for one uncached event-log read."""

from __future__ import annotations

import threading
from pathlib import Path

from ...core.events import Event
from ...core.gcpause import paused
from .. import fsio
from ._memo import READ_LOCK
from ._parse import _Delta, _sorted_unique
from ._tail import _prefix_clock

#: The uncached read hands its evidence to a verified read on the same thread through this single slot
#: (the log directory it belongs to, the stamps, the committed events if a line was torn): one slot is
#: overwritten by the next read, so nothing accumulates, and `read_verified` resets it before its
#: own read, so no other thread's or log's read can stand in for it. A plain read records nothing.
_HANDOFF = threading.local()

#: In the slot while this thread's verified read wants the evidence of its own uncached read.
_WANTED = object()

#: Per shard: consumed size, digest, high Lamport mark, whether the parse saw an unterminated line,
#: and whether that line is still to be added to `skipped_lines`.
#: The "high" mark is `EventLog.mark(clock=True)`'s rule applied to the consumed prefix: the clock
#: of its LAST non-empty line, 0 when that line has none, not the shard's maximum (they differ
#: after a union merge). A consumer compares the two for equality; with no torn tail they read the
#: same line. It identifies what was read; do not take a clock from it.
_Stamps = dict[str, tuple[int, str, int, bool, bool]]


def hand_over(log, deltas: list[tuple[Path, _Delta]]) -> None:
    """Record the evidence of the read this thread just finished (called by the uncached read),
    when a verified read asked for it."""
    if getattr(_HANDOFF, "slot", None) is _WANTED:
        _HANDOFF.slot = (Path(log.dir), _verified_stamps(deltas), _committed(deltas))


def _take(log) -> tuple[_Stamps, list[Event] | None]:
    slot = getattr(_HANDOFF, "slot", None)
    _HANDOFF.slot = None
    return slot[1:] if isinstance(slot, tuple) and slot[0] == Path(log.dir) else ({}, None)


def _verified_stamps(deltas: list[tuple[Path, _Delta]]) -> _Stamps:
    stamps: _Stamps = {}
    for p, d in deltas:
        if d.stamp is None:
            continue
        counted = d.skipped > d.stamp[2]  # an unparseable torn line is already in `skipped`
        stamps[p.name] = (
            d.stamp[0],
            d.stamp[1],
            _prefix_clock(p, d.stamp[0]),
            counted or bool(d.torn),
            bool(d.torn) and not counted,
        )
    return stamps


def _committed(deltas: list[tuple[Path, _Delta]]) -> list[Event] | None:
    """The events of the consumed prefixes alone, or None when no line was torn (then the read's
    own result is exactly that). No mark or digest covers an unterminated line."""
    if not any(d.torn for _, d in deltas):
        return None
    return _sorted_unique([e for _, d in deltas for e in d.whole])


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
        _HANDOFF.slot = _WANTED
        try:
            with paused():  # never through the read memo: a memo hit carries no evidence
                events = log._read_all_uncached(live, snapshot)
        finally:
            stamps, committed = _take(log)
        # Proof consumers must not mistake a complete JSON fragment for a committed
        # JSONL record. Only the final byte is read for every live shard, without the events lock.
        if committed is not None:
            events = committed
        # A torn line the parse saw is counted from that same read, never again from the tail.
        seen = {name for name, value in stamps.items() if value[3]}
        log.skipped_lines += sum(value[4] for value in stamps.values())
        log.skipped_lines += _unterminated_shards(log, [p for p in live if p.name not in seen])
        marks: list[list] = [[name, value[0], value[2]] for name, value in stamps.items()]
        return events, marks, {name: value[1] for name, value in stamps.items()}
