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

from ddflow.adapters.fs import read_link_bytes

from .. import fsio as RFS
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


def _owner_executable(tree: Path, on_disk: Path) -> bool | None:
    """Git's owner-exec interpretation, or None when core.fileMode ignores filesystem bits."""
    if _W.git(tree, "config", "--type=bool", "core.fileMode").out == "false":
        return None
    return bool(on_disk.stat().st_mode & 0o100)


def _conflict_as_written(tree: Path, path: str, result: str, start: str, want: str) -> bool:
    """Is the conflicted working file exactly the one the merge wrote? merge-tree labels our
    side with the commit it was given (``<<<<<<< <start>``) where `git merge` wrote
    ``<<<<<<< HEAD``; relabel, then hash both with the path's filters."""
    on_disk = tree / path
    if not want or not on_disk.is_file() or on_disk.is_symlink():
        return False
    executable = _result_entry(tree, result, path)[0] == "100755"
    on_disk_executable = _owner_executable(tree, on_disk)
    if on_disk_executable is not None and on_disk_executable != executable:
        return False  # someone changed its mode
    expected = _expected_blob(tree, path, result, start, conflicted=True)
    have = _W.git(tree, "hash-object", "--", path)
    return bool(expected) and have.ok and expected == have.out


def _expected_blob(tree: Path, path: str, result: str, start: str, conflicted: bool) -> str:
    """The merge result's blob, with the conflict labels git itself writes to disk."""
    if not conflicted:
        return _blob(tree, f"{result}:{path}")
    blob = _W.git(tree, "cat-file", "-p", f"{result}:{path}", binary=True)
    if not blob.ok or blob.out_bytes is None:
        return ""
    body = blob.out_bytes.replace(f"<<<<<<< {start}".encode(), b"<<<<<<< HEAD")
    return _W.git(tree, "hash-object", "--stdin", f"--path={path}", input=body).out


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
    if want and _result_entry(tree, result, path)[0] == "120000":
        if _regular_link_matches(tree, path, result):
            return True
    if not want:  # a deletion: gone from the index, so it must be gone from disk too
        return not (tree / path).exists() and not (tree / path).is_symlink()
    return _W.git(tree, "diff", "--quiet", "--", _literal(path)).ok


def _regular_link_matches(tree: Path, path: str, result: str, on_disk: Path | None = None) -> bool:
    """For core.symlinks=false, compare Git's filtered regular-file representation directly."""
    if _result_entry(tree, result, path)[0] != "120000":
        return False
    if _W.git(tree, "config", "--type=bool", "core.symlinks").out != "false":
        return False
    target = tree / path if on_disk is None else on_disk
    content = _W.git(
        tree, "cat-file", "--filters", f"--path={path}", f"{result}:{path}", binary=True
    )
    return (
        content.ok
        and content.out_bytes is not None
        and target.is_file()
        and not target.is_symlink()
        and target.read_bytes() == content.out_bytes
    )


def _captured_blob(tree: Path, path: str, captured: Path, *, link: bool = False) -> str:
    """Hash captured bytes as the ORIGINAL Git result type, preserving literal link targets."""
    if link and captured.is_symlink():
        body = read_link_bytes(captured)  # raw './target' and non-UTF-8 bytes
    elif link and _W.git(tree, "config", "--type=bool", "core.symlinks").out == "false":
        body = captured.read_bytes() if captured.is_file() else b""
    elif not link and captured.is_file() and not captured.is_symlink():
        body = captured.read_bytes()
    else:
        return ""
    # Link objects have no filters; their regular-file core.symlinks=false WORKING form does.
    options = ("--no-filters",) if link and captured.is_symlink() else (f"--path={path}",)
    return _W.git(tree, "hash-object", "--stdin", *options, input=body).out


def _capture_for_put_back(
    tree: Path, path: str, result: str, conflicted: bool, start: str
) -> tuple[tuple[Path, Path] | None, str]:
    """Atomically capture a working-path candidate, then independently validate that capture.

    Returns ``((scratch, captured), error)``. A peer replacement in the old validation window
    fails the second validation and is returned or kept as recovery, never restored/deleted.
    """
    on_disk = tree / path
    if not on_disk.exists() and not on_disk.is_symlink():
        if _blob(tree, f"{result}:{path}"):
            return None, f"{path}: disappeared after validation; no path was restored"
        return None, ""
    if not (on_disk.is_file() or on_disk.is_symlink()):
        return None, f"{path}: not an ordinary file or symlink; left as found"
    scratch = RFS.ensure_ignored_dir(RFS.unused_dir(".ddflow-put-back-", tree))
    captured = scratch / path
    captured.parent.mkdir(parents=True, exist_ok=True)
    try:
        RFS.replace_path(on_disk, captured)  # same filesystem; atomic capture of this entry
    except OSError as exc:
        RFS.rmtree_owned(scratch)
        return None, f"{path}: could not capture for protected put-back ({exc}); left as found"
    mode = _result_entry(tree, result, path)[0]
    ordinary = mode in {"100644", "100755"} and captured.is_file() and not captured.is_symlink()
    linked = mode == "120000"
    executable = _owner_executable(tree, captured) if ordinary else None
    expected = _expected_blob(tree, path, result, start, conflicted)
    exact = (
        bool(expected)
        and (linked or (ordinary and (executable is None or executable == (mode == "100755"))))
        and (
            _regular_link_matches(tree, path, result, captured)
            or _captured_blob(tree, path, captured, link=linked) == expected
        )
    )
    if exact:
        return (scratch, captured), ""
    return (
        (scratch, captured),
        f"{path}: changed after validation; its original entry is protected, not put back",
    )


