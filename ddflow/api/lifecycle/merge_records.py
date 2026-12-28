"""The events a landing records and the approval it spends (split out of `merge.py`).

Part of `ddflow.api.lifecycle`; `merge` imports these names."""

from __future__ import annotations

from ...core.bookkeeping import is_log_layer
from ...infra import worktree as W
from ...services import changes as CH
from ...services import drift as DR
from ...services import merge_force as MF


def _record_forced(log, item: str, sha: str, gates, stamp, agent: str) -> None:
    """The `merge.forced` event of a landing that went over unsettled gates (no-op otherwise)."""
    if stamp is not None:
        log.append(
            "merge.forced",
            item,
            {"sha": sha, "unmet_gates": gates.awaiting(), "approval": stamp, "agent": agent},
        )


def _record_moves(log, repo, item: str, before: str, after: str, sha: str) -> None:
    """Record one `path.moved` per rename, move or package split this landing did, derived
    from git rename detection on the branch's diff (MV-path-moves). Each record is
    self-contained (old path, new path, the merge sha), so replay rebuilds the move list
    from history alone -- nothing is stored that is not in the log. git that could not
    answer DOES record an unavailable record (``how = "unavailable"``), never nothing:
    "could not tell" is never read as "nothing moved"."""
    moves = DR.moves_between(repo, before, after)
    if moves is None:
        log.append("path.moved", item, {"old": "", "new": "", "sha": sha, "how": "unavailable"})
        return
    for m in moves:
        log.append("path.moved", item, {"old": m.old, "new": m.new, "sha": sha, "how": m.how})


def _record_reconciled(
    repo, cfg, log, it, item: str, landed_before: str, landed_after: str, branch_head: str
) -> None:
    """Record `merge.reconciled` when this landing touched a file another item changed since
    this item forked: the reconcile-at-merge safety net of D-lease-hold-limit-r2. Complete is
    then refused until the affected tests pass on the reconciled tree, unless
    `[lease].reconcile_tests = off`. A clean landing over nothing records nothing."""
    if cfg.lease.reconcile_tests == "off":
        return
    fork = it.base_sha or landed_before
    mine = CH.changed_paths(repo, fork, tip=branch_head, include=("committed",), fork=True)
    if mine is None:
        # git could not tell what this item changed (a lost rev, a shallow tree): fail CLOSED
        # with a reconcile whose empty file list still blocks, so an unreconciled overlap is
        # never silently skipped when the probe cannot answer.
        log.append(
            "merge.reconciled",
            item,
            {"files": [], "base": landed_before, "main": landed_after, "unknown": True},
        )
        return
    # ddflow's own log layer is union-merged and covered by no test: a landing always
    # appends to its shard and adds blobs, so counting them demanded a reconciled run for
    # nearly every parallel landing (B111590cbc4).
    mine = [p for p in mine if not is_log_layer(p)]
    if not mine:
        return
    if not it.base_sha:
        # No recorded fork (a located/resumed worktree records no base_sha, or an imported
        # item never had one): what `main` changed since this item REALLY forked is
        # unanswerable, and `fork` fell back to `landed_before`, so the `moved` probe below
        # would compare `landed_before` with itself and read empty. Fail CLOSED -- reconcile
        # over MY files with `unknown`, so an overlapping merge is never silently skipped
        # when the fork is unknown.
        log.append(
            "merge.reconciled",
            item,
            {"files": sorted(mine), "base": landed_before, "main": landed_after, "unknown": True},
        )
        return
    # The overlap trigger is "this landing touched a file `main` changed since this item
    # forked" -- another item merged since the fork, OR a main-into-branch conflict resoved at
    # sync (a direct `main` commit touching a file this branch also touched). Both are the one
    # set `mine ∩ moved`, where `moved` is what `landed_before` did since `fork`; a direct
    # `main` commit is a `moved` file with no `merged_sha`, so it no longer slips past a
    # per-item loop.
    moved = CH.changed_paths(repo, fork, tip=landed_before, include=("committed",), fork=True)
    if moved is None:
        # git could not tell what `main` changed since the fork: fail CLOSED by reconciling
        # over MY files, so an unanswerable probe still holds complete for a reconciled test.
        log.append(
            "merge.reconciled",
            item,
            {"files": sorted(mine), "base": landed_before, "main": landed_after, "unknown": True},
        )
        return
    files = sorted(set(mine) & {p for p in moved if not is_log_layer(p)})
    if files:
        # A file the branch already carries exactly as `main` had it (main merged into the
        # branch, then this landing fast-forwarded) was reconciled before landing, not by it.
        # Only a file whose branch tip still differs from `main` before the landing counts.
        # `git_paths` names a file as it is on disk; None: git could not tell, so all of them count.
        names = ("diff", "--name-only", "--no-renames", landed_before, branch_head)
        diverging = W.git_paths(repo, *names)
        if diverging is not None:
            files = sorted(set(files) & set(diverging))
    if files:
        log.append(
            "merge.reconciled",
            item,
            {"files": files, "base": landed_before, "main": landed_after},
        )


def _spend_after_land(log, cfg, item: str, gates, stamp: dict | None, pending: str) -> dict | None:
    """Spend an agent's approval only now the landing landed (B527b0a518c). ``pending`` names
    the approval id to spend, and is "" unless `authorise` validated a real `--approval <id>`;
    a person's `--force` and a standing-policy stamp pass through untouched. A spend that fails
    after a concurrent consumer (or expiry between validation and spend) returns a STRUCTURED
    marker (`spend: "failed"`) -- never a valid-looking proof, and never a silent drop."""
    if not pending:
        return stamp
    spent = MF.spend(log, cfg, item, gates, pending)
    return spent.stamp if spent.ok else {"ask": pending, "spend": "failed", "note": spent.message}
