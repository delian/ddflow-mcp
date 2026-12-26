"""The check of the event commit: it runs no hooks, so what the commit check refuses is refused
here (bug Bf712a904e0). Also the names the two modules share."""

from __future__ import annotations

import contextlib
import re
from pathlib import Path

from ..config import Config
from ..core.secret_shapes import line_hit
from ..infra import worktree as W

EVENTS = ".ddflow/events"
#: Out-of-line gate evidence (B-gap-log-scale): committed with the shards that name it.
BLOBS = ".ddflow/blobs"
#: How a shard line names a blob: the stub's (and the repro link's) `sha256:<hex>`.
NAMED = re.compile(rb"sha256:([0-9a-f]{64})")


def names(files: dict[str, bytes]) -> set[str]:
    """The blob digests the shards among ``files`` name."""
    return {
        m.decode()
        for rel, data in files.items()
        if rel.endswith(".jsonl")
        for m in NAMED.findall(data)
    }


def refused(repo: Path, taken: dict[str, bytes], shown: int) -> str:
    """Take out of ``taken`` each shard or evidence blob whose NEW lines hold what the commit
    check refuses (`[enforce].event_secrets`), with the blobs only a refused shard names, and
    say where (``shown`` places at most): never the value."""
    mode = Config.load(repo).enforce.event_secrets
    if mode == "off":
        return ""
    found, gone = [], {}
    for rel in list(taken):
        # bytes: git's text is stripped, and a line is compared as it stands
        old = W.git(repo, "cat-file", "blob", f"HEAD:{rel}", binary=True)
        known = set(_lines(old.out_bytes or b"")) if old.ok else set()
        hits = [
            f"{rel}:{n} ({shape})"
            for n, line in enumerate(_lines(taken[rel]), 1)
            if line.strip() and line not in known and (shape := line_hit(line))
        ]
        if hits:
            found += hits
            if mode == "block":
                gone[rel] = taken.pop(rel)
    if not found:
        return ""
    orphaned = names(gone) - _still_named(repo, gone)
    for rel in [r for r in taken if r.startswith(BLOBS + "/") and Path(r).stem in orphaned]:
        del taken[rel]
    done = "left out" if mode == "block" else "committed with a warning"
    return f"{done}, a line looks like a credential: {', '.join(found[:shown])}"


def _still_named(repo: Path, gone: dict[str, bytes]) -> set[str]:
    """The blob digests a surviving event names: of every shard here, and of a refused shard
    what HEAD already holds. A blob one of them needs is not withheld."""
    files = {}
    for shard in (repo / EVENTS).glob("*.jsonl"):
        rel = f"{EVENTS}/{shard.name}"
        if rel in gone:
            old = W.git(repo, "cat-file", "blob", f"HEAD:{rel}", binary=True)
            files[rel] = old.out_bytes or b"" if old.ok else b""
        else:
            with contextlib.suppress(OSError):
                files[rel] = shard.read_bytes()
    return names(files)


def _lines(data: bytes) -> list[str]:
    return data.decode("utf-8", errors="replace").splitlines()
