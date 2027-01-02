"""Committing and merging a worktree's branch into the base, and removing the tree."""

from __future__ import annotations

from dataclasses import replace
from functools import partial
from pathlib import Path

from ...config import Config
from .. import fsio
from .. import git as G
from .. import worktree as _W
from . import _inway as WAY
from . import _mergeleft as LEFT
from ._landover import over_same
from ._locate import Worktree, _ignore_inside, list_worktrees, repo_root, scratch_tree
from ._merge_provenance import (
    _commit_oid,
    _drop_own_merge_head,
    _merge_attempt_args,
    _merge_git_env,
    _merge_head_is_current,
)
from ._mergeattempt import (
    _NAMED,
    _attempt,
    _clear_own_throwaway,
    _markers_gone,
    _merge_open_refusal,
    _observe,
    _put_back,
    _put_back_failed,
    _recorded_without_files,
    _settle_unmarked,
    _squash_put_back,
    _throwaway_prefix,
)
from ._mergecore import GIT_REFUSED, _state_deleted
from ._mergelock import busy, merge_lock
from ._mergeroll import _lost_race
from ._state import UNREADABLE, ahead, dirty, unreadable


def commit(
    wt: Worktree,
    message: str,
    paths: list[str] | None = None,
    *,
    trailers: dict[str, str] | None = None,
) -> G.GitResult:
    """Commit with explicit paths and machine-readable trailers.

    Explicit paths, never ``-A``: a parallel agent's unrelated file staged into your
    commit is a corruption that is very hard to notice and very hard to undo. The
    ``Item:`` trailer is what lets an audit reconcile commits against the queue with
    ``git log --format='%(trailers:key=Item)'`` instead of parsing prose.
    """
    if paths:
        _W.git(wt.path, "add", "--", *paths)
    else:
        _W.git(wt.path, "add", "-u")
    body = message
    tr = dict(trailers or {})
    tr.setdefault("Item", wt.item)
    body += "\n\n" + "\n".join(f"{k}: {v}" for k, v in tr.items())
    return _W.git(wt.path, "commit", "-m", body)


def checked_out_at(repo: Path, branch: str) -> Path | None:
    """The worktree (primary or linked) that has ``branch`` checked out, if any."""
    for entry in list_worktrees(repo):
        if entry.get("branch", "") == f"refs/heads/{branch}":
            return Path(entry["worktree"])
    return None


def merge(
    repo: Path, cfg: Config, wt: Worktree, *, message: str = "", base_sha: str = ""
) -> G.GitResult:
    """Merge the task branch into base, optionally binding it to a verified target commit."""
    return merge_into(
        repo, cfg, wt.base, wt.branch, message=message or f"merge {wt.item}", base_sha=base_sha
    )


def merge_into(
    repo: Path, cfg: Config, target: str, source: str, *, message: str, base_sha: str = ""
) -> G.GitResult:
    """Merge ``source`` into ``target`` without switching any checkout's branch.

    Three cases, by where ``target`` is checked out:

    * **in the primary** — merge there, as ddflow always has.
    * **nowhere** — merge in a throwaway worktree of ``target``, then remove it. This
      is what gitflow needs: a hotfix lands on production AND develop, and the primary
      can be on at most one of them. It used to be refused ("check out X yourself"),
      which under gitflow meant every hotfix and every release stopped for a person.
      The throwaway tree touches no one's files; only the branch ref moves.
    * **in some other linked worktree** — refused. Merging there changes files under
      whoever is working in it, which is exactly the live-session hazard rule 1 exists
      for, and a throwaway tree is impossible because git allows a branch checked out
      in one place only.

    One merge runs per checkout at a time (`_mergelock`); a second one waits its turn, at most
    `[worktree].merge_wait_s`. What a killed merge left is put back first (`_mergeleft`).
    """
    root = repo_root(repo)
    try:
        with merge_lock(root, cfg.worktree.merge_wait_s):
            if left := LEFT.recover(root):
                return G.GitResult(GIT_REFUSED, "", left, attempted=False)
            return _merge_into(root, cfg, target, source, message, base_sha)
    except fsio.LockTimeout as exc:
        return busy(root, cfg.worktree.merge_wait_s, exc)


