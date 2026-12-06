"""The claim's tree binding and rebind/resume helpers, extracted from `claim.py`.

`claim.py` keeps the door (`claim`, `_claim_once`, `_claim_by_approval`) and the lease
acquisition; the tree the claim binds an item to -- recorded, adopted or created fresh --
lives here, so `claim.py` stays small (Bcf17254965). `claim.py` imports `_bind_tree` and
`_apply_port` back; these names stay private, so the package's public surface is unchanged.
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from typing import Any, NamedTuple

from ...adapters.clock import DEFAULT as CLOCK
from ...core import outcome as O
from ...core.model import fold
from ...infra import fsio
from ...infra import worktree as W
from ...services import flow as FS
from ...services import leases as L
from ...services import ports as PT
from ...services.leaseclock import localize
from .claim_tree import _is_items_tree, _recorded_tree, _worktree_held_by


def _undo_claim(log, item: str, held_before: bool, note: str) -> None:
    """Take back what a refused claim acquired -- and ONLY that.

    A fresh claim that is refused releases its lease, or the refusal itself creates the
    stuck claim `recover` exists to clean up. But a caller that already held a live lease
    on the item got a renewal, not a new lease: releasing it would hand an item whose
    tree holds that caller's work to anyone who asks.
    """
    if not held_before:
        L.release(log, item, note=note)


class _Bound(NamedTuple):
    """What a claim bound for the item: the tree (None for none) and how it came to it."""

    wt: W.Worktree | None = None
    ours: bool = False  # a tree ddflow made (now or on an earlier claim), not one it adopted
    rebound: bool = False  # bound to the item's OWN recorded tree from an earlier claim
    was_adopted: bool = False


def _bind_tree(
    repo: Path, log, cfg, st, item: str, want, held_before: bool, called_from, no_worktree: bool
) -> _Bound | O.Outcome:
    """The tree this claim binds the item to, or the refusal that undid the claim."""
    if not cfg.worktree.enabled or no_worktree:
        return _Bound()
    held = st.items.get(item)
    # A removal of a tree this claim may bind runs without the log's lock (see
    # `worktree._reserve`): wait it out (bounded), then look again, so a tree is never bound
    # while it is being deleted. The item's own tree is protected once recorded on its lease;
    # a tree ADOPTED from the caller's directory is held for the whole adoption, because the
    # lease that protects it names no path until `_adopt` has attached it.
    try:
        if held is not None and held.worktree:
            # held through the rebind and its lease append, not only waited on
            with W.reserve(
                W.repo_root(repo), W.load_path(repo, held.worktree), cfg.worktree.removal_wait_s
            ):
                recorded = _recorded_tree(repo, held)
                if recorded is not None:
                    return _rebind(repo, log, cfg, st, item, want, recorded)
        recorded = None
        adopted = W.current(called_from or repo) if cfg.worktree.adopt_existing else None
        if adopted is not None:
            with W.reserve(W.repo_root(repo), adopted.path, cfg.worktree.removal_wait_s):
                if adopted.path.exists():
                    return _adopt(repo, log, cfg, st, item, want, held_before, adopted)
    except fsio.LockTimeout as exc:
        _undo_claim(log, item, held_before, "claim refused: tree removal still running")
        return O.nothing(
            "item.claimed", f"a tree is still being removed ({exc}); retry the claim", id=item
        )
    return _create_tree(repo, log, cfg, st, item, want, held_before)


def _rebind(repo: Path, log, cfg, st, item: str, want, recorded: Path) -> _Bound:
    # The item already has a tree, and it still exists: that tree -- and its branch,
    # with whatever unmerged work is on it -- is the item's, wherever the caller is
    # standing. Adopting the caller's tree instead made `merge` merge nothing.
    it = st.items[item]
    branch = it.branch
    stored = W.store_path(repo, recorded)
    wt = W.Worktree(item=item, path=recorded, branch=branch, base=it.base, created=False)
    L.acquire(log, cfg, item, worktree=stored, branch=branch, globs=want, force=True)
    return _Bound(wt, ours=not it.adopted, rebound=True, was_adopted=bool(it.adopted))


def _state_now(log):
    """The log folded NOW, as `claim` folds it (same clock localisation).

    `_adopt` runs under the tree's reservation and judges conflicts on this, never on the
    snapshot the claim folded before its lease: that one is older than a peer's adoption of
    the same tree (B1eb29ea912).
    """
    return localize(fold(log.read_all(), strict=False), log, CLOCK.wall())


def _adopt(
    repo: Path, log, cfg, st, item: str, want, held_before: bool, adopted
) -> _Bound | O.Outcome:
    stored = W.store_path(repo, adopted.path)
    held = _worktree_held_by(_state_now(log), stored, item, repo, cfg)
    if held:
        # RELEASE before refusing -- see the module docstring.
        _undo_claim(log, item, held_before, "claim refused: worktree conflict")
        return O.refused(
            "item.claimed",
            f"this worktree is already bound to {held}, which is still open. "
            f"Two items sharing one tree cannot be merged or recovered "
            f"separately. Finish it (`ddflow complete {held}`), claim without a tree "
            f"(`ddflow claim {item} --no-worktree`), or claim from the primary checkout "
            f"for a tree of its own (`cd {repo} && ddflow claim {item}`).",
            id=item,
            conflicts_with=held,
        )
    wt = W.Worktree(item=item, path=adopted.path, branch=adopted.branch, base="", created=False)
    log.append("worktree.adopted", item, {"path": stored, "branch": wt.branch, "base": ""})
    L.acquire(log, cfg, item, worktree=stored, branch=wt.branch, globs=want, force=True)
    return _Bound(wt)


def _create_tree(
    repo: Path, log, cfg, st, item: str, want, held_before: bool
) -> _Bound | O.Outcome:
    try:
        base, branch = ("", "")
        if item in st.items:
            # The branching model decides the fork point: gitflow's develop or
            # production, or a dependency's unmerged branch when stacking.
            base, branch = FS.fork_point(repo, cfg, st, st.items[item])
        # the reservation is held until the tree and its path-bearing lease are recorded
        with contextlib.ExitStack() as hold:
            wt = W.create(repo, cfg, item, base=base, branch=branch, hold=hold)
            if not wt.created:
                # `W.create` reuses whatever tree sits at the default path. One on
                # ANOTHER branch is not this item's: binding it recorded a branch
                # that is not checked out there, and `merge` merged the wrong work.
                if not _is_items_tree(repo, wt.path, wt.branch):
                    head = W.git(wt.path, "rev-parse", "--abbrev-ref", "HEAD")
                    there = head.out if head.ok else "something else"
                    there = "a detached HEAD" if there == "HEAD" else there
                    _undo_claim(log, item, held_before, "claim refused: worktree path occupied")
                    return O.refused(
                        "item.claimed",
                        f"{wt.path} already exists with {there} checked out, not {wt.branch}: it is not "
                        f"{item}'s tree. Inspect it first: `git -C {wt.path} status`. If it is yours to "
                        f"discard, `git worktree remove {wt.path}` then `ddflow claim {item}`; else claim from a tree of your own.",
                        id=item,
                        path=str(wt.path),
                    )
            stored = W.store_path(repo, wt.path)
            log.append(
                "worktree.created",
                item,
                {"path": stored, "branch": wt.branch, "base": wt.base, "base_sha": wt.base_sha},
            )
            L.acquire(log, cfg, item, worktree=stored, branch=wt.branch, globs=want, force=True)
            return _Bound(wt, ours=True)
    except W.TreeBusy as exc:  # could not run (exit 2), not a failure: the claim is undone
        _undo_claim(log, item, held_before, "claim refused: tree removal still running")
        return O.nothing("item.claimed", str(exc), id=item)
    except W.GitError as exc:
        return O.failed("item.claimed", f"lease held, but worktree creation failed: {exc}", id=item)


def _apply_port(repo: Path, cfg, log, st, item: str, target_item, wt, ours: bool) -> dict[str, Any]:
    """The port this claim applies (or tells the agent to), `{}` for an item that is none."""
    if not (
        target_item is not None
        and (target_item.port_from or target_item.promote_to)
        and not target_item.port
    ):
        return {}
    # Applied in a tree ddflow made -- also on a RE-claim, which is how a port claimed
    # with --force before its source landed gets applied once it has. In an adopted
    # tree, or with no tree, ddflow does not rewrite the agent's files: it says what
    # to do instead of staying silent about it being a port at all.
    return PT.apply(repo, cfg, log, st, item, wt.path) if ours else PT.manual(repo, cfg, st, item)
