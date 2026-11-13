"""The phase-close automation check (CO-phase-close): the numbered list of what still
blocks closing a WORKED phase (not the imported door `services.phase_close` already holds).

Closing a phase this project worked needs a fact a coordinator otherwise retypes by hand,
so the close records it instead: a task's recorded merge sha is an ancestor of the base, or
a landing equivalent is recorded (`landed_before`/`landed_after`) -- a phase cannot close
over work that only ever lived on a dead branch. The consumer refuses with this list, or
writes one `phase.completed` event carrying the summary; `--dry-run` prints the summary
without writing.
"""

from __future__ import annotations

from typing import Any

from ..adapters import git as GIT
from ..core.records.items import Item


def raw_sha(t: Item) -> str:
    return t.merged_sha or t.merged_head or ""


def non_ancestor(repo, t: Item, base: str) -> str:
    """Why task ``t``'s landing is not reflected in ``base`` ("" when it is): its recorded
    merge sha is an ancestor of ``base``, or a landing equivalent is recorded. A DONE task
    with neither a merge sha nor an equivalent is not verified, and is named too."""
    sha = raw_sha(t)
    if t.state == "abandoned":
        return ""
    if not sha and not (t.landed_before or t.landed_after):
        return f"{t.id}: no recorded landing (no merge sha, no `--landed` equivalent)"
    if GIT.is_ancestor(repo, sha, base) or (t.landed_before or t.landed_after):
        return ""
    return (
        f"{t.id}: merge {sha[:9]} is not an ancestor of {base} and no landing equivalent "
        f"is recorded (`ddflow update {t.id} --landed`)"
    )


def check(repo, tasks: list[Item], base: str) -> list[str]:
    """The numbered list of what blocks closing the phase; ``[]`` means it can close."""
    return [non_ancestor(repo, t, base) for t in tasks if non_ancestor(repo, t, base)]


def summary(tasks: list[Item]) -> dict[str, Any]:
    """What the close records: the evidence summary a reader (and `ddflow verify`) is told.

    ``forced`` names the tasks completed with a forced override, so the close records the
    accepted-partial/forced evidence instead of silently treating it as a clean pass."""
    done = [t for t in tasks if t.state == "done"]
    forced = [t.id for t in done if "FORCED" in (t.completion_evidence or "")]
    return {
        "tasks": len(tasks),
        "done": len(done),
        "abandoned": len(tasks) - len(done),
        "forced": forced,
    }
