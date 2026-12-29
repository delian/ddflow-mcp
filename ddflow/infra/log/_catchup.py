"""What was appended to the log since a read, found without re-reading the log
(Block-replay-under-events-lock).

`capture` BEFORE a read remembers where each shard ended; `appended` later returns the events
written since, at the price of a `stat` per shard and a read of what grew. It answers only
when every change is provably an append: `None` means "read the whole log again", never
"nothing changed".
"""

from __future__ import annotations

import stat
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from pathlib import Path

from ...core.digest import hasher
from ...core.events import TAIL_MAX_BYTES, TAIL_WINDOW_BYTES, Event
from ._parse import _READ_CHUNK, _parse_lines

#: Bytes before a shard's consumed end that must still be there for what follows them to
#: count as appended: a rewrite that moved or changed the last line fails the comparison.
ANCHOR_BYTES = 256


@dataclass(frozen=True, slots=True)
class _Seen:
    """One shard at capture: its stat signature, the end of its last whole line, and the bytes
    just before that end."""

    sig: tuple[int, int, int, int]  # size, mtime_ns, ctime_ns, inode
    end: int
    anchor: bytes


Cursor = dict[str, _Seen]


def _sig(st: stat.stat_result) -> tuple[int, int, int, int]:
    return st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino


def _scan(directory: Path) -> dict[str, tuple[int, int, int, int]]:
    """Shard name -> stat signature; the same files `EventLog.shards` lists."""
    out: dict[str, tuple[int, int, int, int]] = {}
    try:
        paths = list(directory.iterdir())
    except FileNotFoundError:
        return out  # no log yet
    for p in paths:
        if not p.name.endswith(".jsonl") or p.name.startswith("."):
            continue
        try:
            st = p.lstat()
        except FileNotFoundError:
            continue  # gone mid-scan: the missing name reads as a change, the rest still count
        if stat.S_ISREG(st.st_mode):  # no symlink, directory or FIFO is a shard
            out[p.name] = _sig(st)
    return out


def _whole_end(path: Path, size: int) -> tuple[int, bytes]:
    """(end of the last whole line at or before ``size``, the anchor bytes before that end)."""
    window = TAIL_WINDOW_BYTES
    with path.open("rb") as fh:
        while True:
            start = max(0, size - window)
            fh.seek(start)
            chunk = fh.read(size - start)
            cut = chunk.rfind(b"\n") + 1
            if cut or not start or window >= TAIL_MAX_BYTES:
                end = start + cut if cut else 0
                fh.seek(max(0, end - ANCHOR_BYTES))
                return end, fh.read(min(end, ANCHOR_BYTES))
            window *= 2


def _seen(path: Path, sig: tuple[int, int, int, int]) -> _Seen:
    end, anchor = _whole_end(path, sig[0])
    return _Seen(sig, end, anchor)


def capture(directory: Path) -> Cursor:
    """Where every shard ends now. Take it BEFORE the read it describes: a line appended in
    between is then reported twice (and dropped by its id), never missed."""
    out: Cursor = {}
    for name, sig in _scan(directory).items():
        try:
            out[name] = _seen(directory / name, sig)
        except FileNotFoundError:
            continue  # gone since the scan: the read will not see it either
    return out


def prefix_digests(directory: Path, cursor: Cursor) -> dict[str, str]:
    """The content hash of what ``cursor`` says was consumed of each shard. For a view that is kept
    for long: the anchor `_grown` compares misses an edit further up."""
    return {n: _prefix(directory / n, seen.end) for n, seen in cursor.items()}


def unchanged(directory: Path, cursor: Cursor) -> bool:
    """Whether every shard of ``cursor`` is still the file that was read for it."""
    return all(_sig((directory / n).lstat()) == seen.sig for n, seen in cursor.items())


def _prefix(path: Path, end: int) -> str:
    h = hasher()
    with path.open("rb") as fh:
        while block := fh.read(min(end, _READ_CHUNK)):
            h.update(block)
            end -= len(block)
    return h.hexdigest()


def _grown(path: Path, old: _Seen) -> tuple[bytes, _Seen] | None:
    """The whole lines written after ``old.end``, and the shard as seen now; None unless the
    bytes before it are still there and what follows ends with a newline."""
    sig = _sig(path.lstat())  # before the read: a later write then shows as a change
    with path.open("rb") as fh:
        if sig[3] != old.sig[3] or sig[0] <= old.sig[0]:
            return None  # replaced, shortened, or rewritten without growing
        fh.seek(old.end - len(old.anchor))
        if fh.read(len(old.anchor)) != old.anchor:
            return None
        data = fh.read()
    if not data.endswith(b"\n"):
        return None  # a torn append: only a whole read reports it
    end = old.end + len(data)
    return data, _Seen(sig, end, (old.anchor + data)[-ANCHOR_BYTES:])


def since(directory: Path, marks: dict[str, int]) -> list[Event] | None:
    """The events each named shard holds past its mark (a size it had at a line boundary), in
    log order, for a HINT that kept only sizes; None when a mark no longer ends a line. Weaker
    than `appended`, which also checks what came before: never decide a write from it."""
    events: list[Event] = []
    for name, mark in marks.items():
        try:
            with (directory / name).open("rb") as fh:
                fh.seek(max(0, mark - 1))
                data = fh.read()
        except OSError:
            return None
        if mark:
            if not data.startswith(b"\n"):
                return None  # shorter than the mark, or rewritten
            data = data[1:]
        if data and not data.endswith(b"\n"):
            return None
        fresh, skipped = _parse_lines(data)
        if skipped:
            return None
        events.extend(fresh)
    events.sort(key=Event.sort_key)
    return events


def appended(
    directory: Path, cursor: Cursor, seen: AbstractSet[str]
) -> tuple[list[Event], Cursor] | None:
    """(events appended since ``cursor`` whose id is not in ``seen``, in log order; the cursor
    after them), or None when some shard changed in any way but an append. Every writer holds
    the append lock, so a caller that holds it gets every event there is."""
    now = _scan(directory)
    if not cursor.keys() <= now.keys():
        return None  # a shard is gone
    after = dict(cursor)
    events: list[Event] = []
    for name, sig in now.items():
        old = cursor.get(name)
        if old is not None and old.sig == sig:
            continue
        try:
            got = _grown(directory / name, old or _Seen((0, 0, 0, sig[3]), 0, b""))
        except OSError:
            return None
        if got is None:
            return None
        data, after[name] = got
        fresh, skipped = _parse_lines(data)
        if skipped:
            return None
        events.extend(e for e in fresh if e.id not in seen)
    events.sort(key=Event.sort_key)
    return events, after
