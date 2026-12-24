"""What a merge that failed part way left behind, put back exactly.

`_merge_provenance` puts back an attempt it can still recognise by its token in ``MERGE_MSG``.
This module covers the attempt whose markers are gone (another process's commit in the same
checkout deletes them, B5fba98f087) or whose process died. Both rest on a record written just
before git starts (`begin`): the commit the merge started from, the commit it lands, and which
of the merge's own paths were already changed in the checkout.

A path is put back only when the merge writes it, it was unchanged before the attempt, and it
still holds byte for byte what the merge wrote. Everything else is named and left as it is.
The callers hold the merge lock (`_mergelock`), so no other ddflow merge or commit is running.
"""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import asdict, dataclass
from pathlib import Path

from ddflow.adapters import procscan
from ddflow.adapters.clock import DEFAULT as CLOCK

from .. import fsio as RFS
from .. import git as G
from .. import worktree as _W
from . import _merge_provenance as MP
from . import _mergeroll as RB

RECORD = "ddflow-merge-attempt.json"
_TOKEN = re.compile(r"[0-9a-f]{32}")
#: Most paths a message names before it says how many more there are.
_NAMED = 10


@dataclass(frozen=True)
class Attempt:
    """One merge attempt as it stood just before git started."""

    token: str
    start: str
    source: str
    #: ``source`` as the merge was given it: git writes that name into conflict markers.
    name: str
    #: The merge's own paths that were changed or untracked before it; None: git could not say.
    before: tuple[str, ...] | None
    #: SQUASH_MSG's identity before it: a squash staged by somebody else since has another one.
    squash_msg: tuple[int, ...] | None = None


def _record_path(tree: Path) -> Path | None:
    return MP._git_path(tree, RECORD)


def begin(tree: Path, token: str, source: str, start: str) -> Attempt:
    """Record the attempt that is about to run; the record outlives a killed process."""
    oid = MP._commit_oid(tree, source) or ""
    own = _own(tree, start, oid)
    listed = _W.git(tree, "status", "--porcelain", "--untracked-files=all", z=True)
    changed = G.parse_status(listed)
    before = None
    if own is not None and changed is not None:
        dirty = {p for entry in changed for p in entry.paths}
        before = tuple(p for p in own if p in dirty)
    squash = MP._path_identity(MP._git_path(tree, "SQUASH_MSG"))
    attempt = Attempt(token, start, oid, source, before, squash)
    where = _record_path(tree)
    if where is not None:
        RFS.atomic_write(where, json.dumps(asdict(attempt)), mode=0o600)
    return attempt


def end(tree: Path) -> None:
    """The attempt is settled: its record is no longer needed."""
    where = _record_path(tree)
    if where is not None:
        where.unlink(missing_ok=True)


def recorded(tree: Path) -> Attempt | None:
    """The attempt whose process died before it settled, or None (an unreadable record too:
    nothing is ever put back on a guess)."""
    where = _record_path(tree)
    held = MP._path_identity(where)
    if where is None or held is None or held[3] > MP._MERGE_MSG_MAX_BYTES:
        return None
    body = RFS.read_regular_file_nofollow(where)
    if not body:
        return None
    try:
        raw = json.loads(body)
        before = raw["before"]
        squash = raw["squash_msg"]
        found = Attempt(
            str(raw["token"]),
            str(raw["start"]),
            str(raw["source"]),
            str(raw["name"]),
            None if before is None else tuple(map(str, before)),
            None if squash is None else tuple(map(int, squash)),
        )
    except (ValueError, KeyError, TypeError):
        return None
    sound = (
        _TOKEN.fullmatch(found.token)
        and RB._OID.fullmatch(found.start)
        and RB._OID.fullmatch(found.source)
    )
    return found if sound else None


def _own(tree: Path, start: str, source: str) -> list[str] | None:
    result = RB._merge_result(tree, start, source) if start and source else None
    return RB._own_paths(tree, start, result) if result else None


def missing_from_head(tree: Path, source: str, start: str) -> list[str] | None:
    """The paths landing ``source`` on ``start`` changes that HEAD does not hold as that merge
    writes them; None when git cannot say, which is not "none"."""
    oid = MP._commit_oid(tree, source)
    result = RB._merge_result(tree, start, oid) if start and oid else None
    own = RB._own_paths(tree, start, result) if result else None
    differ = _listed(tree, "--no-renames", result, "HEAD") if result else None
    if own is None or differ is None:
        return None
    return [p for p in own if p in differ]


