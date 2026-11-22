"""The `[sync]` section: how a tree is told its base moved (DX-drift-notice).

Re-exported from `ddflow.config`, which assembles `Config` from every section. Later sync tasks
(the sync points at claim and merge) add their knobs here."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, knob


def _count(v: object) -> str:
    ok = isinstance(v, int) and not isinstance(v, bool) and v >= 0
    return "" if ok else "must be a whole number, 0 or more"


@declare("sync")
@dataclass
class SyncConfig:
    """Telling an agent that the branch its work merges into has moved."""

    notify: str = knob(
        "relevant",
        doc="Whether an agent is told that its base branch moved (default `relevant`): `off` says nothing; `relevant` says so when at least `relevant_commits` of the new commits touch the item's files, its pin files or the files its own diff changed, or when a rulebook changed on the base; `all` says so whenever the base gained a commit that touches code (not only `[worktree].behind_ignore_globs` paths). The line is `main moved: 14 commits, 3 touch your files (a.py, b.py +1); run ddflow sync`, shown on the heartbeat reply, `ddflow brief`, `gate status` and, through the prompt hook, in the agent's context, ONCE per change of the base's tip (never on every call). It informs; it never refuses (blocking is the claim and merge side).",
        choices=("off", "relevant", "all"),
        strictest=("off", "says nothing and writes nothing"),
    )
    relevant_commits: int = knob(
        1,
        doc="How many of the new base commits must touch the item's files before `notify = relevant` speaks (default 1). A higher number keeps a busy base from interrupting for a single touch; 0 speaks for any code change, like `all`.",
        check=_count,
    )
