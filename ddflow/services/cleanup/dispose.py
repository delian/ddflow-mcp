"""Tree and branch removal — the one guarded, logged path that deletes a worktree.

``dispose_tree`` is where merge, the PR flow, cleanup and onboarding all end
(B-uni-tree-lifecycle), and ``sweep_finished`` removes a finished item's leftover tree at
session start. Split out of ``ddflow/services/cleanup.py`` (rule r-small-files). It builds
on ``model`` and ``stranded`` and knows nothing about the survey/apply planning above it.
"""

from __future__ import annotations

import contextlib
import shutil
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ...config import Config
from ...core import clock as CK
from ...core.model import DONE, Item, State, fold
from ...infra import fsio
from ...infra import worktree as W
from ...infra.log import EventLog
from ...infra.log._lock import AppendLockTimeout
from ..leaseclock import localize
from .model import Disposal, _key
from .stranded import _protected


@dataclass(frozen=True)
class FinishedDisposal:
    """The confirmed removal target and the reason or follow-up to report."""

    removed: Literal["worktree", "branch", ""] = ""
    reason: str = ""


def record_item_removed(log: EventLog, it) -> None:
    """THE writer of `worktree.removed` (B54909478c4): the item's tree as `claim` recorded
    it (`it.worktree`, often repo-relative), whoever removed it -- merge, the PR flow or
    cleanup -- so a change to the event is made in one place."""
    log.append("worktree.removed", it.id, {"path": it.worktree})


def record_removed(log: EventLog, root: Path, path: str) -> None:
    """`worktree.removed` for every item whose recorded tree is ``path``, as `merge`
    writes it, so the fold stops pointing at a directory that is gone (B5e83fb22cb).
    Call it under ``log.transaction()``, right after the removal."""
    gone = _key(path)
    for it in fold(log.read_all(), strict=False).items.values():
        if it.worktree and _key(str(W.load_path(root, it.worktree))) == gone:
            record_item_removed(log, it)


def dispose_tree(
    repo: Path,
    cfg: Config,
    log: EventLog | None,
    wt: W.Worktree,
    *,
    item: Item | None = None,
    forced_by: str = "",
    landed_tip: str = "",
) -> Disposal:
    """THE removal of a worktree (B-uni-tree-lifecycle): merge, the PR flow, cleanup and
    onboarding all end here, so every one is guarded, serialised with the claims and logged.

    * **Under the log's lock, with the leases re-read**: a tree a LIVE lease holds, or an
      adopted one, is refused (``item``'s own lease -- the caller holds it -- does not count).
      A claim appended between a survey and this call is seen, or waits and then finds no tree.
    * **Guarded by git**: without ``forced_by``, `W.remove` refuses a tree with uncommitted
      files, unmerged commits, or one it could not measure. ``forced_by`` is the caller's
      PROOF that removing whatever the tree holds is safe (the PR head merged on the forge;
      an inspection that found nothing beyond caches): it makes the removal forced, and the
      caller measured the tree itself.
    * ``landed_tip`` is the weaker proof (a landed item's merge/pin leftovers are the only
      commits up to that commit): not forced, so git refuses a file written after the caller's check itself.
    * **Logged**: a removal that worked appends `worktree.removed` for every item still bound to
      this path, read afresh after the removal (B5e83fb22cb): an item rebound to another tree
      meanwhile, ``item`` included, keeps its newer binding.

    ``log`` None is a project that keeps no event log: no lock, no guard, nothing to record.
    """
    root = W.repo_root(repo)
    if log is None:
        had_branch = bool(wt.branch) and W.branch_exists(root, wt.branch)
        r = W.remove(repo, cfg, wt, force=bool(forced_by), landed_tip=landed_tip)
        if not r.ok:
            return Disposal("failed", (r.err or r.out).strip() or f"git exit {r.code}")
        return _drop_branch_after(root, wt, had_branch)
    # The lease check and the reservation of the tree are taken together under the log's lock
    # (short); the removal itself, which can take minutes, runs under the tree's reservation
    # only, so unrelated appenders do not queue behind it
    # (B-worktree-disposal-global-event-lock). A claim of THIS tree appends its lease and
    # then waits in `W.create` for the reservation, so it cannot adopt a tree being deleted.
    with contextlib.ExitStack() as reservation:
        stop = _judge_and_reserve(log, root, cfg, wt, item, reservation)
        if stop is not None:
            return stop
        had_branch = bool(wt.branch) and W.branch_exists(root, wt.branch)
        # A tree already gone (an earlier call removed it but could not record it: the log
        # stayed locked) is only recorded, so a retry repairs the fold instead of failing in git.
        if wt.path.exists():
            r = W.remove(repo, cfg, wt, force=bool(forced_by), landed_tip=landed_tip)
            if not r.ok:
                return Disposal("failed", (r.err or r.out).strip() or f"git exit {r.code}")
        else:  # drop git's registration of the missing tree too, so a new claim can add it
            stale = _forget_registration(root, wt.path)
            if stale:
                return Disposal("failed", f"{wt.path} is gone but {stale}")
        try:
            with log.transaction():
                # path-conditional, read afresh: an item rebound to another tree while the
                # removal ran keeps its new binding
                record_removed(log, root, str(wt.path))
        except AppendLockTimeout:
            # visible stop, not silence: the tree is gone, the fold still points at it. A retry
            # only records it (the tree is already gone).
            return Disposal(
                "failed",
                f"worktree {wt.path} removed but `worktree.removed` was not recorded: the event "
                f"log stayed locked for {log.lock_timeout_s:g}s; branch {wt.branch} is as git left it",
                had_branch=had_branch,
            )
        # still under the reservation: a claim waiting for it must not meet the branch deletion
        return _drop_branch_after(root, wt, had_branch)


