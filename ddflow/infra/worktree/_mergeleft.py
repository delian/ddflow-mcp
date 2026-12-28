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

import contextlib
import json
import re
import shlex
from dataclasses import asdict, dataclass
from itertools import islice
from pathlib import Path

from ddflow.adapters import procscan
from ddflow.adapters.clock import DEFAULT as CLOCK
from ddflow.adapters.fs import scan_capture_entries

from ...core.digest import content_digest
from .. import fsio as RFS
from .. import git as G
from .. import worktree as _W
from . import _merge_provenance as MP
from . import _mergeroll as RB

RECORD = "ddflow-merge-attempt.json"
_TOKEN = re.compile(r"[0-9a-f]{32}")
#: Most paths a message names before it says how many more there are.
_NAMED = 10
#: How many staged files a refusal compares with HEAD's history, one git call each.
_BEHIND_ASKED = 50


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
    #: The longest its git may run, for a host that cannot list processes.
    longest_s: float = 2.0 * G.GIT_TIMEOUT


def _record_path(tree: Path) -> Path | None:
    return MP._git_path(tree, RECORD)


#: The record's checksum over its other fields: what decides whether a file is put back is only
#: ever read as it was written, and any change to it makes it a damaged one.
_SEAL = "digest"


def _seal(fields: dict[str, object]) -> str:
    return content_digest(json.dumps(fields, sort_keys=True))


class CannotRecord(Exception):
    """What the checkout holds could not be written down, so the merge must not start: a failure
    could not be undone."""


#: git's exit code for a command line it does not know.
_USAGE = 129


def _own_beforehand(tree: Path, start: str, oid: str) -> list[str] | None:
    """The paths the merge will write; None only for a git too old to work a merge out (its
    leftovers can then not be told from other work, and are never put back)."""
    made = _W.git(tree, "merge-tree", "--write-tree", "--no-messages", start, oid)
    if made.code == _USAGE:  # this git has no `merge-tree --write-tree`
        return None
    if made.code not in (0, 1) or not made.out:
        raise CannotRecord(f"git could not work the merge out beforehand ({made.err[-200:]})")
    own = RB._own_paths(tree, start, made.out.splitlines()[0].strip())
    if own is None:
        raise CannotRecord("git could not list what the merge changes")
    return own


def begin(
    tree: Path, token: str, source: str, start: str, *, longest_s: float = 2.0 * G.GIT_TIMEOUT
) -> Attempt:
    """Record the attempt that is about to run; the record outlives a killed process."""
    oid = MP._commit_oid(tree, source)
    if oid == "":
        raise CannotRecord(f"{source!r} names no commit here")
    listed = _W.git(tree, "status", "--porcelain", "--untracked-files=all", z=True)
    changed = G.parse_status(listed)
    if oid is None or changed is None or not start:
        raise CannotRecord("git could not say what it holds")
    own = _own_beforehand(tree, start, oid)
    before = None
    if own is not None and changed is not None:
        dirty = {p for entry in changed for p in entry.paths}
        before = tuple(p for p in own if p in dirty)
    squash_msg = MP._git_path(tree, "SQUASH_MSG")
    if squash_msg is None:
        raise CannotRecord("git could not say where its state is kept")
    squash = MP._path_identity(squash_msg)
    attempt = Attempt(token, start, oid, source, before, squash, longest_s)
    where = _record_path(tree)
    if where is None:
        raise CannotRecord("git could not say where its state is kept")
    fields = asdict(attempt)
    body = json.dumps({**fields, _SEAL: _seal(fields)})
    if len(body.encode()) > MP._MERGE_MSG_MAX_BYTES:
        raise CannotRecord("too many of the merge's own paths are changed here already")
    try:
        RFS.atomic_write(where, body, mode=0o600)
    except OSError as exc:
        raise CannotRecord(f"the merge record could not be written ({exc})") from exc
    return attempt


def end(tree: Path) -> None:
    """The attempt is settled: its record is no longer needed."""
    where = _record_path(tree)
    if where is not None:
        where.unlink(missing_ok=True)


