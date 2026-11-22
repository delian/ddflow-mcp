"""The `[freshness]` section: how stale a task's description may be at claim (RR-freshness).

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, knob


def _count(v: object) -> str:
    ok = isinstance(v, int) and not isinstance(v, bool) and v >= 0
    return "" if ok else "must be a whole number, 0 (off) or more"


@declare("freshness")
@dataclass
class FreshnessConfig:
    """A task describes the code as it was when it was written; work that landed since can make
    it wrong. At claim ddflow measures that drift."""

    warn_commits: int = knob(
        5,
        doc="How many commits that landed on the base since a task was filed or last reviewed may touch the task's files before `ddflow claim` says the task has DRIFTED (default 5; 0 never says). The claim answer then names the commits' count, the files, the decisions added or superseded that govern them, files that were renamed or deleted and finished items the description names; and tells you to settle the task before relying on it: edit the body (REVISED), abandon it (OBSOLETE), or record `ddflow update ITEM --add-tags fresh:<sha>` once you have read the new code and the description still holds (CONFIRMED). Reviewed means the NEWEST of: the filing, an edit of the body or globs (rewritten against that day's code) and a new `fresh:<sha>` tag.",
        check=_count,
    )
    block_commits: int = knob(
        0,
        doc="How many such commits make `ddflow claim` REFUSE the task until it is refreshed (default 0: never refuses, it only warns at `warn_commits`). A refusal names the same facts and the three ways to settle the task; forcing the claim goes past it, recorded. Set it above `warn_commits`.",
        check=_count,
    )