def _judge_and_reserve(
    log, root: Path, cfg: Config, wt: W.Worktree, item, stack
) -> Disposal | None:
    """Under the log's lock (short): refuse a protected tree, else reserve it on ``stack``.
    None means reserved; a `Disposal` is the visible stop."""
    try:
        with log.transaction():
            guard = _protected(
                root,
                cfg,
                localize(fold(log.read_all(), strict=False), log, time.time()),
                ignore=item.id if item else "",
            )
            kind, reason = guard.why(str(wt.path), wt.branch)
            if kind:
                return Disposal("refused", reason, kind)
            try:
                stack.enter_context(W.reserve(root, wt.path, 0))
            except fsio.LockTimeout:
                return Disposal("refused", f"{wt.path} is already being removed", "held")
    except AppendLockTimeout:
        return Disposal(
            "failed",
            f"the event log stayed locked for {log.lock_timeout_s:g}s; nothing was removed, retry",
        )
    return None


def _forget_registration(root: Path, tree: Path) -> str:
    """Drop git's registration of THIS missing tree only (never a repository-wide prune, which
    would also drop a peer's transiently missing tree). "" when done, else why it could not."""
    common = W.git(root, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not common.ok:
        return f"git could not locate its directory: {(common.err or common.out).strip()}"
    admin_root = Path(common.out.strip()) / "worktrees"
    want = Path(tree) / ".git"
    for admin in admin_root.glob("*") if admin_root.is_dir() else ():
        try:
            recorded = (admin / "gitdir").read_text("utf-8").strip()
        except FileNotFoundError:
            continue  # positive evidence: that entry is already gone
        except OSError as exc:  # unreadable: fail closed, never report a registration dropped
            return f"its registration {admin} could not be inspected: {exc}"
        if Path(recorded) == want or Path(recorded).resolve() == want.resolve():
            try:
                shutil.rmtree(admin)
            except OSError as exc:
                return f"its registration {admin} could not be removed: {exc}"
    return ""


def _drop_branch_after(root: Path, wt: W.Worktree, had_branch: bool) -> Disposal:
    """The branch of a tree just removed: deleted when fully merged, else named as left."""
    if had_branch and W.branch_exists(root, wt.branch):
        rb = W.git(root, "branch", "-d", wt.branch)
        if not rb.ok:
            left = (rb.err or rb.out).strip() or f"git exit {rb.code}"
            return Disposal("removed", branch_left=left, had_branch=True)
    return Disposal("removed", had_branch=had_branch)


def stands_in(tree: Path, *wheres: Path | None) -> bool:
    """Is any of ``wheres`` the tree or inside it? Deleting a shell's working directory makes
    its next `pwd` fail (B1172da8c35), so such a tree is never removed under its caller."""
    try:
        root = tree.resolve()
    except OSError:
        return False
    for where in wheres:
        if where is None:
            continue
        try:
            here = Path(where).resolve()
        except OSError:
            continue
        if here == root or root in here.parents:
            return True
    return False


def dispose_finished(
    repo: Path, cfg: Config, log: EventLog, it: Item, *, callers: tuple[Path | None, ...] = ()
) -> FinishedDisposal:
    """Report disposal of the OWN tree and branch of an item that is finished with:
    done, abandoned or removed (B79319c6ada, B4757c428f4).

    The one rule `merge` already follows, for the other ways an item ends. Only what
    `dispose_tree` allows goes: a clean tree with nothing unmerged, never an adopted one,
    never one a live lease holds, and never the directory a caller stands in (``callers``,
    as for `merge`). A tree holding uncommitted files or unmerged commits is KEPT and the
    reason says how to look at it; "" means there was nothing to do.
    """
    if not (cfg.worktree.dispose_finished and cfg.worktree.remove_on_merge):
        return (
            FinishedDisposal()
        )  # `remove_on_merge = false` is the standing "keep my trees" setting
    if it.adopted:
        return FinishedDisposal()
    if not it.worktree:
        return _drop_branch(repo, cfg, log, it)
    path = W.load_path(repo, it.worktree)
    if not path.exists():
        return _drop_branch(repo, cfg, log, it)
    if stands_in(path, *callers):
        return FinishedDisposal(
            reason=f"worktree {path} kept: you are standing in it, and removing it would leave your "
            f"shell in a deleted directory. cd {W.repo_root(repo)} -- the next `ddflow brief` "
            f"or `ddflow cleanup --apply` removes it."
        )
    base = it.base or cfg.worktree.base_ref or W.default_branch(repo)
    wt = W.Worktree(item=it.id, path=path, branch=it.branch, base=base)
    # late-bound: honours monkeypatch of the package attr
    _dispose_tree = sys.modules[__package__].dispose_tree

    gone = _dispose_tree(repo, cfg, log, wt, item=it)
    if gone.removed:
        reason = f"branch {it.branch} left: {gone.branch_left}" if gone.branch_left else ""
        return FinishedDisposal("worktree", reason)
    return FinishedDisposal(reason=f"worktree {path} and branch {it.branch} kept: {gone.why}")


def _drop_branch(repo: Path, cfg: Config, log: EventLog, it: Item) -> FinishedDisposal:
    """The branch of an item whose tree is already gone (removed by hand): deleted when it is
    fully merged (`git branch -d` never deletes unmerged work), never while a live lease holds
    it, and named in the answer when it is kept."""
    root = W.repo_root(repo)
    if not it.branch or not W.branch_exists(root, it.branch):
        return FinishedDisposal()
    with log.transaction():
        held = _protected(root, cfg, localize(fold(log.read_all(), strict=False), log, time.time()))
        kind, _why = held.why("", it.branch)
        if kind:
            return FinishedDisposal()
        base = it.base or cfg.worktree.base_ref or W.default_branch(root)
        merged = W.git(root, "merge-base", "--is-ancestor", it.branch, base)
        if merged.code == 1:
            return FinishedDisposal(
                reason=f"branch {it.branch} kept: its tip is not merged into {base}"
            )
        if not merged.ok:
            why = (merged.err or merged.out).strip() or f"git exit {merged.code}"
            return FinishedDisposal(
                reason=f"branch {it.branch} kept: could not verify merged state against {base}: {why}",
            )
        # Git checks the configured upstream when deleting a branch. Use the item's recorded
        # base for this invocation while keeping Git's own checked-out-worktree check.
        upstream = f"refs/heads/{base.removeprefix('refs/heads/')}"
        done = W.git(
            root,
            "-c",
            f"branch.{it.branch}.remote=.",
            "-c",
            f"branch.{it.branch}.merge={upstream}",
            "branch",
            "-d",
            "--",
            it.branch,
        )
    if done.ok:
        return FinishedDisposal(
            "branch", f"branch {it.branch} removed (its worktree was already gone)"
        )
    return FinishedDisposal(
        reason=f"branch {it.branch} kept: {(done.err or done.out).strip() or 'not merged'}"
    )


def _finish_stamps(log: EventLog) -> dict[str, str]:
    """When each abandoned or removed item was finished with: its last such event. Read only
    when a sweep meets such an item, since the fold keeps no time for them."""
    stamps: dict[str, str] = {}
    for ev in log.read_all():
        if ev.kind in ("item.abandoned", "task.removed", "phase.removed"):
            stamps[ev.subject] = ev.ts
    return stamps


def sweep_finished(
    repo: Path,
    cfg: Config,
    log: EventLog,
    state: State,
    *,
    now: float | None = None,
    callers: tuple[Path | None, ...] | None = None,
) -> list[str]:
    """What a session start removes of a finished item's leftover tree (B4757c428f4): `merge`
    keeps the tree it was run from, `abandon` and `remove` keep one the caller stood in or one
    holding work, and nothing else removed them later.

    Covers done, abandoned and removed items, each only once it has been finished longer
    than ``worktree.sweep_min_age_s`` (an item with no known finish time is never old): the
    tree an agent finished in a moment ago may be the directory it still stands in, and the
    caller guard protects only THIS caller. Never the directory this process or the given
    ``callers`` stand in; a tree holding work is kept and named. Returns the sentences for
    what was removed or kept."""
    if not cfg.worktree.dispose_finished:
        return []
    now = time.time() if now is None else now
    if callers is None:  # a direct caller: the process stands where its shell does
        callers = ()
    try:
        callers = (*callers, Path.cwd())  # also this process's own directory
    except OSError:
        pass
    out: list[str] = []
    stamps: dict[str, str] | None = None
    for it in state.items.values():
        finished = it.removed or it.terminal
        if not finished or not it.worktree or it.adopted or it.lease:
            continue
        if it.state == DONE and not it.removed:
            stamp = it.completed_at
        else:
            stamps = _finish_stamps(log) if stamps is None else stamps
            stamp = stamps.get(it.id, "")
        finished_for = CK.age_s(stamp, now) if stamp else 0.0
        if finished_for < cfg.worktree.sweep_min_age_s:
            continue  # too fresh, or no finish time: the tree may be an agent's cwd
        disposed = dispose_finished(repo, cfg, log, it, callers=callers)
        why = disposed.reason
        if disposed.removed == "worktree":
            out.append(f"removed the finished worktree of {it.id}" + (f"; {why}" if why else ""))
        elif why:
            out.append(f"{it.id}: {why}")
    return out
