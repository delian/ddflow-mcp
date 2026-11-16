"""Claim guard: the claim sync point (DX-sync-points).

A seam registered now, active once DX-sync-points lands: the claim is the first sync point;
when `[sync].mode = "require"` and the drift is relevant, refuse until synced, else notify.
Returns `None` until then.
"""

from __future__ import annotations

from ...services.claimguards import ClaimContext, register


def _refuse_sync(ctx: ClaimContext) -> None:
    """DX-sync-points: return an `O.Outcome` refusal or a `Note`, or `None` to pass."""
    return None


register("sync", _refuse_sync, order=70)
