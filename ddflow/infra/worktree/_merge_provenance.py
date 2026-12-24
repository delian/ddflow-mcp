"""Attempt lineage for merge put-back.

Identity is allocated before Git writes the index or MERGE_HEAD, not adopted from a
post-attempt snapshot. Git carries that attempt token in MERGE_MSG as a comment line;
its own config override strips the comment from successful merge commits. The complete
candidate is the token, the source OID (or the squash-only absent rval), and the first
observed identities of MERGE_HEAD and MERGE_MSG. Relatively privileged comparisons are
allowed only with that candidate, and are repeated at every mutation boundary.
"""

from __future__ import annotations

import secrets
import stat
from dataclasses import dataclass
from pathlib import Path

from ddflow.adapters.clock import DEFAULT as CLOCK
from ddflow.adapters.env import DEFAULT as ENV
from ddflow.adapters.fs import read_regular_file_nofollow

from .. import fsio as RFS
from .. import git as G
from .. import worktree as _W
from . import _mergeroll as RB
from ._mergeroll_git import OWN_LOCK

_ATTEMPT_LINE = "# ddflow-merge-attempt: "
_SCISSORS_LINE = "# ------------------------ >8 ------------------------"
_SQUASH_ABSENT = "<squash-no-merge-head>"
_INHERIT_STRATEGY = object()
_CAT_FILE_FIELD_COUNT = 3
_MERGE_MSG_MAX_BYTES = 1_048_576
_TOKEN_BYTES = 32
_INDEX_LOCK_WAIT_S = 1.0
_INDEX_LOCK_POLL_S = 0.01


@dataclass(frozen=True)
class _MergeProvenance:
    """One caller-allocated attempt and its first observed candidate, or a named error."""

    candidate: tuple[str, str, tuple[int, int, int, int] | None, tuple[int, int, int, int]]
    error: str = ""
    source: str = ""
    squash: bool = False
    #: The record `_mergeleft.begin` made just before git ran, for an attempt whose markers go.
    begun: object = None


def _new_merge_attempt() -> str:
    """A worker/attempt-unique token, allocated before any merge-staging call."""
    return secrets.token_hex(16)


def _merge_attempt_args(args: list[str], token: str) -> list[str]:
    """Attach token to the merge's private MERGE_MSG, later stripped from commit history."""
    out = list(args)
    at = out.index("-m") + 1
    out[at] = f"{out[at]}\n\n{_SCISSORS_LINE}\n{_ATTEMPT_LINE}{token}"
    flags = ["--edit", "--cleanup=scissors"]
    if out[0] == "merge":
        out[-1:-1] = flags
    elif out[0] == "commit":
        out.extend(flags)
    return out


def _merge_git_env() -> dict[str, str]:
    """Cut only the provenance suffix on commit, retaining inherited Git config entries."""
    try:
        index = int(ENV.get("GIT_CONFIG_COUNT", "0") or "0")
    except ValueError:
        index = 0
    return {
        "GIT_EDITOR": "true",
        "GIT_CONFIG_COUNT": str(index + 2),
        f"GIT_CONFIG_KEY_{index}": "core.commentString",
        f"GIT_CONFIG_VALUE_{index}": "#",
        f"GIT_CONFIG_KEY_{index + 1}": "commit.cleanup",
        f"GIT_CONFIG_VALUE_{index + 1}": "scissors",
    }


def _git_path(tree: Path, name: str) -> Path | None:
    result = _W.git(tree, "rev-parse", "--path-format=absolute", "--git-path", name)
    return Path(result.out) if result.ok and result.out else None


def _path_identity(path: Path | None) -> tuple[int, int, int, int] | None:
    if path is None:
        return None
    try:
        entry = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(entry.st_mode):
        return None
    return entry.st_dev, entry.st_ino, entry.st_ctime_ns, entry.st_size


