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

import os
import stat
import sys
from pathlib import Path

from ddflow.adapters import proc as P
from ddflow.adapters.fs import (
    move_path_nofollow,
    new_file_mode,
    read_link_bytes,
    read_regular_file_nofollow,
    set_regular_file_mode_nofollow,
    symlink_file_exclusive,
    write_file_exclusive,
)

from .. import fsio as RFS
from .. import git as G
from .. import worktree as _W
from ._mergeroll_git import (
    _blob,
    _core_symlinks_disabled,
    _literal,
    _merge_result,
    _own_paths,
    _owner_executable,
    _result_entry,
    _staged_entry,
    _unmerged_entries,
)
from ._mergeroll_inspect import (
    _disk_blob,  # noqa: F401 -- recovered inspection export
    _drop_own_merge_head,
    _left_on_disk,
    _merge_head_identity,
    _merge_head_is_current,
)
from ._mergeroll_recovery import (
    _CAPTURE_DIR_MODE,
    _CAPTURE_FORMAT,
    _CAPTURE_MARKER,
    _CAPTURE_PAYLOAD,
    _CAPTURE_PENDING_FORMAT,
    _recover_captures,
    _recover_one_capture,  # noqa: F401 -- recovery export
    _return_capture,
)

#: git's words for a merge commit that lost the race for HEAD to another commit.
_RACE = ("cannot lock ref 'HEAD'", "update_ref failed for ref 'HEAD'")
#: Direct private-helper calls retain their established at-entry measurement; production
#: callers pass the identity observed after their attempt through every rollback route.
_ENTRY_MERGE_HEAD = object()


def _lost_race(err: str) -> bool:
    return any(words in (err or "") for words in _RACE)


def _conflict_as_written(tree: Path, path: str, result: str, start: str, want: str) -> bool:
    """Is the conflicted working file exactly the one the merge wrote? merge-tree labels our
    side with the commit it was given (``<<<<<<< <start>``) where `git merge` wrote
    ``<<<<<<< HEAD``; relabel, then hash both with the path's filters."""
    on_disk = tree / path
    if not want or not on_disk.is_file() or on_disk.is_symlink():
        return False
    result_entry = _result_entry(tree, result, path)
    if result_entry is None:
        return False
    executable = result_entry[0] == "100755"
    filemode_known, on_disk_executable = _owner_executable(tree, on_disk)
    if not filemode_known:
        return False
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
    result_entry = _result_entry(tree, result, path)
    if result_entry is None or _staged_entry(tree, path) != result_entry:
        return False
    if want and result_entry[0] == "120000":
        if _regular_link_matches(tree, path, result):
            return True
    if not want:  # a deletion: gone from the index, so it must be gone from disk too
        return not (tree / path).exists() and not (tree / path).is_symlink()
    return _W.git(tree, "diff", "--quiet", "--", _literal(path)).ok


def _regular_link_matches(tree: Path, path: str, result: str, on_disk: Path | None = None) -> bool:
    """For core.symlinks=false, compare Git's filtered regular-file representation directly."""
    entry = _result_entry(tree, result, path)
    if entry is None or entry[0] != "120000" or _core_symlinks_disabled(tree) is not True:
        return False
    target = tree / path if on_disk is None else on_disk
    content = _W.git(
        tree, "cat-file", "--filters", f"--path={path}", f"{result}:{path}", binary=True
    )
    if not content.ok or content.out_bytes is None:
        return False
    body = read_regular_file_nofollow(target)
    return body is not None and body == content.out_bytes


