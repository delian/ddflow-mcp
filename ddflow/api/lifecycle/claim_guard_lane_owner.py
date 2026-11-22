"""Claim guard: a control session replaced as a lane's owner may not claim as that lane (RS-owner-epoch)."""

from __future__ import annotations

from ...core import outcome as O
from ...services.claimguards import ClaimContext, register
from ...services.lanes import owner as OW


def _refuse_stale_owner(ctx: ClaimContext) -> O.Outcome | None:
    """The refusal when this session owned the lane at an older epoch (`[lane_owner] fence`)."""
    why = OW.fenced(ctx.events, ctx.cfg, ctx.me, OW.current_instance(ctx.cfg))
    if not why or not OW.fence_refuses(ctx.cfg):
        return None
    return O.refused("item.claimed", why, id=ctx.item)


register("lane_owner", _refuse_stale_owner, order=15)
