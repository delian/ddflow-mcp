"""Branches of leased items that exist only on this machine (B189).

The event log is committed, so a fresh clone continues the queue; an item's CODE lives on its
`ddflow/<id>` branch, and until that branch is pushed a fresh clone has the lease but not the
work. `block` names each leased item whose branch holds commits no remote has, so the brief can
say so. Silent when the project has no remote (nothing to push to) and for a branch with no
commit of its own."""

from __future__ import annotations

from pathlib import Path

from ..adapters.clock import DEFAULT as CLOCK
from ..core import flow as FL
from ..infra import worktree as W


def _remotes(repo: Path) -> list[str]:
    r = W.git(repo, "remote")
    return [ln.strip() for ln in r.out.splitlines() if ln.strip()] if r.ok else []


def _unshared_commits(repo: Path, branch: str, base: str) -> int:
    """Commits of ``branch`` that no remote-tracking ref and not ``base`` reaches: the item's own
    work a clone could not get. Asked as `branch --not --remotes base`, so a commit already on
    any remote branch (the branch's own, or the default branch after a merge) is not counted,
    nor is the base's own unpushed history. An unresolvable base is not listed ("none"), so the
    default branch stands in for it."""
    if not W.git(repo, "rev-parse", "--verify", "--quiet", f"{base}^{{commit}}").ok:
        base = W.default_branch(repo)
    r = W.git(repo, "rev-list", "--count", branch, "--not", "--remotes", base, "--")
    return int(r.out.strip()) if r.ok and r.out.strip().isdigit() else 0


def unpushed(repo: Path, st, cfg) -> list[tuple[str, str, int]]:
    """(item, branch, commits) for every live-leased item whose branch is not on any remote."""
    remotes = _remotes(repo)
    if not remotes:
        return []
    found = []
    for iid in sorted(st.active_leases(CLOCK.wall(), cfg.lease.grace_s)):
        it = st.items.get(iid)
        if it is None or it.removed:
            continue
        branch = FL.branch_name(it, cfg)
        if not W.branch_exists(repo, branch):
            continue
        own = _unshared_commits(repo, branch, it.base or cfg.worktree.base_ref)
        if own:
            found.append((iid, branch, own))
    return found


def block(repo: Path, st, cfg) -> str:
    """The brief's "Unpushed work" section, "" when nothing is at risk."""
    rows = unpushed(repo, st, cfg)
    if not rows:
        return ""
    lines = [
        f"- {iid}: `{branch}` has {n} commit(s) no remote holds; a fresh clone would have the "
        f"lease but not this work (the operator pushes it)"
        for iid, branch, n in rows
    ]
    return "\n\n## Unpushed work\n\n" + "\n".join(lines) + "\n"
