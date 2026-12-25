"""Git reads used to validate merge put-back ownership without mutating repository state."""

from __future__ import annotations

import re
from pathlib import Path

from .. import git as G
from .. import worktree as _W

#: What ddflow writes into a git lock file it takes itself: git leaves its own locks empty or
#: holds the new content in them, so this says whose it is.
OWN_LOCK = b"ddflow merge put-back\n"
#: A full object id as git prints it (SHA-1 or SHA-256).
_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def _literal(path: str) -> str:
    """``path`` as a LITERAL pathspec: a file named ``pkg*`` must never match ``pkg-one``."""
    return f":(literal){path}"


def _own_paths(tree: Path, start: str, result: str) -> list[str] | None:
    """Every path the merge wrote: where its result tree differs from the head it started
    from -- the branch's changes, auto-combined files, file AND directory rename targets,
    conflicts. Listed through `W.git`'s NUL-delimited result, so any file name round-trips.
    None when git cannot say (nothing is then put back)."""
    return _W.git(
        tree,
        "diff",
        "--name-only",
        "--no-renames",
        start,
        result,
        z=True,
        timeout=G.LISTING_TIMEOUT,
    ).paths()


def _blob(tree: Path, spec: str) -> str:
    r = _W.git(tree, "rev-parse", "-q", "--verify", spec)
    return r.out if r.ok else ""


def _merge_result(tree: Path, start: str, source: str) -> str | None:
    """The tree a merge of ``source`` into ``start`` produces (conflicted files hold their
    markers, as the merge wrote them), or None when git cannot compute it (git < 2.38)."""
    r = _W.git(tree, "merge-tree", "--write-tree", "--no-messages", start, source)
    first = (r.out or "").splitlines()[0].strip() if r.out else ""
    return first if r.code in (0, 1) and _OID.fullmatch(first) else None


def _index_records(tree: Path, path: str) -> list[tuple[str, str, str, str]] | None:
    """Exact NUL-delimited index records; quoted text cannot represent arbitrary file names."""
    r = _W.git(tree, "ls-files", "-s", "-z", "--", _literal(path), z=True)
    if not r.ok:
        return None
    payload = r.out_bytes if r.out_bytes is not None else r.out.encode()
    records = []
    for entry in payload.split(b"\0"):
        if not entry:
            continue
        metadata, reported = entry.split(b"\t", 1)
        mode, blob, stage = [*metadata.decode("ascii").split(), "", "", ""][:3]
        records.append((mode, blob, stage, reported.decode("utf-8", "surrogateescape")))
    return records


def _staged_entry(tree: Path, path: str) -> tuple[str, str] | None:
    """``(mode, blob)`` of the stage-0 index entry, ("", "") for absence, None if unreadable."""
    records = _index_records(tree, path)
    if records is None:
        return None
    for mode, blob, stage, reported in records:
        if reported != path:
            continue  # a literal directory pathspec also matches its children
        return (mode, blob) if stage == "0" else ("", "")
    return ("", "")


def _unmerged_entries(tree: Path, path: str) -> tuple[tuple[str, str, str], ...] | None:
    """All stage-1/2/3 ``(mode, blob, stage)`` entries, or None when unreadable."""
    records = _index_records(tree, path)
    if records is None:
        return None
    return tuple(
        (mode, blob, stage)
        for mode, blob, stage, reported in records
        if reported == path and stage in {"1", "2", "3"}
    )


def _result_entry(tree: Path, result: str, path: str) -> tuple[str, str] | None:
    """``(mode, blob)`` of ``path``, ("", "") for confirmed absence, None if unreadable."""
    r = _W.git(tree, "ls-tree", result, "-z", "--", _literal(path), z=True)
    if not r.ok:
        return None
    payload = r.out_bytes if r.out_bytes is not None else r.out.encode()
    metadata = payload.split(b"\0", 1)[0].split(b"\t", 1)[0]
    mode, _kind, blob = [*metadata.decode("ascii").split(), "", "", ""][:3]
    return (mode, blob)


def _core_symlinks_disabled(tree: Path) -> bool | None:
    """Git's core.symlinks value (unset = enabled), or None when it cannot be read."""
    r = _W.git(tree, "config", "--type=bool", "core.symlinks")
    unset = r.code == 1 and not r.unavailable and not r.out and not r.err
    if not r.ok and not unset:
        return None
    return bool(r.ok and r.out == "false")


def _owner_executable(tree: Path, on_disk: Path) -> tuple[bool, bool | None]:
    """``(known, owner-exec)``; None ignores bits when fileMode is confirmed false."""
    r = _W.git(tree, "config", "--type=bool", "core.fileMode")
    unset = r.code == 1 and not r.unavailable and not r.out and not r.err
    if not r.ok and not unset:
        return False, None
    if r.ok and r.out == "false":
        return True, None
    try:
        mode = on_disk.stat().st_mode
    except OSError:
        return False, None
    return True, bool(mode & 0o100)