def _message_attempt(tree: Path) -> tuple[str, tuple[int, int, int, int] | None]:
    location = _git_path(tree, "MERGE_MSG")
    identity = _path_identity(location)
    if location is None or identity is None or identity[3] > _MERGE_MSG_MAX_BYTES:
        return "", None
    body = read_regular_file_nofollow(location)
    if body is None or len(body) > _MERGE_MSG_MAX_BYTES:
        return "", None
    try:
        lines = body.decode("utf-8", errors="strict").splitlines()
    except UnicodeDecodeError:
        return "", None
    # Exactly one record, anywhere: duplicates (even byte-identical) are competing RIDs.
    attempts = [line[len(_ATTEMPT_LINE) :] for line in lines if line.startswith(_ATTEMPT_LINE)]
    if len(attempts) != 1 or len(attempts[0]) != _TOKEN_BYTES:
        return "", None
    try:
        int(attempts[0], 16)
    except ValueError:
        return "", None
    return attempts[0], identity


def _commit_oid(tree: Path, revision: str) -> str | None:
    """Return a commit OID, "" for confirmed absence, or None for unreadable/invalid input."""
    expression = f"{revision}^{{commit}}"
    result = _W.git(tree, "cat-file", "--batch-check", input=f"{expression}\n".encode())
    if not result.ok:
        return None
    fields = result.out.split()
    if fields == [expression, "missing"]:
        return ""
    if (
        len(fields) == _CAT_FILE_FIELD_COUNT
        and fields[1] == "commit"
        and RB._OID.fullmatch(fields[0])
    ):
        return fields[0]
    return None


def _candidate(tree: Path, source: str, squash: bool) -> _MergeProvenance:
    """Read the current candidate without inferring ownership from source content alone."""

    def invalid(candidate, error: str) -> _MergeProvenance:
        return _MergeProvenance(candidate, error, source, squash)

    want = _commit_oid(tree, source)
    token, message_identity = _message_attempt(tree)
    if not token or message_identity is None:
        return invalid(
            ("", "", None, None), "MERGE_MSG attempt token is missing, ambiguous or unreadable"
        )
    head = _commit_oid(tree, "MERGE_HEAD")
    if squash:
        if head:
            return invalid(("", "", None, message_identity), "unexpected squash MERGE_HEAD")
        if head is None or want is None:
            return invalid(
                ("", "", None, message_identity), "commit or MERGE_HEAD absence is unknown"
            )
        cid = _SQUASH_ABSENT
        head_identity = None
    else:
        if not head or want is None:
            return invalid(
                (token, "", None, message_identity),
                "MERGE_HEAD/source is absent or unreadable; expected absence is not stale",
            )
        cid = head
        head_identity = _path_identity(_git_path(tree, "MERGE_HEAD"))
        if head_identity is None:
            return invalid(
                (token, cid, None, message_identity), "MERGE_HEAD identity is intangible"
            )
        if cid != want:
            return invalid(
                (token, cid, head_identity, message_identity),
                "MERGE_HEAD and expected source disagree",
            )
    return _MergeProvenance(
        (token, cid, head_identity, message_identity), source=source, squash=squash
    )


def _observe_merge_attempt(tree: Path, token: str, source: str, *, squash: bool = False):
    """First-observe a candidate after this attempt; absence remains invalid for a real merge."""
    observed = _candidate(tree, source, squash)
    if observed.error:
        return observed
    if observed.candidate[0] != token:
        return _MergeProvenance(
            observed.candidate, "another attempt wrote MERGE_MSG", observed.source, observed.squash
        )
    return observed


def _merge_head_is_current(
    tree: Path, provenance: object, source: str = "", *, squash: object = _INHERIT_STRATEGY
) -> bool:
    """Recompute the scoped candidate once and require its exact durable tuple to match."""
    if not isinstance(provenance, _MergeProvenance) or provenance.error:
        return False
    strategy = provenance.squash if squash is _INHERIT_STRATEGY else squash is True
    current = _candidate(tree, source or provenance.source, strategy)
    return not current.error and current.candidate == provenance.candidate