def _captured_blob(tree: Path, path: str, captured: Path, *, link: bool = False) -> str:
    """Hash captured bytes as the ORIGINAL Git result type, preserving literal link targets."""
    disabled = _core_symlinks_disabled(tree) if link else None
    if link and disabled is None:
        return ""
    if link and disabled:
        body = read_regular_file_nofollow(captured)
        if body is None:
            return ""
    elif link and captured.is_symlink():
        body = read_link_bytes(captured)  # raw './target' and non-UTF-8 bytes
    elif link:
        return ""  # native symlinks are enabled: a regular peer file is not merge output
    else:
        body = read_regular_file_nofollow(captured)
        if body is None:
            return ""
    # Link objects have no filters; their regular-file core.symlinks=false WORKING form does.
    options = ("--no-filters",) if link and captured.is_symlink() else (f"--path={path}",)
    return _W.git(tree, "hash-object", "--stdin", *options, input=body).out


def _capture_matches(
    tree: Path, path: str, result: str, conflicted: bool, start: str, captured: Path
) -> tuple[bool, str]:
    """Whether captured bytes, entry type and mode are exactly this merge's output."""
    result_entry = _result_entry(tree, result, path)
    if result_entry is None:
        return False, f"{path}: merge result unreadable; original entry protected"
    mode = result_entry[0]
    ordinary = mode in {"100644", "100755"} and captured.is_file() and not captured.is_symlink()
    linked = mode == "120000"
    filemode_known, executable = _owner_executable(tree, captured) if ordinary else (True, None)
    if not filemode_known:
        return False, f"{path}: could not read core.fileMode; original entry protected"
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
        return True, ""
    return False, f"{path}: changed after validation; its original entry is protected, not put back"


def _chmod_capture_fd(fd: int) -> None:
    """Permission one open capture directory, never the path a peer may have substituted."""
    try:
        os.fchmod(fd, _CAPTURE_DIR_MODE)
    except OSError as original:
        # Linux O_PATH descriptors reject fchmod. Their stable proc/devfd name still names
        # the OPEN directory even when the capture pathname has become somebody else's link.
        for root in ("/proc/self/fd", "/dev/fd"):
            try:
                Path(root, str(fd)).chmod(_CAPTURE_DIR_MODE)
            except OSError:
                continue
            return
        raise original


