"""The per-reader cursor of the change feed: what a reader has been DELIVERED (B-rc-changes).

One document per agent in ``.ddflow/local/seen/<agent>.json``: git-ignored, derived and
disposable (lose it and the reader is treated as fresh). It holds the Lamport mark delivered,
the log's shard sizes when it was taken (so an up-to-date reader costs one ``stat`` per shard
and reads no event), the times of the last delivery and last push, and per-kind counts.

The cursor advances ONLY for what a door actually delivered, never for what was merely
computed: a door calls `advance` after it emitted. B-mu-sync-check reuses this store for its
per-clone last look through `extra`, instead of a second file.

A late event another clone's shard brings in with a Lamport clock at or below the mark is
not seen by this cursor; `ddflow changes --since <lamport>` reads from any mark.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.digest import content_digest
from ..infra.localstore import LocalStore, StoreUnreadable

_SCHEMA = 1
_SAFE = re.compile(r"[^A-Za-z0-9._-]+")
_NAME_MAX = 64


@dataclass(frozen=True)
class Seen:
    """A reader's cursor. ``mark`` is None for a reader that has never looked."""

    mark: int | None = None
    sizes: tuple[tuple[str, int], ...] = ()
    at: float = 0.0
    pushed_at: float = 0.0
    counts: dict[str, int] = field(default_factory=dict)
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def fresh(self) -> bool:
        return self.mark is None


def _store(repo: Path) -> LocalStore:
    return LocalStore(Path(repo) / ".ddflow" / "local" / "seen", clock=CLOCK.wall)


def _name(reader: str) -> str:
    """The cursor file of ``reader``. A name the sanitising changes (or cuts) gets a short hash
    of the original, so two readers whose names differ only in punctuation never share one."""
    plain = _SAFE.sub("_", reader).strip("._")
    if plain == reader and len(plain) <= _NAME_MAX:
        return plain + ".json"
    tag = content_digest(reader, errors="replace", length=8)
    return f"{(plain or 'reader')[: _NAME_MAX - 9]}-{tag}.json"


def read(repo: Path, reader: str) -> Seen:
    """The reader's cursor; a missing or unreadable one is a fresh reader (derived data)."""
    try:
        raw = _store(repo).read(_name(reader), schema=_SCHEMA, default=None, derived=True)
    except (StoreUnreadable, OSError):
        return Seen()
    if not isinstance(raw, dict):
        return Seen()
    if not isinstance(raw.get("mark"), int) or isinstance(raw.get("mark"), bool):
        extra = raw.get("extra")  # only a last look was kept: no mark, so a fresh reader
        return Seen(extra=dict(extra) if isinstance(extra, dict) else {})
    try:
        sizes = tuple(
            (str(n), int(s))
            for n, s in (raw.get("sizes") or [])
            if isinstance(s, int) and not isinstance(s, bool)
        )
        counts = raw.get("counts")
        extra = raw.get("extra")
        return Seen(
            mark=raw["mark"],
            sizes=sizes,
            at=float(raw.get("at") or 0.0),
            pushed_at=float(raw.get("pushed_at") or 0.0),
            counts=dict(counts) if isinstance(counts, dict) else {},
            extra=dict(extra) if isinstance(extra, dict) else {},
        )
    except (TypeError, ValueError):  # a hand-edited or foreign document: a fresh reader
        return Seen()


def advance(
    repo: Path,
    reader: str,
    mark: int,
    sizes: tuple[tuple[str, int], ...],
    *,
    delivered: dict[str, int] | None = None,
    pushed: bool = False,
    extra: dict[str, Any] | None = None,
) -> Seen:
    """Record that everything up to ``mark`` was DELIVERED to ``reader`` (never lowers the
    mark). ``pushed`` stamps the push time the throttle reads; ``delivered`` adds to the
    per-kind counts; ``extra`` sets (None: removes) keys of the reader's extras in the SAME
    write, so a mark and the state that goes with it never land apart."""
    now = CLOCK.wall()

    def fn(cur: Any) -> dict[str, Any]:
        cur = cur if isinstance(cur, dict) else {}
        counts = dict(cur.get("counts") or {})
        for kind, n in (delivered or {}).items():
            counts[kind] = int(counts.get(kind, 0)) + n
        keep = dict(cur.get("extra") or {})
        for k, v in (extra or {}).items():
            if v is None:
                keep.pop(k, None)
            else:
                keep[k] = v
        return {
            **cur,
            **({"extra": keep} if extra is not None else {}),
            "mark": max(mark, int(cur.get("mark") or 0)),
            "sizes": [list(s) for s in sizes],
            "at": now,
            "pushed_at": now if pushed else float(cur.get("pushed_at") or 0.0),
            "counts": counts,
        }

    _store(repo).update(_name(reader), fn, schema=_SCHEMA, default={}, derived=True)
    return read(repo, reader)


def start(repo: Path, reader: str, mark: int, sizes: tuple[tuple[str, int], ...]) -> bool:
    """Start a FRESH reader's cursor at ``mark``, the freshness re-checked under the document's
    lock (two first-time starts never race past each other's events); True when it started one.
    A document nobody can parse is derived data and is rebuilt under the same lock (the store
    reads it as absent); a file that cannot be read at all starts nothing (False)."""
    now = CLOCK.wall()
    started = False

    def fn(cur: Any) -> dict[str, Any]:
        nonlocal started
        cur = cur if isinstance(cur, dict) else {}
        if isinstance(cur.get("mark"), int) and not isinstance(cur.get("mark"), bool):
            return cur  # someone started it meanwhile: never move it
        started = True
        return {**cur, "mark": mark, "sizes": [list(s) for s in sizes], "at": now,
                "pushed_at": 0.0, "counts": {}}  # fmt: skip

    try:
        _store(repo).update(_name(reader), fn, schema=_SCHEMA, default={}, derived=True)
    except StoreUnreadable:  # an unreadable FILE (permissions, encoding): nothing to start
        return False
    return started


def set_extra(repo: Path, reader: str, key: str, value: Any) -> None:
    """Keep ``value`` under ``key`` in the reader's document (B-mu-sync-check's last look)."""

    def fn(cur: Any) -> dict[str, Any]:
        cur = dict(cur) if isinstance(cur, dict) else {}
        extra = dict(cur.get("extra") or {})
        extra[key] = value
        cur["extra"] = extra
        return cur

    _store(repo).update(_name(reader), fn, schema=_SCHEMA, default={}, derived=True)
