"""``[submodules]``: what ddflow does about git submodules (CN-submodule-detect).

A submodule is a repository inside the repository. A lease whose globs reach across its
boundary is two repositories' files under one lease, and a fresh worktree holds each
submodule as an EMPTY directory, where every git command answers for the PARENT repository
without saying so. Both are refused by default (D-constellation); each is a knob.
"""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, knob

#: What a submodule finding does: stop the claim, say so and go on, or stay silent.
SUBMODULE_ACTIONS = ("refuse", "warn", "off")


@declare("submodules")
@dataclass
class SubmodulesConfig:
    """Submodule safety at claim time: the leases that cross a boundary and the worktrees
    whose submodules were never initialised."""

    cross_lease: str = knob(
        "refuse",
        doc="What a claim does when its globs reach into a git submodule AND beyond it (`**`, `vendor/**` over a submodule at `vendor/lib`, or one lease naming files on both sides). `refuse` (default, D-constellation) turns the claim away and names the next calls: narrow the globs, or split the item into paired items, one per repository. `warn` claims and says so in the answer. `off` checks nothing. A lease wholly inside ONE submodule crosses nothing and is only noted. A person's `--force`, and a holder re-claiming its own live lease, skip this check. Only the operator weakens it.",
        choices=SUBMODULE_ACTIONS,
        strictest=("refuse", "a lease over two repositories' files is turned away, never granted"),
        operator_only=True,
    )
    verify_tree: str = knob(
        "refuse",
        doc="What a claim does when the worktree it binds holds a submodule that is not initialised (an empty directory, or a `.git` pointer that is missing, dangling or answers for the parent repository). `refuse` (default) releases the claim and names the exact `git submodule update --init --recursive` to run, then `ddflow claim` again. `warn` claims and lists each problem. `off` checks nothing. `--force` does not skip it: a force cannot vouch for the tree. Only the operator weakens it.",
        choices=SUBMODULE_ACTIONS,
        strictest=(
            "refuse",
            "a tree that silently answers for the parent repository is never handed over",
        ),
        operator_only=True,
    )
