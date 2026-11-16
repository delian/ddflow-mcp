"""Claim guard: task freshness (RR-freshness).

A seam registered now, active once RR-freshness lands: when commits since the item's
recorded base touch its globs beyond `[freshness].block_commits`, refuse the claim until a
refresh. Returns `None` until then.
"""

from __future__ import annotations

from ...services.claimguards import ClaimContext, register


def _refuse_freshness(ctx: ClaimContext) -> None:
    """RR-freshness: return an `O.Outcome` refusal for a drifted task, or `None` to pass."""
    return None


register("freshness", _refuse_freshness, order=60)
