"""Timeout-resilient post-lease helpers for `claim`, extracted to keep `claim.py` under 600 lines.

Once `_acquire` commits a lease, `AppendLockTimeout` on a later append must never exit 2
(`could-not-run`) while leaving a live lease behind: either the fresh lease is rolled back
before re-raising, the secondary marker is skipped with a warning, or the held lease is
reported honestly with `Outcome.failed`.
"""

from __future__ import annotations

from pathlib import Path

from ...core import outcome as O
from ...infra.log._lock import AppendLockTimeout
from ...services import choices as CHO
from .._globwarn import hot_file_warnings, missing_globs
from ._claim_helpers import _bind_tree, _Bound, _undo_claim
from .claim_submodules import _claim_warnings
from .sync import note_on_claim


def _undo_or_fail_held(
    log,
    item: str,
    held_before: bool,
    holder: str,
    undo_note: str,
    fail_reason: str,
    *,
    reraise: AppendLockTimeout | None = None,
) -> O.Outcome | None:
    """Release a fresh lease on failure; return `Outcome.failed` if it stays held."""
    if held_before:
        if reraise is None:
            return None
        return O.failed("item.claimed", f"lease is held by {holder}, {fail_reason}", id=item)
    try:
        _undo_claim(log, item, held_before, undo_note)
    except AppendLockTimeout:
        return O.failed("item.claimed", f"lease is held by {holder}, {fail_reason}", id=item)
    if reraise is not None:
        raise reraise
    return None


def _bind_tree_safe(
    repo: Path,
    log,
    cfg,
    st,
    item: str,
    want,
    held_before: bool,
    called_from: Path | None,
    no_worktree: bool,
    holder: str,
) -> _Bound | O.Outcome:
    """Bind the worktree, rolling back a fresh lease if events.lock times out."""
    try:
        return _bind_tree(repo, log, cfg, st, item, want, held_before, called_from, no_worktree)
    except AppendLockTimeout as exc:
        out = _undo_or_fail_held(
            log,
            item,
            held_before,
            holder,
            "claim timed out: could not bind worktree",
            f"but binding the worktree timed out on events.lock ({exc}); "
            f"re-run `ddflow claim {item}` to rebind.",
            reraise=exc,
        )
        assert out is not None
        return out


def _note_on_claim_safe(repo: Path, item: str, wt, agent: str) -> None:
    """Auto-sync an existing tree on claim; skip rather than aborting on lock timeout."""
    try:
        note_on_claim(repo, item, wt, agent)
    except AppendLockTimeout:
        if wt is not None:
            wt.sync_note = "auto-sync: skipped (events.lock contended)"


def _record_started(log, cfg, item: str, timeout_notes: list[str]) -> None:
    """Record item.started and default choices in one transaction; best-effort on lock timeout."""
    try:
        with log.transaction():
            log.append("item.started", item, {})
            # The first branch made is where the branching model starts to matter: an unmade
            # choice is defaulted here, on the record, and followed from now on.
            CHO.adopt_defaults(log, cfg, ["model", "integration"])
    except AppendLockTimeout:
        timeout_notes.append(
            "events.lock contended after binding worktree: item.started was not recorded; "
            "lease and worktree are active."
        )


def _reopen_stale_merge_safe(
    log, claimed, item: str, tree_bound: bool, held_before: bool, holder: str, reopen_fn
) -> dict[str, str] | O.Outcome:
    """Reopen a stale merge; on lock timeout, roll back a fresh lease or fail honestly."""
    try:
        return reopen_fn(log, claimed, item, tree_bound)
    except AppendLockTimeout as exc:
        out = _undo_or_fail_held(
            log,
            item,
            held_before,
            holder,
            "claim timed out: could not record item.reworked",
            f"but reopening the stale merge ({claimed.merged_sha[:12]}) timed out on "
            f"events.lock ({exc}); re-run `ddflow claim {item}` to record item.reworked.",
            reraise=exc,
        )
        assert out is not None
        return out


def _attach_claim_warnings(  # noqa: PLR0913, PLR0917 -- forwarding claim warning inputs
    out: O.Outcome,
    stand: Path,
    cfg,
    lz,
    stale_notes: list[str],
    notes: list,
    checked,
    agent_id: str,
    timeout_notes: list[str],
    bug_globs: list[str] | None,
    no_globs_fn,
) -> None:
    """Attach glob, timeout, and bug-glob warnings to a successful claim outcome."""
    warned = [
        *missing_globs(stand, cfg, lz.globs),
        *hot_file_warnings(cfg, lz.globs),
        *stale_notes,
        *_claim_warnings(notes, checked),
        *no_globs_fn(lz.globs, out.data["item"], agent_id),
    ]
    if warned:
        out.data["glob_warnings"] = warned
    if timeout_notes:
        out.data["warnings"] = timeout_notes
    if bug_globs:
        out.data["globs_from_bug"] = bug_globs