def _load(tree: Path) -> tuple[Path | None, Attempt | None]:
    """The record's place and the attempt in it. No place: git could not say, which is not "there
    is none". A place without an attempt: none, or one nobody can read."""
    where = _record_path(tree)
    held = MP._path_identity(where)
    if where is None or held is None or held[3] > MP._MERGE_MSG_MAX_BYTES:
        return where, None
    body = RFS.read_regular_file_nofollow(where)
    if not body:
        return where, None
    try:
        raw = json.loads(body)
        if raw.pop(_SEAL) != _seal(raw):
            return where, None
        before = raw["before"]
        squash = raw["squash_msg"]
        found = Attempt(
            str(raw["token"]),
            str(raw["start"]),
            str(raw["source"]),
            str(raw["name"]),
            None if before is None else tuple(map(str, before)),
            None if squash is None else tuple(map(int, squash)),
            float(raw.get("longest_s", 2.0 * G.GIT_TIMEOUT)),
        )
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        return where, None
    sound = (
        _TOKEN.fullmatch(found.token)
        and RB._OID.fullmatch(found.start)
        and RB._OID.fullmatch(found.source)
        and 0 <= found.longest_s < float("inf")
    )
    return where, found if sound else None


def recorded(tree: Path) -> Attempt | None:
    """The attempt whose process died before it settled, or None (an unreadable record too:
    nothing is ever put back on a guess)."""
    return _load(tree)[1]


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


@dataclass(frozen=True)
class _Found:
    """What an attempt left: its result tree and the paths to put back."""

    result: str
    todo: tuple[str, ...]
    touched: frozenset[str]
    unmerged: frozenset[str]
    head: str


def _survey(tree: Path, attempt: Attempt) -> _Found | str:
    """What of ``attempt`` is still here, or why git could not say (then nothing is touched)."""
    named = attempt.name if MP._commit_oid(tree, attempt.name) == attempt.source else ""
    result = RB._merge_result(tree, attempt.start, named or attempt.source)
    own = RB._own_paths(tree, attempt.start, result) if result else None
    staged = _listed(tree, "--cached", "--no-renames")
    unmerged = _listed(tree, "--diff-filter=U")
    head = MP._commit_oid(tree, "MERGE_HEAD")
    if None in (result, own, staged, unmerged, head):
        return "git could not list what the merge wrote; nothing was put back"
    touched = staged | unmerged
    wrote = {p: _written(tree, p, result) for p in own if p not in touched}
    if None in wrote.values():
        return "git could not say what the merge left; nothing was put back"
    todo = tuple(p for p in own if p in touched or wrote[p])
    return _Found(result, todo, frozenset(touched), frozenset(unmerged), head)


def put_back(tree: Path, attempt: Attempt) -> tuple[list[str], list[str]]:
    """``(paths put back, problems)`` for an attempt that did not land. A put-back that was itself
    cut short is taken up again: a file it had captured returns to its place first."""
    _settle_captures(tree, attempt)
    kept = RB._recover_captures(tree)
    found = _survey(tree, attempt)
    if isinstance(found, str):
        return [], [*kept, found]
    if _file_is_out(tree):  # its place is empty and it could not be returned: not over yet
        return [], kept
    if not found.todo and not found.head:
        return [], [*kept, *_finish_markers(tree, attempt)]
    if attempt.before is None:
        return [], [
            *kept, "what the checkout held before the merge is not known; nothing was put back",
        ]  # fmt: skip
    if not _undisturbed(tree, attempt):
        return [], [
            *kept, "another merge or squash is open in this checkout; nothing was put back",
        ]  # fmt: skip
    done, problems = [], []
    for path in found.todo:
        problem = _one_back(tree, attempt, found, path)
        problems += [problem] if problem else []
        done += [] if problem else [path]
    if not problems:
        problems += _drop_markers(tree, attempt)
    return done, [*kept, *problems]


def _file_is_out(tree: Path) -> bool:
    """Is a file still in a capture while nothing stands in its place?"""
    for scratch in islice(tree.glob(".ddflow-put-back-*"), RB._RECOVERY_DIRS):
        payload = scratch / RB._CAPTURE_PAYLOAD
        if scratch.is_symlink() or not (scratch / RB._CAPTURE_MARKER).is_file():
            continue
        try:
            entries, _seen = scan_capture_entries(payload, RB._RECOVERY_ENTRIES)
        except OSError:
            return True  # what is in it cannot be told
        for entry in entries:
            place = tree / entry.relative_to(payload)
            if not place.exists() and not place.is_symlink():
                return True
    return False