def _merge_into(
    root: Path, cfg: Config, target: str, source: str, message: str, base_sha: str
) -> G.GitResult:
    """`merge_into`, with the checkout's merge lock held."""
    if not _W.git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{target}").ok:
        return G.GitResult(
            GIT_REFUSED,
            "",
            f"target branch {target!r} does not exist. Create it (for gitflow: "
            f"`git branch {target} <production>`), or set [flow] / [worktree].base_ref.",
            attempted=False,
        )
    wt_root = (root / cfg.worktree.root).resolve()
    where = checked_out_at(root, target)
    if where is not None:
        kept = _clear_own_throwaway(root, wt_root, where, target)
        if kept:
            return G.GitResult(GIT_REFUSED, "", kept, attempted=False)
        where = where if kept is None else checked_out_at(root, target)
    if where is not None and where.resolve() != root.resolve():
        return G.GitResult(
            GIT_REFUSED,
            "",
            (
                f"{target!r} is checked out in the worktree {where}. ddflow will NOT merge "
                f"into a tree someone may be working in, and git allows a branch checked "
                f"out in only one place. Finish or move that session, then re-run."
            ),
            attempted=False,
        )
    if where is not None:
        land = partial(_merge_at, root, cfg, source, message, base_sha)
        return over_same(root, source, land(), land)
    wt_root.mkdir(parents=True, exist_ok=True)
    _ignore_inside(root, wt_root)
    with scratch_tree(root, target, prefix=_throwaway_prefix(target), under=wt_root) as s:
        if s.path is None:
            return G.GitResult(
                s.add.code,
                s.add.out,
                f"could not stage a merge of {target}: {s.add.err}",
                attempted=False,
            )
        # Made for this one merge and removed with whatever it holds, a failure's files and a
        # hook's edits too: the branch's work is on the branch, and a kept tree would block it.
        return _merge_at(s.path, cfg, source, message, base_sha)


def _merge_at(tree: Path, cfg: Config, source: str, message: str, base_sha: str) -> G.GitResult:
    if not base_sha:
        return _merge_here(tree, cfg, source, message)
    # Prepare the configured merge from the proved commit in isolation. Promotion
    # uses the existing staged ff compare-and-swap and cannot incorporate a newer tip.
    with scratch_tree(tree, base_sha, detach=True, prefix="ddflow-proved-") as prepared:
        if prepared.path is None:
            return replace(prepared.add, attempted=False)
        result = _merge_here(prepared.path, cfg, source, message)
        if not result.ok:
            return replace(result, attempted=False)
        merge_sha = head_sha(prepared.path)
        if not merge_sha:
            return G.GitResult(
                GIT_REFUSED, "", "could not read the prepared merge", attempted=False
            )
        promote = replace(cfg, worktree=replace(cfg.worktree, merge_strategy="ff-only"))
        return _merge_here(tree, promote, merge_sha, message, expected_start=base_sha)


def _stale_merge_head(tree: Path) -> str:
    """The MERGE_HEAD sha when it is a stale leftover, else "".

    A concluded merge can leave MERGE_HEAD behind pointing at an ancestor of HEAD; git
    then refuses every later merge with ``You have not concluded your merge (MERGE_HEAD
    exists)`` and ``git merge --quit`` clears it (B1b8d31b8c6). Only an ancestor sha is
    stale: a MERGE_HEAD not yet in HEAD is a merge genuinely in progress, so it stays
    untouched. Staged files do not matter either way: a MERGE_HEAD already in HEAD means
    its merge committed, and ``git merge --quit`` removes only MERGE_HEAD, never the index.
    """
    head = _W.git(tree, "rev-parse", "-q", "--verify", "MERGE_HEAD")
    if not head.ok or not head.out:
        return ""
    if not _W.git(tree, "merge-base", "--is-ancestor", head.out, "HEAD").ok:
        return ""
    return head.out


