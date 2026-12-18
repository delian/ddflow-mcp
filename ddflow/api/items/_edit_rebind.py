"""`update --worktree`: rebind an item, and the caller's live lease on it, to another tree."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ...adapters.clock import DEFAULT as CLOCK
from ...core import outcome as O
from ...infra import worktree as W
from ...services import leases as L
from ...services.asked import Asked, ask
from ..lifecycle.claim import _worktree_held_by
from ._edit_landing import _base_of


def _tree_at(repo: Path, where: Path) -> tuple[Any, bool, str]:
    """(the linked worktree at ``where`` or None, is it of this repository, its stored path)."""
    here = W.current(where) if where.is_dir() else None
    try:
        same = here is not None and W.repo_root(where) == W.repo_root(repo)
    except W.GitError:
        same = False
    return here, same, W.store_path(repo, here.path) if same else ""


def _named(repo: Path, path: str) -> Path:
    """The tree ``--worktree`` names: a relative path is read from the repository."""
    where = Path(path).expanduser()
    return where if where.is_absolute() else repo / where


def _ask_rebind(repo: Path, log, cfg, st, it, path: str, asked: Asked) -> None:
    """Every git answer a rebind of ``it`` to ``path`` can need, whatever refuses it now:
    a live lease that refuses here may have lapsed by the decision under the lock, and no
    event says so."""
    _rebind_target(repo, cfg, st, it, path, log.agent_id, asked)
    here, same_repo, _ = asked.get(("tree", _named(repo, path)), (None, False, ""))
    if here is not None and same_repo:
        L._clone_field(log, log.agent_id)  # the rebind's claim names the clone
        _fork_of(log, cfg, it, here.branch, asked)


def _rebind_target(repo: Path, cfg, st, it, path: str, me: str, asked: Asked):
    """(stored path, branch) to rebind ``it`` to, or the refusal.

    The way out of a WRONG binding (Bec8d5228c9): an item adopted into somebody else's
    tree re-bound to it on every claim, and `merge` landed that tree's empty branch.
    Refused for anything that is not a linked worktree of this repository with a branch
    checked out, for a tree another open item is bound to (two items in one tree cannot
    be merged or recovered apart), and for an item whose LIVE lease another agent holds
    -- moving someone's work out from under them is theirs to do.
    """

    if not path.strip():
        # Not "here": an empty `$WT` would otherwise rebind to wherever the shell is.
        return O.refused("item.updated", "--worktree is empty: name the tree.", id=it.id)
    where = _named(repo, path)
    here, same_repo, stored = ask(asked, ("tree", where), lambda: _tree_at(repo, where))
    if here is None or not same_repo:  # `W.current` is None for a detached HEAD too
        return O.refused(
            "item.updated",
            f"{path} is not a linked worktree of this repository on a branch (the primary "
            f"checkout is nobody's tree in particular). Name the worktree {it.id}'s work "
            f"is in, with its branch checked out.",
            id=it.id,
        )
    # What "is that tree let go" is judged from: the other items bound to it, and git.
    bound = tuple(
        (o.id, o.removed, o.state, o.lease is None, o.merged_sha, o.branch)
        for o in st.items.values()
        if o.id != it.id and (o.worktree or "") == stored
    )
    held = ask(
        asked, ("held", stored, bound), lambda: _worktree_held_by(st, stored, it.id, repo, cfg)
    )
    if held:
        return O.refused(
            "item.updated",
            f"{here.path} is bound to {held}, which is still open. Two items sharing one "
            f"tree cannot be merged or recovered separately.",
            id=it.id,
            conflicts_with=held,
        )
    lease = it.lease
    live = lease is not None and lease.live(CLOCK.wall(), cfg.lease.grace_s)
    if live and lease.holder != me:
        return O.refused(
            "item.updated",
            f"{it.id} is held by {lease.holder}; only the holder rebinds its tree.",
            id=it.id,
            holder=lease.holder,
        )
    return stored, here.branch


def _fork_of(log, cfg, it, branch: str, asked: Asked):
    """git's answer for where ``branch`` forked from the item's base."""
    base = _base_of(log.root, cfg, it, asked)
    return ask(asked, ("fork", base, branch), lambda: W.git(log.root, "merge-base", base, branch))


def _rebind(log, cfg, it, stored: str, branch: str, asked: Asked) -> dict[str, str]:
    """Bind ``it`` -- and the caller's live lease on it -- to ``stored`` on ``branch``.

    Called under the log lock with ``it`` folded inside it, after `_rebind_target`
    refused any live lease held by someone else: a live lease here is the caller's, and
    `L.acquire` (which returns a Lease or raises) takes its renew-in-place path, which
    neither checks nor refuses anything -- so after the field edit, nothing here can
    fail half-way. Recorded as `worktree.adopted`, as a claim that adopts a tree is:
    ddflow did not make it, so `merge` never removes it.
    """

    lease = it.lease
    if lease is not None and lease.live(CLOCK.wall(), cfg.lease.grace_s):
        L.acquire(log, cfg, it.id, worktree=stored, branch=branch, force=True)
    # The fork the rebound branch left its base at: what git says they last shared, when it
    # answers. Without it a landing from the rebound tree has no fork to reconcile against and
    # fails closed as `unknown` even when nothing overlapped.
    fork = _fork_of(log, cfg, it, branch, asked)
    log.append(
        "worktree.adopted",
        it.id,
        {
            "path": stored,
            "branch": branch,
            "base": "",
            "base_sha": fork.out.strip() if fork.ok else "",
        },
    )
    return {"worktree": stored, "branch": branch}