def _settle_captures(tree: Path, attempt: Attempt) -> None:
    """Make the captures of a put-back that was cut short ready for `_recover_captures`.

    One whose process died around the single move it makes says "pending". Whoever made it held the
    merge lock, which is ours now, so nobody is still moving: the file is in it, or never left.
    Marked complete, its file is returned to its place (never over another one), or the empty
    folder goes. One whose place is taken again had finished its work, and is removed when it
    holds exactly what the merge wrote; anything else is kept for a person."""
    result = ""
    for scratch in islice(tree.glob(".ddflow-put-back-*"), RB._RECOVERY_DIRS):
        payload = scratch / RB._CAPTURE_PAYLOAD
        marker = scratch / RB._CAPTURE_MARKER
        if scratch.is_symlink() or not payload.is_dir():
            continue
        with contextlib.suppress(OSError):
            if RFS.read_regular_file_nofollow(marker) == RB._CAPTURE_PENDING_FORMAT:
                RFS.atomic_write(marker, RB._CAPTURE_FORMAT, mode=0o600)
            entries, _seen = scan_capture_entries(payload, RB._RECOVERY_ENTRIES)
            if len(entries) != 1:
                continue
            path = entries[0].relative_to(payload).as_posix()
            if not (tree / path).exists() and not (tree / path).is_symlink():
                continue
            result = result or RB._merge_result(tree, attempt.start, attempt.source) or ""
            same = result and RB._capture_matches(
                tree, path, result, False, attempt.start, entries[0]
            )
            if same and same[0]:
                RFS.rmtree_owned(scratch)


def _one_back(tree: Path, attempt: Attempt, found: _Found, path: str) -> str:
    if path in (attempt.before or ()):
        return f"{path}: was already changed before the merge; left as found"
    return RB._put_back_one(
        tree,
        path,
        found.result,
        path in found.unmerged,
        attempt.start,
        before_mutate=lambda: _undisturbed(tree, attempt),
        disk_only=path not in found.touched,
    )


def _listed(tree: Path, *how: str) -> set[str] | None:
    r = _W.git(tree, "diff", "--name-only", *how, z=True, timeout=G.LISTING_TIMEOUT).paths()
    return None if r is None else set(r)


def _written(tree: Path, path: str, result: str) -> bool | None:
    """Did the merge write ``path`` to disk without staging it (git was stopped in between)?
    None when git cannot say."""
    entry, head = RB._result_entry(tree, result, path), RB._result_entry(tree, "HEAD", path)
    if entry is None or head is None:
        return None
    if entry == head:
        return False
    on_disk = tree / path
    if not on_disk.exists() and not on_disk.is_symlink():
        return not any(entry)  # the merge deletes it
    return bool(entry[1]) and RB._disk_blob(tree, path) == entry[1]


def _finish_markers(tree: Path, attempt: Attempt) -> list[str]:
    """Remove what a put-back that was stopped while removing the markers left: the message, which
    names the attempt, goes last."""
    ours = _message_is_ours(tree, attempt)
    if ours is None:
        return ["git could not say where the merge markers are; they were left"]
    return _drop_markers(tree, attempt) if ours else []


def _message_is_ours(tree: Path, attempt: Attempt) -> bool | None:
    """Is the attempt's own MERGE_MSG still here? None when git cannot say where it would be."""
    if MP._git_path(tree, "MERGE_MSG") is None:
        return None
    return MP._message_attempt(tree)[0] == attempt.token