def _premerge(tree: Path, expected_start: str = "") -> tuple[G.GitResult | None, bool | None]:
    if expected_start and head_sha(tree) != expected_start:
        return (
            G.GitResult(
                GIT_REFUSED,
                "",
                "target moved after standalone proof; run ddflow merge again",
                attempted=False,
            ),
            None,
        )
    """The pre-merge state, with a stale MERGE_HEAD cleared first.

    Returns ``(refusal, was_merging)``. ``refusal`` is set only when a stale MERGE_HEAD
    blocks the merge and clearing it failed; ``was_merging`` is what `merging` reported
    AFTER a stale MERGE_HEAD was cleared (a merge genuinely in progress stays True, and is
    always someone else's, never aborted).
    """
    was_merging = merging(tree)
    if was_merging is not True:
        return None, was_merging
    stale = _stale_merge_head(tree)
    if not stale:
        return None, True
    cleared = _W.git(tree, "merge", "--quit")
    if not cleared.ok:
        return (
            G.GitResult(
                GIT_REFUSED,
                "",
                f"a stale MERGE_HEAD ({stale}) already contained in HEAD blocks the merge, "
                f"and clearing it failed ({cleared.err}): run `git -C {tree} merge --quit` "
                f"by hand.",
                attempted=False,
            ),
            None,
        )
    return None, False


def _lost(r: G.GitResult) -> bool:
    """Did git fail because another process moved HEAD or deleted the merge's state under it?"""
    return not r.ok and (_lost_race(r.err or r.out) or _state_deleted(r))


def _not_clear(
    tree: Path, source: str, start: str, r: G.GitResult, provenance: object
) -> G.GitResult | None:
    """Put a lost attempt back; why the merge cannot be tried again, or None when it can."""
    return (
        _put_back_refusal(tree, source, start, r, provenance=provenance)
        or _merge_open_refusal(tree, r)
        or _recorded_without_files(tree, source, start)
    )


def _after_lost_race(
    tree: Path,
    args: list[str],
    cfg: Config,
    r: G.GitResult,
    was_merging: bool | None,
    source: str,
    start: str,
    provenance: object,
    *,
    may_retry: bool = True,
) -> tuple[G.GitResult, str, bool, object]:
    """One bounded retry, unless a standalone proof pinned the first target."""
    squash = False  # staged as no-ff --no-commit even for squash
    if not may_retry or was_merging is not False or not _lost(r):
        return r, start, False, provenance
    if (refusal := _not_clear(tree, source, start, r, provenance)) is not None:
        return refusal, start, True, provenance
    settled = _rollback_state(tree)
    again = head_sha(tree)
    before_retry = _merge_open_refusal(
        tree, G.GitResult(GIT_REFUSED, "", "the merge retry was not started")
    )
    if before_retry is None and (settled is None or _rollback_state(tree) != settled):
        before_retry = G.GitResult(
            GIT_REFUSED,
            "",
            "After put-back, another merge or write changed the checkout state, or git could "
            f"not certify it unchanged. Retry NOT started; leave {tree}'s paths and index "
            "untouched for their owner.",
        )
    if before_retry is not None:
        return before_retry, again, True, provenance
    retry, retry_provenance = _attempt(tree, args, cfg, source, again, squash)
    if not retry.ok and not _lost(retry):
        return (
            G.GitResult(
                GIT_REFUSED,
                retry.out,
                f"{retry.err or retry.out}\n\nThe failed retry's checkout state is not this "
                "retry's to alter: another merge or writer may own it. No put-back, "
                f"MERGE_HEAD removal, abort, or reset was run; inspect `git -C {tree} status`.",
            ),
            again,
            True,
            retry_provenance,
        )
    if not retry.ok:
        refusal = _not_clear(tree, source, again, retry, retry_provenance)
        if refusal is not None:
            return refusal, again, True, retry_provenance
        retry = G.GitResult(
            GIT_REFUSED,
            retry.out,
            f"{retry.err or retry.out}\n\nThe retry's paths were put back one by one and "
            f"MERGE_HEAD dropped; {tree} is as it was.",
        )
        return retry, again, True, retry_provenance
    return retry, again, False, retry_provenance


