"""Claim guard: task freshness (RR-freshness).

A task describes the code as it was. At claim, when commits that landed on the base since the
task was filed or last reviewed touch its files (or decisions governing them changed, its named
files moved, items it names finished), the claim says so: a NOTE from `[freshness].warn_commits`,
a REFUSAL from `[freshness].block_commits` (0: never). Forcing the claim, or re-claiming an item
you already hold, passes it. A git failure is no drift: the guard never blocks on not knowing.
"""

from __future__ import annotations

from ...core import outcome as O
from ...services import freshness as FR
from ...services.claimguards import ClaimContext, Note, register


def _events(ctx: ClaimContext):
    ev = ctx.events
    return ev.read_all() if hasattr(ev, "read_all") else ev


def _check_freshness(ctx: ClaimContext) -> O.Outcome | Note | None:
    """The refusal or note for a drifted task, or None; forcing the claim passes it."""
    if ctx.cfg is None:  # no config in the context: nothing to measure
        return None
    knobs = ctx.cfg.freshness
    if ctx.skip or not (knobs.warn_commits or knobs.block_commits):
        return None
    try:
        f = FR.measure(ctx.repo, ctx.st, _events(ctx), ctx.item, cfg=ctx.cfg)
    except (OSError, ValueError):
        return None
    if f is None:
        return None
    level, text = FR.text_of(f, warn=knobs.warn_commits, block=knobs.block_commits)
    data = {"touching": f.touching, "files": list(f.files), "decisions": list(f.decisions),
            "moved": [list(m) for m in f.moved], "finished": list(f.finished), "since": f.since}  # fmt: skip
    if level == "block":
        return O.refused(
            "item.claimed", f"refusing to claim {ctx.item}: {text}", id=ctx.item, drift=data
        )
    if level == "warn":
        return Note("freshness", text, data)
    return None


register("freshness", _check_freshness, order=60)