def _drop_markers(tree: Path, attempt: Attempt) -> list[str]:
    """Remove this attempt's own merge markers, under git's index lock."""
    index = MP._git_path(tree, "index")
    # never another's SQUASH_MSG; the message names the attempt, so it goes last
    names = ("MERGE_HEAD", "MERGE_MODE", "AUTO_MERGE", "MERGE_MSG")
    markers = [MP._git_path(tree, name) for name in names]
    if index is None or None in markers:
        return ["git could not say where the merge markers are; they were left"]
    lock = index.with_name(f"{index.name}.lock")
    if (busy := MP._acquire_index_lock_for_drop(lock)) is not None:
        return [f"could not hold {lock} ({busy}); the merge markers were left"]
    problems = []
    try:
        if not _undisturbed(tree, attempt):
            problems = ["another merge opened during the put-back; its markers were left"]
        else:
            for marker in markers:
                marker.unlink(missing_ok=True)
    except OSError as exc:
        problems = [f"could not remove the merge markers ({exc})"]
    try:
        MP._release_lock_file(lock)
    except OSError as exc:
        problems.append(f"could not release {lock} ({exc}); the next merge removes it")
    return problems


#: The git commands that change a checkout, its index or its HEAD, of those a merge makes.
_WRITERS = frozenset({"merge", "commit", "update-ref", "restore", "rm", "reset", "add"})


def _writes_here(p: procscan.ProcInfo, tree: Path) -> bool:
    """Is ``p`` a git at work on ``tree`` that writes? A killed ddflow's last git call names the
    tree (every one is `git -C <tree> ...`) but not always the attempt."""
    if not p.argv or Path(p.argv[0]).name != "git":
        return False
    return str(tree) in p.argv[1:3] and bool(_WRITERS & set(p.argv[3:]))