def _put_back_refusal(
    tree: Path, source: str, start: str, r: G.GitResult, *, provenance: object
) -> G.GitResult | None:
    """The protected failure after lineage-checked per-path put-back, or None when clean."""
    _, problems = _put_back(tree, source, start, provenance=provenance)
    return _put_back_failed(tree, r, problems) if problems else None


def _rollback_state(tree: Path) -> str | None:
    """A bounded exact checkout-state snapshot for the single-retry safety comparison."""
    result = _W.git(
        tree,
        "status",
        "--porcelain",
        "-z",
        "--untracked-files=all",
        timeout=G.LISTING_TIMEOUT,
    )
    return result.out if result.ok else None


def _finish_failed_merge(
    tree: Path,
    source: str,
    r: G.GitResult,
    was_merging: bool | None,
    start: str,
    protected: bool,
    provenance: object,
    *,
    squash: bool = False,
) -> G.GitResult | None:
    """A protected refusal or the normal abort result; None when no failure is finished."""
    if protected:
        return r
    if not r.ok and was_merging is True:
        return G.GitResult(r.code, r.out, r.err, attempted=False)  # someone else's merge
    # Not `not was_merging`: None still gets the re-probe and its indeterminate warning.
    if not r.ok and was_merging is not True:
        now = merging(tree)
        if was_merging is False and _markers_gone(tree, provenance):
            return _settle_unmarked(tree, source, r, start, provenance)
        if now and was_merging is False:
            if not _merge_head_is_current(tree, provenance, source, squash=squash):
                return G.GitResult(
                    GIT_REFUSED,
                    r.out,
                    f"{r.err or r.out}\n\nAnother merge cannot be distinguished from this "
                    "attempt's merge lineage. Whole-tree abort was NOT run; leave "
                    f"{tree}'s index, resolutions, "
                    "paths, MERGE_MSG, and MERGE_HEAD to their owner for inspection. Inspect "
                    f"`git -C {tree} status`; retry only after that owner concludes or "
                    "explicitly abandons its merge.",
                )
            return _abandon_merge(tree, source, r, start, provenance=provenance)
        if now is None or now:
            return G.GitResult(
                r.code,
                r.out,
                f"{r.err or r.out}\n\n{tree} may be left mid-merge, and git could not say "
                f"whether by this merge, so it was not aborted: check `git -C {tree} status`, "
                f"and `git -C {tree} merge --abort` if it is this one.",
                # Indeterminate before the attempt: a merge found open now may be someone
                # else's, so this branch was not demonstrably judged.
                attempted=was_merging is not None,
            )
    return None


def _ff_only_precheck(tree: Path, source: str, start: str) -> G.GitResult | None:
    """Refuse non-ff or unknown ancestry before an ff attempt touches its checkout."""
    target = _commit_oid(tree, source)
    if not target:
        return G.GitResult(GIT_REFUSED, "", f"could not resolve {source} as a commit")
    if target == start:
        return G.GitResult(0, "", "Already up to date", attempted=False)
    ancestor = _W.git(tree, "merge-base", "--is-ancestor", start, target)
    if ancestor.ok:
        return None
    reason = (
        "not possible to fast-forward"
        if ancestor.code == 1 and not ancestor.unavailable
        else f"could not prove fast-forward ancestry ({ancestor.err or ancestor.code})"
    )
    return G.GitResult(GIT_REFUSED, ancestor.out, reason)


