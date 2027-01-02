"""The landing step of `merge`, run while no other lane merges or commits in the checkout
(split from `merge.py`; B5fba98f087)."""

from __future__ import annotations

import contextlib
from pathlib import Path

from ...core import outcome as O
from ...infra import worktree as W
from ...infra.fsio import LockTimeout
from .merge_landing import _commit_shards_before_merge, _failed_landing_outcome
from .merge_notes import _landed_anyway


def _say_waiting(say, wait_s: float):
    """What to tell the caller while another merge has the checkout (None: nobody listens)."""
    if say is None:
        return None
    return lambda _waited: say(
        f"waiting for another merge in this checkout to finish, at most {wait_s:g}s "
        "([worktree].merge_wait_s)"
    )


def _landed_note(repo: Path, wt, landed_before: str, branch_head: str, r) -> str:
    """What a clean merge has to say, mostly ""; else the note `_landed_anyway` has for a failure that landed."""
    if r.ok:
        return getattr(r, "note", "")  # `_landover.Landed` has one; its module loads on demand
    return _landed_anyway(repo, wt, landed_before, branch_head, r)


def _land_in_turn(  # noqa: PLR0913 -- the landing step of `merge`, with what it already holds
    land,
    repo: Path,
    cfg,
    log,
    it,
    wt,
    proof,
    message: str,
    branch_head: str,
    renew,
    *,
    on_progress,
    borrowed: bool,
) -> O.Outcome | tuple[str, str, str, str]:
    """Commit the shards and land the branch while no other lane merges or commits here.

    ``(merge_since, landed_before, landed_after, landed_note)``, or the outcome that ends the
    merge: nothing landed."""
    item = it.id
    # The primary keeps its event shards uncommitted between doors; a branch that also
    # changes a shard (an older/newer copy of an agent's log) then makes git refuse the
    # merge with 'local changes would be overwritten', leaving the operator to hand-commit
    # a shard first (B6b7e47955e). Commit the shards HERE, before git merges, so they are
    # not the uncommitted work git refuses to overwrite.
    #
    # ``check_after_merge``'s ``since`` is "the base the merge started from" (ddflow/api/ci.py):
    # the target's HEAD before the landing's own shard commit, so the tripwire range is the
    # merge the caller asked for and not every file. Read it BEFORE EC.commit_at below, which
    # also moves the base by landing the event shards (B6b7e47955e); the range a caller saw
    # must not skip that commit and start from a base the caller never held (Be40e9c84d5).
    #
    # All of it under the checkout's merge lock: a merge or an event-log commit of another lane
    # runs before the first read or after the last, never between them, so the recorded range
    # is this landing's alone (B5fba98f087).
    root, wait_s = W.repo_root(repo), cfg.worktree.merge_wait_s
    turn = contextlib.ExitStack()
    try:
        turn.enter_context(W.merge_lock(root, wait_s, on_wait=_say_waiting(on_progress, wait_s)))
    except LockTimeout as exc:
        return _failed_landing_outcome(
            repo, cfg, log, it, wt, item, "", W.busy(root, wait_s, exc), borrowed=borrowed
        )
    with turn:
        merge_since = W.rev(repo, wt.base)
        _commit_shards_before_merge(log, cfg, item, wt.branch, wt.base)
        # Capture the pre-merge base AFTER the shard commit above, when one was made: that
        # commit moves the base (it lands the event shards on the primary), so a landing check
        # against a rev read before it would misread a refused git merge the shard commit caused
        # as "landed anyway". Under ff-only the helper commits nothing, so `landed_before` equals
        # `merge_since`: still the right read for `_landed_anyway`, just with no shard commit stepped.
        landed_before = W.rev(repo, wt.base)
        (on_progress or (lambda _line: None))(f"merging {wt.branch} into {wt.base} ...")
        renew()
        r, moved = land(repo, cfg, wt, item, proof, message or f"merge {item}: {it.title}")
        if moved is not None:
            return moved
        landed_note = _landed_note(repo, wt, landed_before, branch_head, r)
        if (
            failed := _failed_landing_outcome(
                repo, cfg, log, it, wt, item, landed_note, r, borrowed=borrowed
            )
        ) is not None:
            return failed
        # What the base now points at: the landing. Falls back to the branch head only if
        # the base cannot be read back, which a merge that just succeeded makes unlikely.
        return merge_since, landed_before, W.rev(repo, wt.base), landed_note