def _current(tree: Path, provenance: _MergeProvenance) -> bool:
    return _merge_head_is_current(tree, provenance)


def _put_back(tree: Path, source: str, start: str, *, provenance: _MergeProvenance | None = None):
    """Rollback only a joined attempt; private ad-hoc entry has no authority to adopt state."""
    if not isinstance(provenance, _MergeProvenance) or provenance.error:
        detail = provenance.error if isinstance(provenance, _MergeProvenance) else "not joined"
        return [], [f"merge provenance is {detail or 'unknown'}; nothing was put back"]
    if not _current(tree, provenance):
        return [], [
            "MERGE_HEAD/MERGE_MSG lineage is unknown or changed before put-back; nothing was put back"
        ]
    location = _git_path(tree, "index")
    if location is None:
        return [], ["git could not locate its put-back lock; nothing put back"]
    lock = location.parent / "ddflow-put-back.lock"
    try:
        manager = RFS.file_lock(lock, timeout_s=0)
        manager.__enter__()
    except RFS.LockTimeout:
        return [], ["another merge put-back is active; its live captures were left untouched"]
    except OSError as exc:
        return [], [f"could not hold the merge put-back lock ({exc}); nothing put back"]
    try:
        if not _current(tree, provenance):
            return [], [
                "MERGE_HEAD/MERGE_MSG lineage changed at the put-back lock; nothing was put back"
            ]
        return _put_back_locked(tree, source, start, provenance)
    finally:
        manager.__exit__(None, None, None)


def _put_back_locked(tree: Path, source: str, start: str, provenance: _MergeProvenance):
    """Put back validated paths, rechecking lineage before every mutating path stage."""
    recovery = RB._recover_captures(tree)
    result = RB._merge_result(tree, start, source) if start else None
    own = RB._own_paths(tree, start, result) if result else None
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
    if not _current(tree, provenance):
        return [], [
            *recovery,
            "MERGE_HEAD/MERGE_MSG lineage changed after path-list preflight; no path was put back",
        ]
    touched = set(staged) | set(unmerged)
    paths = [path for path in own if path in touched]
    problems = list(recovery)
    for path in paths:
        if not _current(tree, provenance):
            problems.append(
                f"{path}: MERGE_HEAD/MERGE_MSG lineage changed before path put-back; left as found"
            )
            break
        # The capture/index primitives receive the same check at their mutation locks.
        problem = RB._put_back_one(
            tree,
            path,
            result,
            path in unmerged,
            start,
            before_mutate=lambda: _current(tree, provenance),
        )
        if problem:
            problems.append(problem)
    problems += [
        message
        for path in own
        if path not in touched
        if (message := RB._left_on_disk(tree, path, start))
    ]
    if not problems:
        problems += _drop_own_merge_head(tree, provenance)
    return paths, problems


def _unlink_validated_merge_head(location: Path) -> None:
    """The single destructive filesystem step, called only with Git's real index lock held."""
    location.unlink()


def _release_lock_file(location: Path) -> None:
    """Release one lock pathname; peers become legal only after this publication step."""
    location.unlink()


def _acquire_index_lock_for_drop(lock: Path) -> OSError | None:
    """Bounded O_EXCL retry; flocking a live Git lock file would not exclude Git itself."""
    deadline = CLOCK.monotonic() + _INDEX_LOCK_WAIT_S
    while True:
        try:
            RFS.atomic_write(lock, OWN_LOCK, mode=0o600, exclusive=True, fsync=False)
            return None
        except FileExistsError as exc:
            remaining = deadline - CLOCK.monotonic()
            if remaining <= 0:
                return exc
            CLOCK.sleep(min(_INDEX_LOCK_POLL_S, remaining))
        except OSError as exc:
            return exc