def _finish_ff_only(tree: Path, r: G.GitResult, start: str, provenance: object) -> G.GitResult:
    """Finish a token-staged ff with an atomic expected-start ref update, or put it back."""
    if not r.ok:
        return r
    if provenance.error:
        settled = _ff_only_precheck(tree, provenance.source, start)
        if settled is not None and settled.ok and head_sha(tree) == start:
            return settled
        return G.GitResult(
            GIT_REFUSED, r.out, f"ff merge attempt has no RID: {provenance.error}; nothing removed"
        )
    source_oid = provenance.candidate[1]
    source = provenance.source
    stale_lineage = _ff_only_precheck(tree, source_oid, start)
    if stale_lineage is not None:
        if stale_lineage.ok:
            return stale_lineage
        refusal = _put_back_refusal(tree, source, start, r, provenance=provenance)
        if refusal is not None:
            return refusal
        refusal = _merge_open_refusal(tree, stale_lineage)
        return refusal if refusal is not None else stale_lineage
    dropped = _drop_own_merge_head(tree, provenance, terminal=False)
    if dropped:
        return G.GitResult(
            GIT_REFUSED,
            r.out,
            f"ff staged but its validated MERGE_HEAD could not be dropped: {'; '.join(dropped)}",
        )
    source_tip = source_oid
    updated = _W.git(
        tree,
        "update-ref",
        "HEAD",
        source_oid,
        start,
        env={SQUASH_OF: source_tip},
    )
    attempt = provenance.candidate[0]
    terminal = _observe(tree, attempt, source, provenance)
    if not updated.ok:
        if head_sha(tree) != start:
            return G.GitResult(
                GIT_REFUSED,
                r.out,
                f"{updated.err or updated.out}\n\nHEAD no longer equals this ff attempt's start. "
                "The checkout and merge metadata were not rolled back; inspect their owner.",
            )
        refusal = _put_back_refusal(
            tree, source, start, updated, provenance=terminal
        ) or _merge_open_refusal(tree, updated)
        if refusal is not None:
            return refusal
        return G.GitResult(
            GIT_REFUSED,
            r.out,
            f"{updated.err or updated.out}\n\nThe ff attempt's paths and terminal merge state "
            f"were put back one by one; HEAD remains {start[:12]} and {tree} is as it was.",
        )
    cleanup = _drop_own_merge_head(tree, terminal)
    if cleanup:
        return G.GitResult(
            GIT_REFUSED,
            updated.out,
            f"HEAD advanced to {source_oid[:12]} but terminal merge-state cleanup failed: "
            f"{'; '.join(cleanup)}; inspect `git -C {tree} status`.",
        )
    return G.GitResult(0, updated.out or r.out, updated.err)


def _merge_here(
    tree: Path, cfg: Config, source: str, message: str, *, expected_start: str = ""
) -> G.GitResult:
    # NO blanket dirty check here. An earlier version refused whenever the primary had
    # any modified tracked file, on the stated grounds that "a merge would mix them
    # into the result". That premise is FALSE, and a probe says so: merging with an
    # unrelated file dirty succeeds, the local edit does NOT enter the merge commit,
    # and it stays uncommitted afterwards. Git refuses precisely and only when the
    # merge would OVERWRITE a locally-modified file, and it names those files exactly.
    # Duplicating that judgement more crudely only refused safe merges -- including,
    # routinely, a merge blocked by ddflow's own freshly-written config.
    args = ["merge"]
    if cfg.worktree.merge_strategy == "no-ff":
        args.append("--no-ff")
    elif cfg.worktree.merge_strategy == "ff-only":
        args.append("--ff-only")
    elif cfg.worktree.merge_strategy == "squash":
        # Stage with a token-bearing MERGE_HEAD/MSG pair; a squash cannot put a caller token
        # in SQUASH_MSG. The validated marker is dropped before the one-parent commit below.
        args += ["--no-ff", "--no-commit"]
    args += ["-m", message, source]
    refusal, was_merging = _premerge(tree, expected_start)
    refusal = refusal or WAY.refusal(tree, source)
    if refusal is not None:
        return refusal
    start = expected_start or head_sha(tree)
    ff_only = cfg.worktree.merge_strategy == "ff-only" and bool(start)
    if ff_only:
        blocked = _ff_only_precheck(tree, source, start)
        if blocked is not None:
            return blocked
        args = ["merge", "--no-ff", "--no-commit", "-m", message, source]
    r = _merge_recorded(tree, cfg, args, source, message, start, was_merging, expected_start)
    if r.ok or not LEFT.unsettled(tree):
        LEFT.end(tree)
    return r


