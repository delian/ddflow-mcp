"""Files whose git index fell behind HEAD: on disk they are HEAD's, and an older committed version (or
none) is staged (Bprimary-index-stale-after-merge). git refuses every merge over them, and committing
them takes the newer version back. Read only; a fixed number of git calls, however many files. What
git cannot answer (more names than one command line holds, say) is not known, and nothing is named."""

from __future__ import annotations

import os
import shlex
from collections.abc import Iterator
from pathlib import Path

from .. import git as G
from .. import worktree as _W
from ._mergeroll_git import _literal

_NONE = "000000"  #: the mode git shows for a side that has no such file


def _raw(tree: Path, verb: str, *args: str) -> Iterator[tuple[str, str, str, str, str]]:
    """``(old mode, new mode, old blob, new blob, path)`` of each entry `git <verb> --raw <args>` lists;
    nothing when git could not say."""
    r = _W.git(tree, verb, "--raw", "--no-abbrev", "--no-renames", "-z", *args, z=True, timeout=G.LISTING_TIMEOUT)  # fmt: skip
    payload = (r.out_bytes if r.out_bytes is not None else r.out.encode()) if r.ok else b""
    tokens = iter(payload.split(b"\0"))
    for token in tokens:
        if not token.strip().startswith(b":"):
            continue  # what separates the commits of a log
        old_mode, new_mode, old, new, _status = token.strip().decode("ascii")[1:].split()
        yield old_mode, new_mode, old, new, next(tokens, b"").decode("utf-8", "surrogateescape")


def _as_head_has_it(tree: Path, blobs: dict[str, str]) -> set[str]:
    """Those of ``blobs`` (path -> HEAD's blob, "" for a file HEAD does not have) that are on disk
    just so. A link, or a name with a line break, is left out: not known, and the refusal then says
    only that it may be somebody's."""
    found = {p for p, blob in blobs.items() if not blob and not os.path.lexists(tree / p)}
    here = [
        p for p, blob in blobs.items()
        if blob and "\n" not in p and (tree / p).is_file() and not (tree / p).is_symlink()
    ]  # fmt: skip
    if not here:
        return found
    said = _W.git(tree, "hash-object", "--stdin-paths", input="\n".join(here).encode("utf-8", "surrogateescape"))  # fmt: skip
    ids = said.out.split() if said.ok else []
    return found | {p for p, oid in zip(here, ids, strict=False) if oid == blobs[p]}


def fell_behind(tree: Path) -> set[str]:
    """The staged paths that nobody staged: something moved HEAD and the file and left the index.
    A version that was never committed, a changed mode and an open conflict are somebody's."""
    head, staged = {}, {}
    for old_mode, new_mode, old, new, path in _raw(tree, "diff", "--cached"):
        here, there = old_mode != _NONE, new_mode != _NONE
        if old == new or (here and there and old_mode != new_mode):
            continue
        head[path], staged[path] = (old if here else ""), (new if there else "")
    unmerged = _W.git(tree, "diff", "--name-only", "--diff-filter=U", z=True).paths()
    if not head or unmerged is None:
        return set()
    same = _as_head_has_it(tree, head) - set(unmerged)
    asked = sorted(p for p in same if staged[p])
    known = set()
    if asked:
        for _om, _nm, old, new, path in _raw(
            tree, "log", "--format=", "HEAD", "--", *map(_literal, asked)
        ):
            known |= {(path, old), (path, new)}
    return {p for p in same if not staged[p] or (p, staged[p]) in known}


def note(tree: Path, behind: list[str]) -> str:
    """What to do about them, as one command that names each: it unstages nothing else. More names
    than a command line holds (about 2 MB) would need `--pathspec-from-file`."""
    files = " ".join(shlex.quote(_literal(p)) for p in behind)
    return (
        f"The git index is behind HEAD for {len(behind)} file(s): each is on disk as HEAD has "
        "it, and an older committed version (or none) is staged. Do NOT commit these, that takes "
        "the newer version back. Unless somebody staged them on purpose, this brings the index up "
        "to HEAD and touches no file: "
        f"`git -C {shlex.quote(str(tree))} restore --staged -- {files}`"
    )