def _undisturbed(tree: Path, attempt: Attempt) -> bool:
    """Is no other merge, squash or pick open here? Our own ``MERGE_HEAD`` may be left when
    only its message was deleted; a message that is not ours is somebody else's merge."""
    head = MP._commit_oid(tree, "MERGE_HEAD")
    message = MP._git_path(tree, "MERGE_MSG")
    if head is None or message is None:
        return False
    if message.exists() and MP._message_attempt(tree)[0] != attempt.token:
        return False
    if head and head != attempt.source:
        return False
    if MP._path_identity(MP._git_path(tree, "SQUASH_MSG")) != attempt.squash_msg:
        return False
    return all(MP._commit_oid(tree, name) == "" for name in ("CHERRY_PICK_HEAD", "REVERT_HEAD"))


def put_back(tree: Path, attempt: Attempt) -> tuple[list[str], list[str]]:
    """``(paths put back, problems)`` for an attempt that did not land."""
    named = attempt.name if MP._commit_oid(tree, attempt.name) == attempt.source else ""
    result = RB._merge_result(tree, attempt.start, named or attempt.source)
    own = RB._own_paths(tree, attempt.start, result) if result else None
    staged = _listed(tree, "--cached", "--no-renames")
    unmerged = _listed(tree, "--diff-filter=U")
    if result is None or own is None or staged is None or unmerged is None:
        return [], ["git could not list what the merge wrote; nothing was put back"]
    touched = staged | unmerged
    todo = [p for p in own if p in touched or _written(tree, p, result)]
    if not todo and not MP._commit_oid(tree, "MERGE_HEAD"):
        return [], _finish_markers(tree, attempt)
    if attempt.before is None:
        return [], ["what the checkout held before the merge is not known; nothing was put back"]
    if not _undisturbed(tree, attempt):
        return [], ["another merge or squash is open in this checkout; nothing was put back"]

    done, problems = [], []
    for path in todo:
        if path in attempt.before:
            problems.append(f"{path}: was already changed before the merge; left as found")
            continue
        problem = RB._put_back_one(
            tree,
            path,
            result,
            path in unmerged,
            attempt.start,
            before_mutate=lambda: _undisturbed(tree, attempt),
            disk_only=path not in touched,
        )
        problems += [problem] if problem else []
        done += [] if problem else [path]
    if not problems:
        problems += _drop_markers(tree, attempt)
    return done, problems


def _listed(tree: Path, *how: str) -> set[str] | None:
    r = _W.git(tree, "diff", "--name-only", *how, z=True, timeout=G.LISTING_TIMEOUT).paths()
    return None if r is None else set(r)


def _written(tree: Path, path: str, result: str) -> bool:
    """Did the merge write ``path`` to disk without staging it (git was stopped in between)?"""
    entry, head = RB._result_entry(tree, result, path), RB._result_entry(tree, "HEAD", path)
    if entry is None or head is None or entry == head:
        return False
    on_disk = tree / path
    if not on_disk.exists() and not on_disk.is_symlink():
        return not any(entry)  # the merge deletes it
    return bool(entry[1]) and RB._disk_blob(tree, path) == entry[1]


def _finish_markers(tree: Path, attempt: Attempt) -> list[str]:
    """Remove what a put-back that was stopped while removing the markers left: the message, which
    names the attempt, goes last."""
    ours = MP._message_attempt(tree)[0] == attempt.token
    return _drop_markers(tree, attempt) if ours else []


def _drop_markers(tree: Path, attempt: Attempt) -> list[str]:
    """Remove this attempt's own merge markers, under git's index lock."""
    index = MP._git_path(tree, "index")
    if index is None:
        return ["could not locate git's index lock; the merge markers were left"]
    lock = index.with_name(f"{index.name}.lock")
    if (busy := MP._acquire_index_lock_for_drop(lock)) is not None:
        return [f"could not hold {lock} ({busy}); the merge markers were left"]
    try:
        if not _undisturbed(tree, attempt):
            return ["another merge opened during the put-back; its markers were left"]
        head = MP._git_path(tree, "MERGE_HEAD")
        if head is not None:
            head.unlink(missing_ok=True)
        # never another's SQUASH_MSG; the message names the attempt, so it goes last
        for name in ("MERGE_MODE", "AUTO_MERGE", "MERGE_MSG"):
            if (marker := MP._git_path(tree, name)) is not None:
                marker.unlink(missing_ok=True)
        return []
    except OSError as exc:
        return [f"could not remove the merge markers ({exc})"]
    finally:
        MP._release_lock_file(lock)