def _merge_recorded(
    tree: Path,
    cfg: Config,
    args: list[str],
    source: str,
    message: str,
    start: str,
    was_merging: bool | None,
    expected_start: str,
) -> G.GitResult:
    """Run the prepared merge under its record, settle a failure, and conclude ff and squash."""
    ff_only = cfg.worktree.merge_strategy == "ff-only" and bool(start)
    squash = False  # staged as no-ff --no-commit even for squash
    r, provenance = _attempt(tree, args, cfg, source, start, squash)
    r, start, protected, provenance = _after_lost_race(
        tree, args, cfg, r, was_merging, source, start, provenance, may_retry=not expected_start
    )
    finished = _finish_failed_merge(
        tree, source, r, was_merging, start, protected, provenance, squash=squash
    )
    if finished is not None:
        return finished
    if ff_only:
        return _finish_ff_only(tree, r, start, provenance)
    if r.ok and cfg.worktree.merge_strategy == "squash":
        # `git merge --squash` STAGES the result and commits nothing -- `-m` is accepted
        # and ignored. So a squash "merge" used to report success with the work sitting
        # uncommitted in the primary, the task branch never reachable from base, and
        # `remove_on_merge` then refusing to delete a tree it believed unmerged.
        # Nothing to commit means the branch was already contained; that is success.
        if _W.git(tree, "diff", "--cached", "--quiet").ok:
            _, problems = _put_back(tree, source, start, provenance=provenance)
            return _put_back_failed(tree, r, problems) if problems else r
        if provenance.error:
            return G.GitResult(
                GIT_REFUSED,
                r.out,
                f"squash staged without provable attempt lineage: {provenance.error}; "
                "its index and markers were left untouched. Inspect `git -C "
                f"{tree} status`; retry only after the actual owner concludes or explicitly "
                "abandons that merge. No automatic reset or commit is authorized.",
            )
        dropped = _drop_own_merge_head(tree, provenance, terminal=False)
        if dropped:
            return G.GitResult(
                GIT_REFUSED,
                r.out,
                f"squash staged but its validated MERGE_HEAD could not be dropped: "
                f"{'; '.join(dropped)}; no squashed commit or reset was attempted. Inspect "
                f"`git -C {tree} status` and named locks; retry only after the actual owner "
                "concludes or explicitly abandons its merge.",
            )
        attempt = provenance.candidate[0]  # a successful retry's token, not the initial one
        # Names what is squashed, so the lease hook can see the commit is exactly the
        # automatic merge (enforce.clean_merge_conclusion) -- as git's own GITHEAD_
        # does for a real merge.
        squashed = _W.git(tree, "rev-parse", "--verify", "--quiet", f"{source}^{{commit}}").out
        commit_message = _merge_attempt_args(["commit", "-m", message], attempt)[2]
        c = _W.git(
            tree,
            "commit",
            "-m",
            commit_message,
            env={SQUASH_OF: squashed, **_merge_git_env()},
        )
        if not c.ok:
            provenance = _observe(tree, attempt, source, provenance)
            # No whole-index reset: only this lineage's paths may be put back.
            state = _squash_put_back(
                tree, source, "the one-parent squash commit failed", start, provenance
            )
            return G.GitResult(
                GIT_REFUSED, c.out, f"squash staged but commit failed: {c.err or c.out}\n\n{state}"
            )

        final = _observe(tree, attempt, source, provenance)
        cleanup = _drop_own_merge_head(tree, final)
        if cleanup:
            return G.GitResult(
                GIT_REFUSED,
                c.out,
                f"the squash commit succeeded but terminal merge-state cleanup failed: "
                f"{'; '.join(cleanup)}; HEAD was not rolled back. Inspect `git -C {tree} status`.",
            )
        return c
    return r


#: Set by `ddflow merge` on the commit that concludes a squash: the squashed commit, so
#: the lease hook can tell the commit is exactly the automatic merge
#: (`enforce.clean_merge_conclusion`), as git's own GITHEAD_ does for a real merge.
SQUASH_OF = "DDFLOW_SQUASH_OF"