def _return_capture(tree: Path, path: str, capture: tuple[Path, Path] | None, reason: str) -> str:
    """Return a changed entry without replacing any new path, or keep an explicit recovery."""
    if capture is None:
        return reason
    scratch, captured = capture
    on_disk = tree / path
    if on_disk.exists() or on_disk.is_symlink():
        return f"{reason}; {on_disk} appeared too, so both it and recovery {captured} were kept"
    if captured.is_symlink():
        try:
            on_disk.symlink_to(read_link_bytes(captured))  # exclusive, exact target
        except OSError as exc:
            return f"{reason}; could not return captured symlink ({exc}); kept {captured}"
        RFS.rmtree_owned(scratch)
        return reason
    if not captured.is_file():
        return f"{reason}; the captured entry remains at {captured} for a person to restore"
    try:
        # The adapter's exclusive link/O_EXCL is one no-clobber operation. The source snapshot
        # stays untouched; cleanup is scoped to this helper's own ignored scratch directory.
        RFS.atomic_write(
            on_disk,
            captured.read_bytes(),
            mode=captured.stat().st_mode & 0o7777,
            exclusive=True,
            fsync=False,
        )
    except OSError as exc:
        return (
            f"{reason}; could not return it without replacing another path ({exc}); kept {captured}"
        )
    RFS.rmtree_owned(scratch)
    return reason


def _head_entry_kind(head: G.GitResult) -> str:
    fields = head.out.split("\t", 1)[0].split()
    return fields[1] if head.ok and len(fields) > 1 else "invalid"


def _restore_head_exclusive(tree: Path, path: str, head: G.GitResult) -> str:
    """Create HEAD's working bytes without ever replacing a path a peer created meanwhile."""
    kind = _head_entry_kind(head)
    if kind != "blob":
        return f"HEAD has {kind} entry, not one file/symlink; protected put-back refused"
    mode = head.out.split("\t", 1)[0].split()[0]
    symlink = (
        mode == "120000" and _W.git(tree, "config", "--type=bool", "core.symlinks").out != "false"
    )
    if not symlink and mode not in {"100644", "100755", "120000"}:
        return f"unsupported HEAD entry mode {mode}; path not restored"
    # Link targets are raw blobs; their regular-file working representation is filtered.
    args = ("-p",) if symlink else ("--filters", f"--path={path}")
    content = _W.git(tree, "cat-file", *args, f"HEAD:{path}", binary=True)
    if not content.ok or content.out_bytes is None:
        return f"git could not read HEAD's working bytes ({content.err})"
    try:
        if symlink:
            # Symlink creation is exclusive too: a peer target raises FileExistsError.
            (tree / path).symlink_to(content.out_bytes)
        else:
            RFS.atomic_write(
                tree / path,
                content.out_bytes,
                mode=0o755 if mode == "100755" else None,
                exclusive=True,
                fsync=False,
            )
    except OSError as exc:
        return f"could not restore without replacing another path ({exc})"
    return ""


def _put_back_one(tree: Path, path: str, result: str, conflicted: bool, start: str) -> str:
    """Put back one of the merge's paths; the reason it could not, or ""."""
    if not _is_merge_output(tree, path, result, conflicted, start):
        return f"{path}: not exactly what the merge wrote; left as found for a person"
    capture, problem = _capture_for_put_back(tree, path, result, conflicted, start)
    if problem:
        return _return_capture(tree, path, capture, problem)
    head = _W.git(tree, "ls-tree", "HEAD", "--", _literal(path))
    if not head.ok:  # could not tell whether HEAD has it: never guess a deletion
        reason = f"{path}: git could not read HEAD ({head.err}); left as found"
        return _return_capture(tree, path, capture, reason) if capture else reason
    if head.out and _head_entry_kind(head) != "blob":
        reason = (
            f"{path}: HEAD has a {_head_entry_kind(head)} entry, not one file/symlink; "
            "index and path left for a person"
        )
        return _return_capture(tree, path, capture, reason)
    staged = _staged_entry(tree, path)
    owned = not any(staged) if conflicted else staged == _result_entry(tree, result, path)
    if not owned:
        reason = f"{path}: its index changed after validation; no index or path was restored"
        return _return_capture(tree, path, capture, reason)
    if head.out:
        r = _W.git(tree, "restore", "--staged", "--source=HEAD", "--", _literal(path))
        problem = r.err if not r.ok else _restore_head_exclusive(tree, path, head)
    else:
        # Only the owned index entry is removed. A new peer file reusing the name is never
        # deleted by filesystem cleanup or by git rm's worktree side.
        r = _W.git(
            tree, "rm", "--cached", "-f", "--quiet", "--ignore-unmatch", "--", _literal(path)
        )
        problem = r.err if not r.ok else ""
        if not problem and ((tree / path).exists() or (tree / path).is_symlink()):
            problem = "a new working path appeared during put-back; its index entry is gone, but it was not deleted"
    if problem:
        recovery = f"; pre-restore entry kept at {capture[1]}" if capture else ""
        return f"{path}: {problem}{recovery}"
    if capture:
        RFS.rmtree_owned(capture[0])
    return ""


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
