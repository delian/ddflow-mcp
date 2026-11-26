"""Putting back a merge that git could neither commit nor abort (Bb7272fbc5d).

On shared main another agent can commit (its event log) while `ddflow merge` runs: git's
merge commit then fails with ``cannot lock ref 'HEAD'`` after the merge was already staged
and written into the tree, and ``git merge --abort`` / ``git reset --merge`` can fail too
(``Entry '<another agent's file>' not uptodate``). The tree was left with the item's files
staged and written in the PRIMARY checkout.

This module puts back ONLY the merge's own paths: those the merged branch changed since its
merge base with HEAD (`_own_paths`; git refuses a merge over staged changes on any of them,
so before the merge each one's index equalled HEAD). Another agent's staged or dirty file
outside that set is never read or touched. For each own path that is staged or unmerged:

* its working copy still equals what the merge staged (or it is a conflict the merge wrote):
  restored from HEAD, or removed when HEAD lacks it;
* someone changed it since the merge wrote it: left exactly as found (staged, working copy
  kept) and reported as a PROBLEM, never as put back -- whose change it holds is unknown.

MERGE_HEAD is dropped with ``git merge --quit`` (which touches no file) only when every path
was put back; otherwise it stays, so the half-merge stays visible to a person and `doctor`.
"""

from __future__ import annotations

from pathlib import Path

from .. import git as G
from .. import worktree as _W

#: git's words for a merge commit that lost the race for HEAD to another commit.
_RACE = ("cannot lock ref 'HEAD'", "update_ref failed for ref 'HEAD'")


def _lost_race(err: str) -> bool:
    return any(words in (err or "") for words in _RACE)


def _names(r) -> list[str] | None:
    return [p for p in r.out.split("\0") if p] if r.ok else None


def _own_paths(tree: Path, source: str) -> list[str] | None:
    """The paths ``source`` changed since its merge base with HEAD: all a merge of it can
    stage. None when git cannot say (nothing is then put back)."""
    return _names(_W.git(tree, "diff", "--name-only", "--no-renames", "-z", f"HEAD...{source}"))


def _put_back_one(tree: Path, path: str, conflicted: bool) -> str:
    """Put back one of the merge's paths; the reason it could not, or ""."""
    untouched = conflicted or _W.git(tree, "diff", "--quiet", "--", path).ok
    if not untouched:  # left exactly as found, for a person: whose change it is is unknown
        return f"{path}: changed since the merge wrote it; left staged and untouched"
    if _W.git(tree, "cat-file", "-e", f"HEAD:{path}").ok:
        r = _W.git(tree, "restore", "--staged", "--worktree", "--source=HEAD", "--", path)
        return "" if r.ok else f"{path}: {r.err}"
    # Added by the merge and untouched since: git removes the index entry and the file.
    r = _W.git(tree, "rm", "-f", "--quiet", "--", path)
    return "" if r.ok else f"{path}: {r.err}"


def _put_back(tree: Path, source: str) -> tuple[list[str], list[str]]:
    """``(the merge's paths put back, problems)`` after a merge of ``source`` git could not
    commit or abort."""
    own = _own_paths(tree, source)
    staged = _names(_W.git(tree, "diff", "--cached", "--name-only", "--no-renames", "-z"))
    unmerged = G.unmerged(tree)
    if own is None or staged is None or unmerged is None:
        return [], ["git could not list the merge's own or staged paths; nothing was put back"]
    touched = set(staged) | set(unmerged)
    paths = [p for p in own if p in touched]
    problems = [m for m in (_put_back_one(tree, p, p in unmerged) for p in paths) if m]
    if not problems and _W.git(tree, "rev-parse", "-q", "--verify", "MERGE_HEAD").ok:
        quit_ = _W.git(tree, "merge", "--quit")
        if not quit_.ok:
            problems.append(f"MERGE_HEAD: {quit_.err}")
    return paths, problems