def _still_running(tree: Path, attempt: Attempt) -> str:
    """Why the attempt's git may still be at work although its ddflow is gone, or "". A host
    that lists no processes cannot say, so there it is waited out: the longest the attempt may
    run is in its record."""
    if procscan.DEFAULT.available():
        pids = [
            p.pid
            for p in procscan.DEFAULT.snapshot()
            if any(attempt.token in a for a in p.argv) or _writes_here(p, tree)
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
    left = attempt.longest_s - age
    if left <= 0:
        return ""
    return (
        f"a merge was interrupted in {tree} {max(0, int(age))}s ago and this host cannot say "
        f"whether its git still runs (that is taken to have ended in {int(left) + 1}s)"
    )


def _without_record(tree: Path, where: Path) -> str:
    """No attempt can be read. Without a file there was none. One that is there but damaged says
    that a merge was interrupted and not what it wrote, which may be on disk only, where nothing
    else shows it: it is kept, and a person has to look."""
    if not where.exists():
        return ""
    return (
        f"an earlier merge was interrupted in {tree} and its record {where} cannot be read, so "
        "what it left cannot be told; nothing was touched and nothing was merged. Look at "
        f"`git -C {tree} status`, settle what is not yours, delete {where}, then run the merge "
        "again."
    )


def recover(tree: Path) -> str:
    """Put back what a killed merge left in ``tree``: "" when the next merge may start, else
    why not. Its record goes once nothing of it is staged any more."""
    where, attempt = _load(tree)
    if where is None:
        return (
            f"git could not say whether an earlier merge was interrupted in {tree}; nothing was "
            "merged. Run the merge again."
        )
    if attempt is None:
        return _without_record(tree, where)
    if busy := _still_running(tree, attempt):
        return f"{busy}; nothing was touched. Run the merge again once it has ended."
    head = MP._commit_oid(tree, "MERGE_HEAD")
    if head and MP._message_attempt(tree)[0] not in ("", attempt.token):
        return ""  # somebody else's merge: the usual refusal names it
    _, problems = put_back(tree, attempt)
    if not problems:
        end(tree)
        return ""
    if not unsettled(tree):
        end(tree)  # nothing staged: what is named below is a person's to look at, once
    return (
        f"an earlier merge was interrupted in {tree} and not everything could be put back: "
        f"{_named(problems, '; ')}. Nothing was merged now. Look at `git -C {tree} status`, "
        "then run the merge again."
    )


def _index_fell_behind(tree: Path, path: str) -> bool:
    """Is ``path`` on disk what HEAD has, and in the index an EARLIER committed version, or absent?
    Then nobody staged work there: something moved HEAD and the file and left the index behind."""
    head, staged = RB._result_entry(tree, "HEAD", path), RB._staged_entry(tree, path)
    if head is None or staged is None or head == staged or RB._unmerged_entries(tree, path):
        return False  # unknown, not staged at all, or somebody's open conflict
    on_disk = tree / path
    there = on_disk.exists() or on_disk.is_symlink()
    if there != bool(head[1]) or (there and RB._disk_blob(tree, path) != head[1]):
        return False
    if not staged[1]:
        return True
    if head[1] and head[0] != staged[0]:
        return False  # a staged mode (an executable bit) is somebody's
    was = _W.git(
        tree, "log", "-1", "--format=%H", f"--find-object={staged[1]}", "HEAD", "--",
        RB._literal(path), timeout=G.LISTING_TIMEOUT,
    )  # fmt: skip
    return was.ok and bool(was.out.strip())


def _behind(tree: Path, staged: set[str]) -> tuple[list[str], list[str]]:
    """Those of ``staged`` whose index fell behind HEAD, and those that were not looked at."""
    asked = sorted(staged)
    found = [p for p in asked[:_BEHIND_ASKED] if _index_fell_behind(tree, p)]
    return found, asked[_BEHIND_ASKED:]


def _behind_note(tree: Path, behind: list[str]) -> str:
    files = " ".join(shlex.quote(RB._literal(p)) for p in behind)
    return (
        f"The git index is behind HEAD for {len(behind)} file(s): each is on disk as HEAD has "
        "it, and an older committed version (or none) is staged. Do NOT commit these, that takes "
        "the newer version back. Unless somebody staged them on purpose, this brings the index up "
        "to HEAD and touches no file: "
        f"`git -C {shlex.quote(str(tree))} restore --staged -- {files}`"
    )


def offer(tree: Path, source: str) -> str:
    """For a merge git refused over changed files: which of them are leftovers of an earlier
    failed merge of ``source`` (staged, byte for byte what this merge writes) with the command
    that restores exactly those, which only have an index that fell behind HEAD, with the command
    that brings it up, and which are neither. "" when none is staged."""
    start = MP._commit_oid(tree, "HEAD") or ""
    result = RB._merge_result(tree, start, source) if start else None
    own = RB._own_paths(tree, start, result) if result else None
    staged = _listed(tree, "--cached", "--no-renames")
    if not own or not staged:
        return ""
    mine = [p for p in own if p in staged]
    same = [p for p in mine if RB._is_merge_output(tree, p, result, False, start)]
    behind, unasked = _behind(tree, staged - set(same))
    known = staged - {*same, *behind, *unasked}
    edited = [p for p in mine if p in known]
    other = sorted(known - set(mine))
    said = [_behind_note(tree, behind)] if behind else []
    if same:
        files = " ".join(shlex.quote(RB._literal(p)) for p in same)
        said.append(
            f"{len(same)} staged file(s) are byte-identical to what this merge writes, so they "
            "are left over from an earlier failed merge and restoring them "
            f"loses nothing: `git -C {shlex.quote(str(tree))} restore --staged --worktree -- {files}`"
        )
    if edited:
        said.append(
            f"{len(edited)} staged file(s) are of this merge but were changed since, so they were "
            f"not touched: {_named(edited, ', ')}"
        )
    if other:
        said.append(
            f"{len(other)} staged file(s) are somebody's own work, not leftovers of this merge, "
            f"and were not touched: {_named(other, ', ')}"
        )
    said += [f"{len(unasked)} more staged file(s) were not looked at"] * bool(unasked)
    return ". ".join(said)


def _named(items: list[str], sep: str) -> str:
    more = len(items) - _NAMED
    return sep.join(items[:_NAMED]) + (f" (and {more} more)" if more > 0 else "")


def unsettled(tree: Path) -> bool:
    """Is anything of the recorded attempt still here, staged or only on disk, or could git not
    say? Then the record stays, and the next merge takes the put-back up again. A path that was
    changed before the merge is its owner's, so it keeps nothing open."""
    where, attempt = _load(tree)
    if attempt is None:  # a record that is there but cannot be read now is not a settled one
        return where is None or where.exists()
    found = _survey(tree, attempt)
    if isinstance(found, str) or _file_is_out(tree):
        return True
    ours = _message_is_ours(tree, attempt)  # a cleanup that was cut short
    return bool(set(found.todo) - set(attempt.before or ()) or found.head or ours is not False)
