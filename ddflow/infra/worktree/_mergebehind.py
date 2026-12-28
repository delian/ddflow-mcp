"""Files whose git index fell behind HEAD: on disk they are HEAD's, and an older committed version (or
none) is staged (Bprimary-index-stale-after-merge). git refuses every merge over them, and committing
them takes the newer version back. Read only."""

from __future__ import annotations

import shlex
from collections.abc import Iterator, Sequence
from pathlib import Path

from .. import git as G
from .. import worktree as _W
from ._mergeroll_git import _literal
from ._mergeroll_inspect import _disk_blob

_NONE = "000000"  #: the mode git shows for a side that has no such file
#: Characters of names given to one process: the shortest command line there is, Windows', holds 32767.
_PER_CALL = 24_000

Entry = tuple[str, str, str, str, str]  #: old mode, new mode, old blob, new blob, path


def _calls(paths: Sequence[str]) -> Iterator[list[str]]:
    """``paths`` in parts that each fit one command line, quoted; a name longer than that is alone."""
    part: list[str] = []
    size = 0
    for path in paths:
        length = len(shlex.quote(_literal(path)).encode("utf-8", "surrogateescape")) + 1
        if part and size + length > _PER_CALL:
            yield part
            part, size = [], 0
        part.append(path)
        size += length
    if part:
        yield part


def _raw(tree: Path, verb: str, *args: str) -> list[Entry] | None:
    """Each entry `git <verb> --raw <args>` lists; None when git could not say."""
    r = _W.git(tree, verb, "--raw", "--no-abbrev", "--no-renames", "-z", *args, z=True, timeout=G.LISTING_TIMEOUT)  # fmt: skip
    if not r.ok:
        return None
    found = []
    tokens = iter((r.out_bytes if r.out_bytes is not None else r.out.encode()).split(b"\0"))
    for token in tokens:
        if not token.strip().startswith(b":"):
            continue  # what separates the commits of a log
        old_mode, new_mode, old, new, _status = token.strip().decode("ascii")[1:].split()
        path = next(tokens, b"").decode("utf-8", "surrogateescape")
        found.append((old_mode, new_mode, old, new, path))
    return found


def _on_disk(tree: Path, paths: list[str]) -> dict[str, str]:
    """path -> the blob git would store for it now; "" for no file. One git cannot hash is left out."""
    there = {p for p in paths if (tree / p).exists() or (tree / p).is_symlink()}
    plain = {p for p in there if "\n" not in p and (tree / p).is_file() and not (tree / p).is_symlink()}  # fmt: skip
    found = {p: "" for p in paths if p not in there}
    if plain:
        asked = sorted(plain)
        names = "\n".join(asked).encode("utf-8", "surrogateescape")
        said = _W.git(tree, "hash-object", "--stdin-paths", input=names)
        if said.ok:
            found |= dict(zip(asked, said.out.split(), strict=True))
    odd = {p: _disk_blob(tree, p) for p in there - plain}  # a link, a line break
    return found | {p: blob for p, blob in odd.items() if blob}


def _staged(tree: Path) -> dict[str, tuple[str, str]] | None:
    """path -> the blobs (HEAD's, the index's; "" for none) of what is staged, but for a changed mode
    and an open conflict: those are somebody's. None when git could not say."""
    listed = _raw(tree, "diff", "--cached")
    unmerged = _W.git(tree, "diff", "--name-only", "--diff-filter=U", z=True).paths()
    if listed is None or unmerged is None:
        return None
    return {
        path: (old if old_mode != _NONE else "", new if new_mode != _NONE else "")
        for old_mode, new_mode, old, new, path in listed
        if path not in unmerged and old != new and (old_mode == new_mode or _NONE in (old_mode, new_mode))
    }  # fmt: skip


def fell_behind(tree: Path, listed: set[str]) -> tuple[set[str], set[str]]:
    """Those of the staged paths ``listed`` that nobody staged (something moved HEAD and the file and left the index),
    and those of which that is not known. A version that was never committed is somebody's."""
    staged = _staged(tree)
    if staged is None:
        return set(), set(listed)
    staged = {p: blobs for p, blobs in staged.items() if p in listed}
    disk = _on_disk(tree, sorted(staged))
    unknown = set(staged) - set(disk)
    same = {p for p, blob in disk.items() if blob == staged[p][0]}
    behind = {p for p in same if not staged[p][1]}
    for paths in _calls(sorted(same - behind)):
        # what a merge made of a path itself counts too, on every line of history
        how = ("--format=", "--full-history", "--diff-merges=first-parent")
        log = _raw(tree, "log", *how, "HEAD", "--", *map(_literal, paths))
        if log is None:
            unknown |= set(paths)
            continue
        known = {(e[4], blob) for e in log for blob in e[2:4]}
        behind |= {p for p in paths if (p, staged[p][1]) in known}
    return behind, unknown


def note(tree: Path, behind: list[str]) -> str:
    """What to do about them, by name: it unstages nothing else."""
    commands = " && ".join(
        f"git -C {shlex.quote(str(tree))} restore --staged -- "
        + " ".join(shlex.quote(_literal(p)) for p in paths)
        for paths in _calls(behind)
    )
    return (
        f"The git index is behind HEAD for {len(behind)} file(s): each is on disk as HEAD has "
        "it, and an older committed version (or none) is staged. Do NOT commit these, that takes "
        "the newer version back. Unless somebody staged them on purpose, this brings the index up "
        f"to HEAD and touches no file: `{commands}`"
    )
