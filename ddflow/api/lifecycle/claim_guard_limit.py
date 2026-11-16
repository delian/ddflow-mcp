"""Claim guard: the effective parallel-task limit (B-af-claim-limit).

A seam registered now, active once B-af-claim-limit lands: refuse the claim with exit 3 and
the remedy when the live leases reach the effective limit (`schedule.max_parallel_tasks`),
leaving `--force` by name to this guard's owner. Returns `None` until then.
"""

from __future__ import annotations

from ...services.claimguards import ClaimContext, register


def _refuse_limit(ctx: ClaimContext) -> None:
    """B-af-claim-limit: return an `O.Outcome` refusal naming the remedy, or `None` to pass."""
    return None


register("limit", _refuse_limit, order=40)