def _mkdir_capture_isolated(path: Path) -> tuple[int, int]:
    """Create in a child's own umask and return the fresh directory's device and inode."""
    try:
        made = P.run(
            [
                sys.executable,
                "-c",
                "import os,sys; os.umask(0); os.mkdir(sys.argv[1], 0o700); "
                "st=os.stat(sys.argv[1], follow_symlinks=False); "
                "print(st.st_dev, st.st_ino)",
                str(path),
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=P.TIMEOUTS["probe"],
        )
    except (OSError, P.TimeoutExpired) as exc:
        raise OSError(f"isolated capture directory creation failed ({exc})") from exc
    if made.returncode:
        raise OSError(f"isolated capture directory creation failed: {made.stderr.strip()}")
    try:
        fields = tuple(int(field) for field in made.stdout.split())
        reported_dev, reported_ino = fields
    except ValueError as exc:
        raise OSError("isolated capture directory creation reported invalid identity") from exc
    return reported_dev, reported_ino


def _new_capture_dir(path: Path) -> None:
    """Create one fresh owner-readable capture directory without reusing a peer's path.

    Capture metadata is private implementation state, not a restored worktree file: an umask
    that removes owner read must not make crash recovery or temp-tree measurement impossible.
    ``mkdir`` without ``exist_ok`` is the ownership boundary. Permissioning uses a no-follow
    descriptor and verifies its identity, never a pathname chmod through a replacement link.
    Failed setup stays in place: a later pathname removal could delete a peer's replacement.
    """
    if os.name == "nt":
        path.mkdir(mode=_CAPTURE_DIR_MODE)
        return
    execute_only = next(
        (flag for name in ("O_PATH", "O_EXEC", "O_SEARCH") if (flag := getattr(os, name, None))),
        None,
    )
    if execute_only is None:
        created_identity = _mkdir_capture_isolated(path)
    else:
        path.mkdir(mode=_CAPTURE_DIR_MODE)
    created = path.lstat()
    if not stat.S_ISDIR(created.st_mode):
        raise OSError(f"new capture path is not a directory: {path}")
    if execute_only is None:
        if (created.st_dev, created.st_ino) != created_identity:
            raise OSError(f"new capture directory was replaced during permission setup: {path}")
        if stat.S_IMODE(created.st_mode) != _CAPTURE_DIR_MODE:
            raise OSError(f"could not make new capture directory owner-readable: {path}")
        return
    flags = execute_only | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(path, flags)
        try:
            opened = os.fstat(fd)
            current = path.lstat()
            if (
                not stat.S_ISDIR(current.st_mode)
                or (current.st_dev, current.st_ino) != (created.st_dev, created.st_ino)
                or (opened.st_dev, opened.st_ino) != (created.st_dev, created.st_ino)
            ):
                raise OSError(f"new capture directory was replaced during permission setup: {path}")
            _chmod_capture_fd(fd)
            opened = os.fstat(fd)
            current = path.lstat()
            if not stat.S_ISDIR(current.st_mode) or (current.st_dev, current.st_ino) != (
                opened.st_dev,
                opened.st_ino,
            ):
                raise OSError(f"new capture directory was replaced during permission setup: {path}")
            if stat.S_IMODE(opened.st_mode) != _CAPTURE_DIR_MODE:
                raise OSError(f"could not make new capture directory owner-readable: {path}")
        finally:
            os.close(fd)
    except OSError as exc:
        exc.add_note(f"automatic removal would be unsafe; fresh capture path left at {path}")
        raise


def _capture_for_put_back(
    tree: Path, path: str, result: str, conflicted: bool, start: str
) -> tuple[tuple[Path, Path] | None, str]:
    """Atomically capture a working-path candidate, then independently validate that capture.

    Returns ``((scratch, captured), error)``. A peer replacement in the old validation window
    fails the second validation and is returned or kept as recovery, never restored/deleted.
    """
    on_disk = tree / path
    if not on_disk.exists() and not on_disk.is_symlink():
        result_entry = _result_entry(tree, result, path)
        if result_entry is None:
            return None, f"{path}: merge result unreadable; no path was restored"
        if any(result_entry):
            return None, f"{path}: disappeared after validation; no path was restored"
        return None, ""
    if not (on_disk.is_file() or on_disk.is_symlink()):
        return None, f"{path}: not an ordinary file or symlink; left as found"
    scratch = None
    try:
        candidate = RFS.unused_dir(".ddflow-put-back-", tree)
        _new_capture_dir(candidate)
        scratch = candidate
        RFS.ensure_ignored_dir(scratch, mode=0o600)
        payload = scratch / _CAPTURE_PAYLOAD
        captured = payload / path
        # Anonymous lookalike directories are never recovery candidates. Payload is separate
        # from scratch's own .gitignore so even a captured root .gitignore cannot collide with it.
        _new_capture_dir(payload)
        current = payload
        for part in captured.parent.relative_to(payload).parts:
            current /= part
            _new_capture_dir(current)
        # A partial directory setup has no marker. A subsequent move stays explicitly pending
        # until complete, so recovery cannot mistake absence or peer content for a final capture.
        RFS.atomic_write(
            scratch / _CAPTURE_MARKER, _CAPTURE_PENDING_FORMAT, mode=0o600, exclusive=True
        )
    except OSError as exc:
        # Setup is uncertain after any replacement error: recursive cleanup could remove a
        # peer's new payload. Name the ignored partial tree so its cleanup is a person decision.
        retained = f"; partial scratch retained at {scratch}" if scratch is not None else ""
        return None, (
            f"{path}: could not create protected capture ({exc}); "
            f"original entry left as found{retained}"
        )
    try:
        move_path_nofollow(on_disk, captured)  # same filesystem; atomic capture of this entry
    except OSError as exc:
        return None, f"{path}: could not capture for protected put-back ({exc}); left as found"
    try:
        RFS.atomic_write(scratch / _CAPTURE_MARKER, _CAPTURE_FORMAT, mode=0o600)
    except OSError as exc:
        reason = f"{path}: could not finalize capture marker ({exc})"
        return None, _return_capture(tree, path, (scratch, captured), reason)
    try:
        exact, problem = _capture_matches(tree, path, result, conflicted, start, captured)
    except BaseException as exc:
        reason = f"{path}: put-back was interrupted after capture"
        problem = _return_capture(tree, path, (scratch, captured), reason)
        if scratch.exists():
            exc.add_note(problem)
        raise
    if exact:
        return (scratch, captured), ""
    return (scratch, captured), problem


def _head_entry_kind(head: G.GitResult) -> str:
    fields = head.out.split("\t", 1)[0].split()
    return fields[1] if head.ok and len(fields) > 1 else "invalid"


def _index_ownership(
    tree: Path,
    path: str,
    result: str,
    conflicted: bool,
    unmerged: tuple[tuple[str, str, str], ...],
) -> tuple[bool, str]:
    """Whether the locked index is still ours, with an explicit unknown-state refusal."""
    staged = _unmerged_entries(tree, path) if conflicted else _staged_entry(tree, path)
    if staged is None:
        return False, "could not read its index entry; no index or path was restored"
    if conflicted and bool(unmerged) and staged == unmerged:
        return True, ""
    expected = None if conflicted else _result_entry(tree, result, path)
    if not conflicted and expected is None:
        return False, "could not read its merge-result entry; no index or path was restored"
    if not conflicted and staged == expected:
        return True, ""
    return False, "its index changed after validation; no index or path was restored"


def _restore_owned_index(
    tree: Path,
    path: str,
    result: str,
    conflicted: bool,
    unmerged: tuple[tuple[str, str, str], ...],
    source: str,
    head_present: bool,
) -> str:
    """Validate and restore one index entry inside Git's own ``index.lock`` transaction.

    Git commands cannot mutate a private index while the real index's lock is held. Copy the
    locked real index, mutate that copy through Git, then publish it by same-directory rename.
    Cooperative writers therefore either stage before this lock (the ownership check refuses)
    or after its commit; neither their index bytes nor an in-flight private copy is overwritten.
    """
    location = _W.git(tree, "rev-parse", "--path-format=absolute", "--git-path", "index")
    if not location.ok or not location.out:
        return f"git could not locate the index ({location.err})"
    index = Path(location.out)
    lock = index.with_name(f"{index.name}.lock")
    try:
        candidate = Path(RFS.unused_dir(f"{index.name}.ddflow-put-back-", index.parent))
    except OSError as exc:
        return f"could not choose a private index for protected put-back ({exc})"
    try:
        RFS.atomic_write(lock, b"", mode=0o600, exclusive=True, fsync=False)
    except OSError as exc:
        return f"could not lock the index for protected put-back ({exc})"
    problem = ""
    candidate_copied = False
    try:
        owned, problem = _index_ownership(tree, path, result, conflicted, unmerged)
        if not owned:
            pass  # the ownership helper's explicit reason is already in ``problem``
        else:
            try:
                index_mode = stat.S_IMODE(index.stat().st_mode)
                RFS.atomic_write(
                    candidate,
                    index.read_bytes(),
                    mode=index_mode,
                    exclusive=True,
                    fsync=False,
                )
                candidate_copied = True
            except OSError as exc:
                problem = f"could not copy the locked index ({exc})"
            else:
                env = {"GIT_INDEX_FILE": str(candidate)}
                if head_present:
                    r = _W.git(
                        tree,
                        "restore",
                        "--staged",
                        f"--source={source}",
                        "--",
                        _literal(path),
                        env=env,
                    )
                else:
                    r = _W.git(
                        tree,
                        "rm",
                        "--cached",
                        "-f",
                        "--quiet",
                        "--ignore-unmatch",
                        "--",
                        _literal(path),
                        env=env,
                    )
                if not r.ok:
                    problem = r.err or r.out or f"git index put-back failed ({r.code})"
                else:
                    try:
                        set_regular_file_mode_nofollow(candidate, index_mode)
                        RFS.replace_path(candidate, index)
                    except OSError as exc:
                        problem = f"could not publish the restored index ({exc})"
    finally:
        if candidate_copied:
            try:
                candidate.unlink(missing_ok=True)
            except OSError as exc:
                problem = problem or f"could not remove private index {candidate} ({exc})"
        try:
            lock.unlink(missing_ok=True)
        except OSError as exc:
            problem = problem or f"could not release index lock {lock} ({exc})"
    return problem


def _restore_head_exclusive(tree: Path, path: str, head: G.GitResult, source: str) -> str:
    """Create the immutable source's working bytes without replacing a peer's path."""
    kind = _head_entry_kind(head)
    if kind != "blob":
        return f"HEAD has {kind} entry, not one file/symlink; protected put-back refused"
    mode = head.out.split("\t", 1)[0].split()[0]
    disabled = _core_symlinks_disabled(tree)
    if disabled is None:
        return "could not read core.symlinks; refusing to choose a path type"
    symlink = mode == "120000" and not disabled
    if not symlink and mode not in {"100644", "100755", "120000"}:
        return f"unsupported HEAD entry mode {mode}; path not restored"
    # Link targets are raw blobs; their regular-file working representation is filtered.
    args = ("-p",) if symlink else ("--filters", f"--path={path}")
    content = _W.git(tree, "cat-file", *args, f"{source}:{path}", binary=True)
    if not content.ok or content.out_bytes is None:
        return f"git could not read the resolved HEAD's working bytes ({content.err})"
    try:
        if symlink:
            symlink_file_exclusive(tree / path, content.out_bytes)
        else:
            target = tree / path
            # Apply Git's native creation mode in a private temp, before exclusive publication.
            write_file_exclusive(
                target, content.out_bytes, mode=new_file_mode(target, mode == "100755")
            )
    except OSError as exc:
        return f"could not restore without replacing another path ({exc})"
    return ""


def _finish_put_back(
    tree: Path,
    path: str,
    result: str,
    conflicted: bool,
    unmerged: tuple[tuple[str, str, str], ...],
    source: str,
    head: G.GitResult,
    capture: tuple[Path, Path] | None,
) -> str:
    """Commit the owned index transaction, then create HEAD's path without clobbering."""
    problem = _restore_owned_index(tree, path, result, conflicted, unmerged, source, bool(head.out))
    if problem:
        reason = f"{path}: {problem}"
        return _return_capture(tree, path, capture, reason) if capture else reason
    if head.out:
        problem = _restore_head_exclusive(tree, path, head, source)
    elif (tree / path).exists() or (tree / path).is_symlink():
        # A new peer file reusing the name is never deleted: its old index entry alone was removed.
        problem = "a new working path appeared during put-back; its index entry is gone, but it was not deleted"
    if problem:
        reason = f"{path}: {problem}"
        return _return_capture(tree, path, capture, reason) if capture else reason
    if capture:
        try:
            RFS.rmtree_owned(capture[0], ignore_errors=False)
        except (OSError, ValueError) as exc:
            return (
                f"{path}: put back, but could not remove capture {capture[0]} "
                f"({exc}); left for a person"
            )
    return ""


def _put_back_one(tree: Path, path: str, result: str, conflicted: bool, start: str) -> str:
    """Put back one of the merge's paths; the reason it could not, or ""."""
    if not _is_merge_output(tree, path, result, conflicted, start):
        return f"{path}: not exactly what the merge wrote; left as found for a person"
    unmerged = _unmerged_entries(tree, path) if conflicted else ()
    if conflicted and not unmerged:
        detail = "could not be read" if unmerged is None else "are absent"
        return f"{path}: its conflict stage entries {detail}; left for a person"
    capture, problem = _capture_for_put_back(tree, path, result, conflicted, start)
    if problem:
        return _return_capture(tree, path, capture, problem)
    source = _blob(tree, "HEAD^{commit}")
    if not source:
        reason = f"{path}: git could not resolve HEAD once for put-back; left as found"
        return _return_capture(tree, path, capture, reason) if capture else reason
    head = _W.git(tree, "ls-tree", source, "--", _literal(path))
    if not head.ok:  # could not tell whether HEAD has it: never guess a deletion
        reason = f"{path}: git could not read the resolved HEAD ({head.err}); left as found"
        return _return_capture(tree, path, capture, reason) if capture else reason
    if head.out and _head_entry_kind(head) != "blob":
        reason = (
            f"{path}: HEAD has a {_head_entry_kind(head)} entry, not one file/symlink; "
            "index and path left for a person"
        )
        return _return_capture(tree, path, capture, reason)
    return _finish_put_back(tree, path, result, conflicted, unmerged, source, head, capture)


def _put_back(
    tree: Path, source: str, start: str, *, merge_head: object = _ENTRY_MERGE_HEAD
) -> tuple[list[str], list[str]]:
    """Serialize live captures and restart recovery with a process-released repository lock."""
    if merge_head is _ENTRY_MERGE_HEAD:
        merge_head = _merge_head_identity(tree)
    location = _W.git(tree, "rev-parse", "--path-format=absolute", "--git-path", "index")
    if not location.ok or not location.out:
        return [], [f"git could not locate its put-back lock ({location.err}); nothing put back"]
    lock = Path(location.out).parent / "ddflow-put-back.lock"
    try:
        manager = RFS.file_lock(lock, timeout_s=0)
        manager.__enter__()
    except RFS.LockTimeout:
        return [], ["another merge put-back is active; its live captures were left untouched"]
    except OSError as exc:
        return [], [f"could not hold the merge put-back lock ({exc}); nothing put back"]
    try:
        return _put_back_locked(tree, source, start, merge_head)
    finally:
        manager.__exit__(None, None, None)


def _put_back_locked(
    tree: Path, source: str, start: str, merge_head: object
) -> tuple[list[str], list[str]]:
    """``(the merge's paths put back, problems)`` after a merge of ``source``, begun on the
    commit ``start``, that git could not commit or abort. ``start`` is the head the caller
    read just before that attempt (after a lost race HEAD is the WINNER's commit, and
    ORIG_HEAD is a shared slot any agent's git command rewrites); "" puts nothing back."""
    if not _merge_head_is_current(tree, merge_head):
        return [], [
            "MERGE_HEAD identity is unknown or changed before put-back: "
            "another merge or an unreadable marker was left with its paths untouched"
        ]
    recovery = _recover_captures(tree)
    result = _merge_result(tree, start, source) if start else None
    own = _own_paths(tree, start, result) if result else None
    staged = _W.git(
        tree, "diff", "--cached", "--name-only", "--no-renames", z=True, timeout=G.LISTING_TIMEOUT
    ).paths()
    unmerged = _W.git(
        tree, "diff", "--name-only", "--diff-filter=U", z=True, timeout=G.LISTING_TIMEOUT
    ).paths()
    if own is None or staged is None or unmerged is None or result is None:
        return [], [
            *recovery,
            "git could not list or recompute the merge's own paths; nothing put back",
        ]
    if not _merge_head_is_current(tree, merge_head):
        return [], [
            *recovery,
            "MERGE_HEAD changed identity after the merge's path-list preflight: "
            "another merge is open; no path was put back",
        ]
    touched = set(staged) | set(unmerged)
    paths = [p for p in own if p in touched]
    problems = recovery + [
        m for m in (_put_back_one(tree, p, result, p in unmerged, start) for p in paths) if m
    ]
    problems += [m for m in (_left_on_disk(tree, p, start) for p in own if p not in touched) if m]
    if not problems:
        problems += _drop_own_merge_head(tree, source, merge_head)
    return paths, problems
