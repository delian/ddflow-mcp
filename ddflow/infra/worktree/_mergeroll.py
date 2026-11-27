"""Putting back a merge that git could neither commit nor abort (Bb7272fbc5d).

On shared main another agent can commit (its event log) while `ddflow merge` runs: git's
merge commit then fails with ``cannot lock ref 'HEAD'`` after the merge was already staged
and written into the tree, and ``git merge --abort`` / ``git reset --merge`` can fail too
(``Entry '<another agent's file>' not uptodate``). The tree was left with the item's files
staged and written in the PRIMARY checkout.

This module puts back ONLY the merge's own paths: those its result tree (recomputed with
`git merge-tree` from the head the caller read just before the attempt) changes (`_own_paths`; git refuses
a merge over staged changes, so before the merge each one's index equalled that head). Another agent's staged or dirty file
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

import re
from pathlib import Path

from .. import git as G
from .. import worktree as _W

#: A full object id as git prints it (SHA-1 or SHA-256).
_OID = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
#: git's words for a merge commit that lost the race for HEAD to another commit.
_RACE = ("cannot lock ref 'HEAD'", "update_ref failed for ref 'HEAD'")


def _literal(path: str) -> str:
    """``path`` as a LITERAL pathspec: a file named ``pkg*`` must never match ``pkg-one``."""
    return f":(literal){path}"


def _lost_race(err: str) -> bool:
    return any(words in (err or "") for words in _RACE)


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


def _staged_entry(tree: Path, path: str) -> tuple[str, str]:
    """``(mode, blob)`` of the stage-0 index entry of ``path``, ("", "") when none."""
    r = _W.git(tree, "ls-files", "-s", "--", _literal(path))
    mode, blob, stage = ([*r.out.split("\t", 1)[0].split(), "", "", ""] if r.ok else ["", "", ""])[
        :3
    ]
    return (mode, blob) if stage == "0" else ("", "")


def _result_entry(tree: Path, result: str, path: str) -> tuple[str, str]:
    """``(mode, blob)`` of ``path`` in the merge result tree, ("", "") when it has none."""
    r = _W.git(tree, "ls-tree", result, "--", _literal(path))
    mode, _kind, blob = ([*r.out.split("\t", 1)[0].split(), "", "", ""] if r.ok else ["", "", ""])[
        :3
    ]
    return (mode, blob)


def _conflict_as_written(tree: Path, path: str, result: str, start: str, want: str) -> bool:
    """Is the conflicted working file exactly the one the merge wrote? merge-tree labels our
    side with the commit it was given (``<<<<<<< <start>``) where `git merge` wrote
    ``<<<<<<< HEAD``; relabel, then hash both with the path's filters."""
    on_disk = tree / path
    if not want or not on_disk.is_file() or on_disk.is_symlink():
        return False
    executable = _result_entry(tree, result, path)[0] == "100755"
    if bool(on_disk.stat().st_mode & 0o111) != executable:  # someone changed its mode
        return False
    blob = _W.git(tree, "cat-file", "-p", f"{result}:{path}", binary=True)
    if not blob.ok or blob.out_bytes is None:
        return False
    body = blob.out_bytes.replace(f"<<<<<<< {start}".encode(), b"<<<<<<< HEAD")  # raw bytes
    expected = _W.git(tree, "hash-object", "--stdin", f"--path={path}", input=body)
    have = _W.git(tree, "hash-object", "--", path)
    return expected.ok and have.ok and expected.out == have.out


