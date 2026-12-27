"""What the index remembers of each shard it was built from, and whether that still holds
(B-IDX-stale-per-shard).

Totals over all shards (bytes, highest clock) miss a rewrite that keeps the size, and one shard
that shrinks while another grows. So each shard is compared on its own: its size, then a signature
of the file, and only where that changed its content.
"""

from __future__ import annotations

import contextlib
import json
from pathlib import Path
from typing import Any, NamedTuple

from ...adapters.clock import DEFAULT as CLOCK
from ...adapters.fsio import atomic_write
from ...core import digest as D
from ._fingerprint import META_MARK, META_SHARD_DIGESTS

META_SIGNATURES = "shard_signatures"
#: Beside the index: signatures that were confirmed after it was built (`Confirmed`).
CONFIRMED_SUFFIX = "-signatures"
#: A file written this shortly before it was looked at can be written again without any of its
#: times changing, so that look says nothing. Longer than the coarsest tick of file times in use
#: (two seconds, on FAT); not a setting, because a shorter one would be wrong somewhere.
_SETTLED_NS = 3_000_000_000


class ShardMark(NamedTuple):
    size: int
    digest: str
    #: "" when the file was too fresh for its times to tell a later write.
    signature: str = ""


def signature(st: Any) -> str:
    """Anything that writes to a file, or puts another in its place, changes this."""
    return f"{st.st_mtime_ns}/{st.st_ctime_ns}/{st.st_ino}"


def read_marked(path: Path) -> tuple[bytes, str]:
    """The shard's bytes and the signature it had while they were read: "" when that changed
    meanwhile, or is too fresh to tell a later write."""
    now, before = CLOCK.wall_ns(), path.stat()
    data = path.read_bytes()
    settled = now - max(before.st_mtime_ns, before.st_ctime_ns) > _SETTLED_NS
    held = settled and signature(path.stat()) == signature(before)
    return data, signature(before) if held else ""


def as_meta(marks: dict[str, ShardMark]) -> dict[str, str]:
    """The rows of `meta` that hold ``marks``."""
    names = sorted(marks)
    return {
        META_MARK: json.dumps({n: marks[n].size for n in names}),
        META_SHARD_DIGESTS: json.dumps({n: f"{marks[n].size}/{marks[n].digest}" for n in names}),
        META_SIGNATURES: json.dumps({n: marks[n].signature for n in names}),
    }


def from_meta(rows: dict[str, str]) -> dict[str, ShardMark] | None:
    """The marks `as_meta` wrote; None on any incoherence, and for an index written before the
    marks existed. One without signatures has "" for each: its shards are compared by content."""
    try:
        sizes, digests = json.loads(rows[META_MARK]), json.loads(rows[META_SHARD_DIGESTS])
        signatures = json.loads(rows.get(META_SIGNATURES, "{}"))
        out = {}
        for name, spec in digests.items():
            size, slash, hexed = str(spec).partition("/")
            if not slash or not hexed or not size.isdigit() or sizes[name] != int(size):
                return None
            out[name] = ShardMark(int(size), hexed, str(signatures.get(name, "")))
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    return out if out.keys() == sizes.keys() else None


class Confirmed:
    """Signatures learnt since the index was built: name -> [digest, signature], in a file beside
    it, because a published index is never written to. An active shard was mostly written just
    before the build, when its times said nothing; without this it would be read on every look. A
    hint only: an entry counts for its digest alone, and a lost or broken file costs one look."""

    def __init__(self, index: Path) -> None:
        self.path = index.with_name(index.name + CONFIRMED_SUFFIX)

    def load(self) -> dict[str, list[str]]:
        try:
            found = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return found if isinstance(found, dict) else {}

    def add(self, learnt: dict[str, list[str]]) -> None:
        with contextlib.suppress(OSError):  # a folder that cannot be written: looked at again
            atomic_write(self.path, json.dumps(self.load() | learnt))


def moved(marks: dict[str, ShardMark], shards: list[Path], confirmed: Confirmed) -> bool:
    """Whether any shard is not what ``marks`` say, or one came or went. One `stat` per shard, and
    the content only of those of the same size whose signature changed or is not known; what that
    confirms is remembered. A shard that cannot be read counts as moved."""
    if {p.name for p in shards} != marks.keys():
        return True
    try:
        doubtful, known = [], None
        for p in shards:  # every size first: it costs nothing and settles most
            st, mark = p.stat(), marks[p.name]
            if st.st_size != mark.size:
                return True
            if (now := signature(st)) == mark.signature:
                continue
            known = confirmed.load() if known is None else known
            if known.get(p.name) != [mark.digest, now]:
                doubtful.append(p)
        learnt = {}
        for p in doubtful:
            data, held = read_marked(p)
            digest = D.hasher(data).hexdigest()
            if digest != marks[p.name].digest:
                return True
            if held:
                learnt[p.name] = [digest, held]
    except OSError:
        return True
    if learnt:
        confirmed.add(learnt)
    return False
