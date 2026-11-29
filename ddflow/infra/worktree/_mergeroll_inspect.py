"""Post-merge working-tree inspection and ownership of MERGE_HEAD cleanup."""

from __future__ import annotations

from pathlib import Path

from .. import worktree as _W
from ._mergeroll_git import _blob


def _disk_blob(tree: Path, path: str) -> str:
    """The blob id git would store for the working copy of ``path`` ("" when it cannot tell):
    a symlink as its target text (git stores links, it never follows them), a file through the
    path's filters (`hash-object` applies them by default)."""
    on_disk = tree / path
    if on_disk.is_symlink():
        target = bytes(on_disk.readlink())  # raw bytes: a target need not be text
        r = _W.git(tree, "hash-object", "--stdin", input=target)
    elif on_disk.is_file():
        r = _W.git(tree, "hash-object", "--", path)
    else:
        return ""
    return r.out if r.ok else ""


def _left_on_disk(tree: Path, path: str, start: str) -> str:
    """One of the merge's paths that is no longer staged (an index entry dropped by a failed
    abort or by hand) but whose working copy is neither what ``start`` nor HEAD has: the merge's content
    may still be on disk, so it is reported, never silently counted as put back."""
    on_disk = tree / path
    known = {_blob(tree, f"{start}:{path}"), _blob(tree, f"HEAD:{path}")}  # before, or main now
    if not on_disk.exists() and not on_disk.is_symlink():
        return "" if "" in known else f"{path}: missing from disk, not staged; left as found"
    have = _disk_blob(tree, path)
    if have and have in known - {""}:
        return ""
    return f"{path}: not staged but its working copy is neither {start[:12]}'s nor HEAD's; left as found"


def _merge_head_identity(tree: Path) -> tuple[int, int, int, int] | bool | None:
    """Live marker identity: None when absent, False when its path is unreadable."""
    location = _W.git(tree, "rev-parse", "--path-format=absolute", "--git-path", "MERGE_HEAD")
    if not location.ok or not location.out:
        return False
    try:
        st = Path(location.out).lstat()
    except FileNotFoundError:
        return None
    except OSError:
        return False
    return st.st_dev, st.st_ino, st.st_ctime_ns, st.st_size


def _merge_head_is_current(tree: Path, initial: object) -> bool:
    """Only a known, unchanged attempt identity authorizes touching merge paths."""
    return initial is not False and _merge_head_identity(tree) == initial


def _drop_own_merge_head(
    tree: Path,
    source: str,
    initial: tuple[int, int, int, int] | bool | None = False,
) -> list[str]:
    """Drop an unchanged marker belonging to this merge; a same-commit replacement is a peer's."""
    current = _merge_head_identity(tree)
    if initial is False or current is False:
        return ["MERGE_HEAD: could not identify it; left alone"]
    if initial != current:
        return ["MERGE_HEAD changed identity during put-back: another merge is open; left alone"]
    probe = _W.git(tree, "rev-parse", "-q", "--verify", "MERGE_HEAD")
    if not probe.ok:  # absent is git's plain "no" (exit 1); anything else could not tell
        absent = probe.code == 1 and not probe.unavailable
        return [] if absent else [f"MERGE_HEAD: could not read it ({probe.err or probe.code})"]
    head = probe.out
    if head != _blob(tree, f"{source}^{{commit}}"):
        return [f"MERGE_HEAD names {head[:12]}, not {source}: another merge is open; left alone"]
    quit_ = _W.git(tree, "merge", "--quit")
    return [] if quit_.ok else [f"MERGE_HEAD: {quit_.err}"]