def _is_merge_output(
    tree: Path, path: str, result: str, conflicted: bool, start: str = "HEAD"
) -> bool:
    """Does ``path`` still hold exactly what the merge wrote -- the merge result's entry (an
    auto-combined file, a rename target, a symlink, a conflict with its markers), or its
    absence for a deletion? A copy someone edited or re-staged is not.

    Staged: the index entry (mode AND blob) must be the result's and the working copy must equal the
    index (`git diff --quiet`, which applies the path's filters and compares symlinks as
    git stores them). A conflict has stages instead of an entry: its working file must hash
    (with the path's filters) to the result's blob."""
    want = _blob(tree, f"{result}:{path}")
    if conflicted:
        return _conflict_as_written(tree, path, result, start, want)
    if _staged_entry(tree, path) != _result_entry(tree, result, path):
        return False
    if not want:  # a deletion: gone from the index, so it must be gone from disk too
        return not (tree / path).exists() and not (tree / path).is_symlink()
    return _W.git(tree, "diff", "--quiet", "--", _literal(path)).ok


def _put_back_one(tree: Path, path: str, result: str, conflicted: bool, start: str) -> str:
    """Put back one of the merge's paths; the reason it could not, or ""."""
    if not _is_merge_output(tree, path, result, conflicted, start):
        return f"{path}: not exactly what the merge wrote; left as found for a person"
    head = _W.git(tree, "ls-tree", "HEAD", "--", _literal(path))
    if not head.ok:  # could not tell whether HEAD has it: never guess a deletion
        return f"{path}: git could not read HEAD ({head.err}); left as found"
    if head.out:
        r = _W.git(tree, "restore", "--staged", "--worktree", "--source=HEAD", "--", _literal(path))
        return "" if r.ok else f"{path}: {r.err}"
    # Added by the merge and untouched since: git removes the index entry and the file.
    r = _W.git(tree, "rm", "-f", "--quiet", "--ignore-unmatch", "--", _literal(path))
    return "" if r.ok else f"{path}: {r.err}"


def _put_back(tree: Path, source: str, start: str) -> tuple[list[str], list[str]]:
    """``(the merge's paths put back, problems)`` after a merge of ``source``, begun on the
    commit ``start``, that git could not commit or abort. ``start`` is the head the caller
    read just before that attempt (after a lost race HEAD is the WINNER's commit, and
    ORIG_HEAD is a shared slot any agent's git command rewrites); "" puts nothing back."""
    result = _merge_result(tree, start, source) if start else None
    own = _own_paths(tree, start, result) if result else None
    staged = _W.git(
        tree, "diff", "--cached", "--name-only", "--no-renames", z=True, timeout=G.LISTING_TIMEOUT
    ).paths()
    unmerged = _W.git(
        tree, "diff", "--name-only", "--diff-filter=U", z=True, timeout=G.LISTING_TIMEOUT
    ).paths()
    if own is None or staged is None or unmerged is None or result is None:
        return [], ["git could not list or recompute the merge's own paths; nothing put back"]
    touched = set(staged) | set(unmerged)
    paths = [p for p in own if p in touched]
    problems = [
        m for m in (_put_back_one(tree, p, result, p in unmerged, start) for p in paths) if m
    ]
    problems += [m for m in (_left_on_disk(tree, p, start) for p in own if p not in touched) if m]
    if not problems:
        problems += _drop_own_merge_head(tree, source)
    return paths, problems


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


def _drop_own_merge_head(tree: Path, source: str) -> list[str]:
    """Drop MERGE_HEAD only when it is THIS merge's (it names ``source``'s commit): another
    agent's merge begun meanwhile keeps its marker, and is reported."""
    probe = _W.git(tree, "rev-parse", "-q", "--verify", "MERGE_HEAD")
    if not probe.ok:  # absent is git's plain "no" (exit 1); anything else could not tell
        absent = probe.code == 1 and not probe.unavailable
        return [] if absent else [f"MERGE_HEAD: could not read it ({probe.err or probe.code})"]
    head = probe.out
    if head != _blob(tree, f"{source}^{{commit}}"):
        return [f"MERGE_HEAD names {head[:12]}, not {source}: another merge is open; left alone"]
    quit_ = _W.git(tree, "merge", "--quit")
    return [] if quit_.ok else [f"MERGE_HEAD: {quit_.err}"]
