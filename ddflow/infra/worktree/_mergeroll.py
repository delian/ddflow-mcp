"""Putting back a merge that git could neither commit nor abort (Bb7272fbc5d).

On shared main another agent can commit (its event log) while `ddflow merge` runs: git's
merge commit then fails with ``cannot lock ref 'HEAD'`` after the merge was already staged
and written into the tree, and ``git merge --abort`` / ``git reset --merge`` can fail too
(``Entry '<another agent's file>' not uptodate``). The tree was left with the item's files
staged and written in the PRIMARY checkout. This module puts back ONLY what the merge itself
staged: a path whose working copy still equals what the merge staged is restored from HEAD
(or removed, if HEAD lacks it); a path someone changed since is only unstaged, its working
copy kept. MERGE_HEAD is then dropped with ``git merge --quit``, which touches no file.
"""

from __future__ import annotations

from pathlib import Path

from .. import worktree as _W

#: git's words for a merge commit that lost the race for HEAD to another commit.
_RACE = ("cannot lock ref 'HEAD'", "update_ref failed for ref 'HEAD'")


def _lost_race(err: str) -> bool:
    return any(words in (err or "") for words in _RACE)


def _staged(tree: Path) -> list[str] | None:
    r = _W.git(tree, "diff", "--cached", "--name-only", "--no-renames", "-z")
    return [p for p in r.out.split("\0") if p] if r.ok else None


def _put_back_one(tree: Path, path: str) -> str:
    """Put back one staged path; the reason it could not, or ""."""
    untouched = _W.git(tree, "diff", "--quiet", "--", path).ok  # working copy == staged
    if not untouched:
        r = _W.git(tree, "restore", "--staged", "--", path)
        return "" if r.ok else f"{path}: {r.err}"
    if _W.git(tree, "cat-file", "-e", f"HEAD:{path}").ok:
        r = _W.git(tree, "restore", "--staged", "--worktree", "--source=HEAD", "--", path)
        return "" if r.ok else f"{path}: {r.err}"
    # Added by the merge and untouched since: git removes the index entry and the file.
    r = _W.git(tree, "rm", "-f", "--quiet", "--", path)
    return "" if r.ok else f"{path}: {r.err}"


def _put_back(tree: Path) -> tuple[list[str], list[str]]:
    """``(paths put back, problems)`` after a merge git could not commit or abort."""
    paths = _staged(tree)
    if paths is None:
        return [], ["git could not list the staged paths"]
    problems = [p for p in (_put_back_one(tree, path) for path in paths) if p]
    if _W.git(tree, "rev-parse", "-q", "--verify", "MERGE_HEAD").ok:
        quit_ = _W.git(tree, "merge", "--quit")
        if not quit_.ok:
            problems.append(f"MERGE_HEAD: {quit_.err}")
    return paths, problems
