"""Which expired leases still have unmerged work on the files a caller is about to take.

Expiry frees a lease's FILES (`claim` of another item takes them) while the item itself stays
unclaimable, because a crashed agent's tree is recovered, not stolen. A branch that holds
unmerged commits to those files will conflict with whoever edits them next, and `wait --lease`
and `update --globs` handed them over without a word (B-expired-lease-glob-handover). This
names such branches; it decides nothing: the files stay free, the caller is told.

Bounded: at most `MAX_NAMED` leases are measured (one `rev-list --count` each), and only those
whose globs overlap the ones asked for.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ...adapters import git as G
from ...config import Config
from ...core.admission import conflicts, shared_globs
from ...core.model import DONE, State
from ...infra import worktree as W

#: Expired leases measured per call (the rest are counted in the advice, never silently dropped).
MAX_NAMED = 5


def expired_overlaps(
    repo: Path,
    cfg: Config,
    state: State,
    globs: list[str],
    *,
    me: str,
    now: float,
) -> list[dict[str, Any]]:
    """``[{"item", "holder", "branch", "unmerged", "globs"}]`` for each expired lease of another
    agent whose globs overlap ``globs`` and whose branch holds commits the base lacks.

    ``unmerged`` is the commit count, or -1 when git could not say (unknown is never empty).
    A lease with no branch (a claim without a worktree) has nothing to measure and is left out.
    """
    if not globs:
        return []
    shared = shared_globs(cfg)
    grace = cfg.lease.grace_s
    out: list[dict[str, Any]] = []
    for it in sorted(state.items.values(), key=lambda i: i.id):
        lz = it.lease
        if it.removed or lz is None or lz.holder == me or it.state == DONE or lz.live(now, grace):
            continue
        branch = lz.branch or it.branch
        pairs = conflicts(globs, lz.globs, shared)
        if not branch or not pairs:
            continue
        base = it.base or cfg.worktree.base_ref or W.default_branch(repo)
        ahead = G.commits_ahead(repo, base, branch)
        if ahead == 0:
            continue
        out.append(
            {
                "item": it.id,
                "holder": lz.holder,
                "branch": branch,
                "unmerged": ahead,
                "globs": list(dict.fromkeys(b for _a, b in pairs)),
            }
        )
        if len(out) >= MAX_NAMED:
            break
    return out


def advice(rows: list[dict[str, Any]]) -> str:
    """One sentence naming each expired branch and what to do about it; "" when none."""
    if not rows:
        return ""
    named = "; ".join(
        f"{r['item']} ({r['holder']}'s lease ran out; branch {r['branch']} holds "
        + (
            f"{r['unmerged']} unmerged commit(s)"
            if r["unmerged"] > 0
            else "unmerged work, unmeasured"
        )
        + f" touching {', '.join(r['globs'])})"
        for r in rows
    )
    return (
        f"Its files are free, but a branch still holds work on them: {named}. "
        f"`ddflow recover --item <item>` says what its tree holds; merge or salvage it before "
        f"editing the same files, or your edit will conflict with it."
    )