def merging(tree: Path) -> bool | None:
    """Is ``tree`` in the middle of a merge: MERGE_HEAD set, or a path left unmerged?

    None when git could not list unmerged paths: "could not tell" is not "no".
    """
    head = _W.git(tree, "rev-parse", "-q", "--verify", "MERGE_HEAD")
    if head.ok or head.unavailable:
        return True if head.ok else None
    unmerged = G.unmerged(tree)
    return None if unmerged is None else bool(unmerged)


def _abandon_merge(
    tree: Path,
    source: str,
    r: G.GitResult,
    start: str = "",
    *,
    provenance: object,
) -> G.GitResult:
    """Put back only this joined attempt; never race a whole-tree abort against a restart."""
    conflicts = G.unmerged(tree)
    why = r.err or r.out
    if conflicts is None:
        head = f"merging {source} failed and git could not list the conflicting paths:\n{why}"
        fix = "Merge the base into your branch, in your worktree, and run merge again."
    elif conflicts:
        head = f"merging {source} conflicts in: " + ", ".join(conflicts[:_NAMED])
        if len(conflicts) > _NAMED:
            head += f" (and {len(conflicts) - _NAMED} more)"
        fix = (
            "Merge the base into your branch, in your worktree, resolve, commit, and "
            "run merge again."
        )
    else:
        head = f"merging {source} was refused before its commit:\n{why}"
        fix = "Fix what refused it, then run merge again."
    paths, problems = _put_back(tree, source, start, provenance=provenance)
    state = (
        f"The merge was aborted by putting back its {len(paths)} path(s) one by one and "
        f"dropping MERGE_HEAD; {tree} is as it was, every other uncommitted change kept."
        if not problems
        else f"Putting back the joined merge failed ({'; '.join(problems[:_NAMED])}): "
        f"{tree} is left mid-merge. Its remaining index, paths, MERGE_MSG and MERGE_HEAD "
        f"were not adopted or cleared. Inspect `git -C {tree} status`; retry only after the "
        "actual owner concludes or explicitly abandons its merge."
    )
    return G.GitResult(GIT_REFUSED, r.out, f"{head}\n\n{state} {fix}")


def head_sha(path: Path) -> str:
    r = _W.git(path, "rev-parse", "HEAD")
    return r.out if r.ok else ""


def remove(
    repo: Path, cfg: Config, wt: Worktree, *, force: bool = False, landed_tip: str = ""
) -> G.GitResult:
    """Remove a worktree, refusing to destroy unmerged work unless forced.

    ``landed_tip`` is the caller's proof that the commits ahead of the base, up to that
    commit, are not work (a landed item's merge-main/pin leftovers): the commit count is not
    a reason to refuse while HEAD is still that commit (a later one is work, and refuses),
    but uncommitted files still are, and git itself refuses them atomically with the removal
    (no ``--force``), so a file written after the check is not lost."""
    root = repo_root(repo)
    if not force:
        d, a = dirty(wt), ahead(wt)
        a = 0 if landed_tip and a > 0 and head_sha(wt.path) == landed_tip else a
        if unreadable(d) or a < 0:
            # Unknown is not clean: an unmeasured tree may hold anything (B028b11b4cb).
            why = d[0][len(UNREADABLE) :] if unreadable(d) else f"no commit count vs {wt.base}"
            return G.GitResult(
                2,
                "",
                (
                    f"refusing to remove {wt.path}: could not measure it ({why}). "
                    f"Inspect with `git -C {wt.path} status`; pass --force once you are certain."
                ),
            )
        if d or a > 0:
            return G.GitResult(
                2,
                "",
                (
                    f"refusing to remove {wt.path}: {len(d)} uncommitted file(s), "
                    f"{a} unmerged commit(s). Inspect with `git -C {wt.path} diff {wt.base}`; "
                    f"pass --force once you are certain."
                ),
            )
    args = ["worktree", "remove"] + (["--force"] if force else []) + [str(wt.path)]
    r = _W.git(root, *args)
    if not r.ok and wt.path.exists() and force:
        fsio.rmtree(wt.path)
        _W.git(root, "worktree", "prune")
        return G.GitResult(0, "removed (pruned)", "")
    if r.ok:
        _W.git(root, "branch", "-d", wt.branch)
    return r