def _terminal_merge_artifacts() -> tuple[str, str, str, str]:
    """The entire terminal merge/squash state whose later cleanup must be all-or-reported. The
    message goes last: it names the attempt, so a cleanup that was cut short can be finished."""
    return "MERGE_MODE", "AUTO_MERGE", "SQUASH_MSG", "MERGE_MSG"


def _drop_terminal_merge_files(tree: Path) -> list[str]:
    """Remove terminal Git merge-message/mode files, only while index.lock is held."""
    problems = []
    for name in _terminal_merge_artifacts():
        location = _git_path(tree, name)
        if location is None:
            problems.append(f"{name}: could not locate terminal state; left alone")
            continue
        try:
            location.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            problems.append(f"{name}: could not remove terminal state ({exc}); left alone")
    return problems


def _terminal_merge_files_absent(tree: Path) -> bool:
    """True only when every terminal artifact is proven absent (errors are unknown, not absent)."""
    for name in _terminal_merge_artifacts():
        location = _git_path(tree, name)
        if location is None:
            return False
        try:
            location.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return False
        return False
    return True


def _delete_validated_merge_state(
    tree: Path,
    location: Path | None,
    provenance: _MergeProvenance,
    *,
    squash: bool,
    terminal: bool,
) -> list[str]:
    """Delete the locked candidate's merge artifacts; its caller owns the lock files."""
    if not _current(tree, provenance):
        return ["MERGE_HEAD lineage changed at its locked index; left alone"]
    if not squash:
        try:
            _unlink_validated_merge_head(location)
        except OSError as exc:
            return [f"MERGE_HEAD: could not remove the validated marker ({exc}); left alone"]
    return _drop_terminal_merge_files(tree) if terminal else []


def _drop_own_merge_head(
    tree: Path, provenance: _MergeProvenance, *, terminal: bool = True
) -> list[str]:
    """Hold Git's index.lock across final RID validation and terminal state removal."""
    squash = provenance.squash or provenance.candidate[1] == _SQUASH_ABSENT
    if squash and provenance.error and _terminal_merge_files_absent(tree):
        return []
    if squash and not terminal:
        return []
    location = _git_path(tree, "MERGE_HEAD")
    index = _git_path(tree, "index")
    if index is None or location is None:
        return ["MERGE_HEAD/index: could not locate their locks; left alone"]
    index_lock = index.with_name(f"{index.name}.lock")
    marker_lock = location.with_name(f"{location.name}.lock")
    index_created = False
    marker_created = False
    problem = ""
    release_problems = []
    try:
        # A real git reset/merge must take index.lock before staging a replacement. With this
        # lock held, no standard Git restart can turn the validated marker into a peer's.
        lock_error = _acquire_index_lock_for_drop(index_lock)
        if lock_error is not None:
            problem = (
                f"MERGE_HEAD: bounded retry could not acquire {index_lock} ({lock_error}); "
                "the marker and lock were left alone. Retry after the lock owner finishes; "
                "no lock was treated as stale or deleted automatically."
            )
        else:
            index_created = True
            if not squash:
                RFS.atomic_write(marker_lock, OWN_LOCK, mode=0o600, exclusive=True, fsync=False)
                marker_created = True
            state_problems = _delete_validated_merge_state(
                tree, location, provenance, squash=squash, terminal=terminal
            )
            problem = state_problems[0] if state_problems else ""
            release_problems += state_problems[1:]
    except OSError as exc:
        problem = (
            f"MERGE_HEAD: could not lock its validated lineage for removal ({exc}); left alone"
        )
    finally:
        if marker_created:
            try:
                _release_lock_file(marker_lock)
            except OSError as exc:
                release_problems.append(f"MERGE_HEAD: could not release {marker_lock} ({exc})")
        if index_created:
            try:
                _release_lock_file(index_lock)
            except OSError as exc:
                release_problems.append(f"MERGE_HEAD/index: could not release {index_lock} ({exc})")
    return ([problem] if problem else []) + release_problems
