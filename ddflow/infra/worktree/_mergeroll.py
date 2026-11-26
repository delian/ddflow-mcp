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

* it still holds exactly what the merge wrote (`git merge-tree` recomputes the merge result:
  an auto-combined file, a rename target, a conflict with its markers): restored from HEAD,
  or removed when HEAD lacks it;
* anything else (someone edited it, or edited and re-staged it): left exactly as found and
  reported as a PROBLEM, never as put back.

MERGE_HEAD is dropped with ``git merge --quit`` (which touches no file) only when every path
was put back; otherwise it stays, so the half-merge stays visible to a person and `doctor`.
"""

from __future__ import annotations

from pathlib import Path

from .. import git as G
from .. import worktree as _W

#: The shortest full object id git prints (SHA-1; SHA-256 ids are longer).
_OID_MIN = 40
#: git's words for a merge commit that lost the race for HEAD to another commit.
_RACE = ("cannot lock ref 'HEAD'", "update_ref failed for ref 'HEAD'")


def _lost_race(err: str) -> bool:
    return any(words in (err or "") for words in _RACE)


def _names(r) -> list[str] | None:
    return [p for p in r.out.split("\0") if p] if r.ok else None


def _own_paths(tree: Path, source: str, start: str = "HEAD") -> list[str] | None:
    """Every path a merge of ``source`` can write: those ``source`` changed since its merge
    base with HEAD, plus where HEAD renamed one of them (git applies the change at the new
    name). None when git cannot say (nothing is then put back)."""
    own = _names(_W.git(tree, "diff", "--name-only", "--no-renames", "-z", f"{start}...{source}"))
    base = _W.git(tree, "merge-base", start, source)
    moved = _W.git(tree, "diff", "--name-status", "-M", "-z", base.out, start) if base.ok else base
    if own is None or not moved.ok:
        return None
    fields = moved.out.split("\0")
    for at, field in enumerate(fields):
        if field.startswith("R") and at + 2 < len(fields) and fields[at + 1] in own:
            own.append(fields[at + 2])
    return own


def _blob(tree: Path, spec: str) -> str:
    r = _W.git(tree, "rev-parse", "-q", "--verify", spec)
    return r.out if r.ok else ""


def _started_from(tree: Path) -> str:
    """The HEAD the failed merge was computed against: git records it as ORIG_HEAD when a
    merge starts. After a lost race HEAD is already the WINNER's commit, so comparing against
    it would judge a merge that never happened. HEAD when ORIG_HEAD is missing."""
    return _blob(tree, "ORIG_HEAD") or "HEAD"


def _merge_result(tree: Path, start: str, source: str) -> str | None:
    """The tree a merge of ``source`` into ``start`` produces (conflicted files hold their
    markers, as the merge wrote them), or None when git cannot compute it (git < 2.38)."""
    r = _W.git(tree, "merge-tree", "--write-tree", "--no-messages", start, source)
    first = (r.out or "").splitlines()[0].strip() if r.out else ""
    return first if r.code in (0, 1) and len(first) >= _OID_MIN else None


def _conflict_as_written(tree: Path, path: str, result: str, start: str, want: str) -> bool:
    """Is the conflicted working file exactly the one the merge wrote? merge-tree labels our
    side with the commit it was given (``<<<<<<< <start>``) where `git merge` wrote
    ``<<<<<<< HEAD``; relabel, then hash both with the path's filters."""
    on_disk = tree / path
    if not want or not on_disk.is_file() or on_disk.is_symlink():
        return False
    text = _W.git(tree, "cat-file", "-p", f"{result}:{path}")
    if not text.ok:
        return False
    body = text.out if start == "HEAD" else text.out.replace(f"<<<<<<< {start}", "<<<<<<< HEAD")
    expected = _W.git(tree, "hash-object", "--stdin", f"--path={path}", input=body + "\n")
    have = _W.git(tree, "hash-object", "--", path)
    return expected.ok and have.ok and expected.out == have.out


def _is_merge_output(
    tree: Path, path: str, result: str, conflicted: bool, start: str = "HEAD"
) -> bool:
    """Does ``path`` still hold exactly what the merge wrote -- the merge result's entry (an
    auto-combined file, a rename target, a symlink, a conflict with its markers), or its
    absence for a deletion? A copy someone edited or re-staged is not.

    Staged: the index entry must be the result's blob and the working copy must equal the
    index (`git diff --quiet`, which applies the path's filters and compares symlinks as
    git stores them). A conflict has stages instead of an entry: its working file must hash
    (with the path's filters) to the result's blob."""
    want = _blob(tree, f"{result}:{path}")
    if conflicted:
        return _conflict_as_written(tree, path, result, start, want)
    if _blob(tree, f":{path}") != want:
        return False
    if not want:  # a deletion: gone from the index, so it must be gone from disk too
        return not (tree / path).exists() and not (tree / path).is_symlink()
    return _W.git(tree, "diff", "--quiet", "--", path).ok


def _put_back_one(tree: Path, path: str, result: str, conflicted: bool, start: str) -> str:
    """Put back one of the merge's paths; the reason it could not, or ""."""
    if not _is_merge_output(tree, path, result, conflicted, start):
        return f"{path}: not exactly what the merge wrote; left as found for a person"
    if _W.git(tree, "cat-file", "-e", f"HEAD:{path}").ok:
        r = _W.git(tree, "restore", "--staged", "--worktree", "--source=HEAD", "--", path)
        return "" if r.ok else f"{path}: {r.err}"
    # Added by the merge and untouched since: git removes the index entry and the file.
    r = _W.git(tree, "rm", "-f", "--quiet", "--", path)
    return "" if r.ok else f"{path}: {r.err}"


def _put_back(tree: Path, source: str) -> tuple[list[str], list[str]]:
    """``(the merge's paths put back, problems)`` after a merge of ``source`` git could not
    commit or abort."""
    start = _started_from(tree)
    own = _own_paths(tree, source, start)
    staged = _names(_W.git(tree, "diff", "--cached", "--name-only", "--no-renames", "-z"))
    unmerged = G.unmerged(tree)
    result = _merge_result(tree, start, source)
    if own is None or staged is None or unmerged is None or result is None:
        return [], ["git could not list or recompute the merge's own paths; nothing put back"]
    touched = set(staged) | set(unmerged)
    paths = [p for p in own if p in touched]
    problems = [
        m for m in (_put_back_one(tree, p, result, p in unmerged, start) for p in paths) if m
    ]
    if not problems and _W.git(tree, "rev-parse", "-q", "--verify", "MERGE_HEAD").ok:
        quit_ = _W.git(tree, "merge", "--quit")
        if not quit_.ok:
            problems.append(f"MERGE_HEAD: {quit_.err}")
    return paths, problems