def _still_running(tree: Path, attempt: Attempt) -> str:
    """Why the attempt's git may still be at work although its ddflow is gone, or "". A host
    that lists no processes cannot say, so there it is waited out: ddflow never lets a merge's
    git run longer than `GIT_TIMEOUT`, and twice that is taken as its end."""
    if procscan.DEFAULT.available():
        pids = [
            p.pid for p in procscan.DEFAULT.snapshot() if any(attempt.token in a for a in p.argv)
        ]
        return (
            f"an interrupted merge is still finishing in {tree} (git process {pids[0]})"
            if pids
            else ""
        )
    where = _record_path(tree)
    try:
        age = CLOCK.wall() - where.stat().st_mtime if where is not None else 0.0
    except OSError:
        age = 0.0
    left = 2 * G.GIT_TIMEOUT - age
    if left <= 0:
        return ""
    return (
        f"a merge was interrupted in {tree} {max(0, int(age))}s ago and this host cannot say "
        f"whether its git still runs (that is taken to have ended in {int(left) + 1}s)"
    )


def recover(tree: Path) -> str:
    """Put back what a killed merge left in ``tree``: "" when the next merge may start, else
    why not. Its record goes once nothing of it is staged any more."""
    attempt = recorded(tree)
    if attempt is None:
        end(tree)
        return ""
    if busy := _still_running(tree, attempt):
        return f"{busy}; nothing was touched. Run the merge again once it has ended."
    head = MP._commit_oid(tree, "MERGE_HEAD")
    if head and MP._message_attempt(tree)[0] not in ("", attempt.token):
        return ""  # somebody else's merge: the usual refusal names it
    _, problems = put_back(tree, attempt)
    if not problems:
        end(tree)
        return ""
    own = set(_own(tree, attempt.start, attempt.source) or ())
    if not own & ((_listed(tree, "--cached", "--no-renames") or own) - set(attempt.before or ())):
        end(tree)  # nothing staged: what is named below is a person's to look at, once
    return (
        f"an earlier merge was interrupted in {tree} and not everything could be put back: "
        f"{_named(problems, '; ')}. Nothing was merged now. Look at `git -C {tree} status`, "
        "then run the merge again."
    )


def offer(tree: Path, source: str) -> str:
    """For a merge git refused over changed files: which of them are leftovers of an earlier
    failed merge of ``source`` (staged, byte for byte what this merge writes) with the command
    that restores exactly those, and which are not. "" when none is staged."""
    start = MP._commit_oid(tree, "HEAD") or ""
    result = RB._merge_result(tree, start, source) if start else None
    own = RB._own_paths(tree, start, result) if result else None
    staged = _listed(tree, "--cached", "--no-renames")
    if not own or not staged:
        return ""
    mine = [p for p in own if p in staged]
    same = [p for p in mine if RB._is_merge_output(tree, p, result, False, start)]
    other = sorted(staged - set(same))
    said = []
    if same:
        files = " ".join(shlex.quote(RB._literal(p)) for p in same)
        said.append(
            f"{len(same)} staged file(s) are byte-identical to what this merge writes, so they "
            "are left over from an earlier failed merge and restoring them "
            f"loses nothing: `git -C {shlex.quote(str(tree))} restore --staged --worktree -- {files}`"
        )
    if other:
        said.append(
            f"{len(other)} staged file(s) are somebody's own work, not leftovers of this merge, "
            f"and were not touched: {_named(other, ', ')}"
        )
    return ". ".join(said)


def _named(items: list[str], sep: str) -> str:
    more = len(items) - _NAMED
    return sep.join(items[:_NAMED]) + (f" (and {more} more)" if more > 0 else "")


def unsettled(tree: Path) -> bool:
    """Does the recorded attempt still have staged files here (its put-back was refused)? Then
    the record stays, and the next merge tries the put-back again."""
    attempt = recorded(tree)
    if attempt is None:
        return False
    staged = _listed(tree, "--cached", "--no-renames")
    if staged == set():
        return bool(MP._commit_oid(tree, "MERGE_HEAD"))
    own = _own(tree, attempt.start, attempt.source)
    return staged is None or own is None or bool(set(own) & staged - set(attempt.before or ()))
