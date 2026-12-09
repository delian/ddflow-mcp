"""Claim guard on a lane's owner: a control session replaced as a lane's owner may not claim as
that lane (RS-owner-epoch), and one may not take a name whose owner is another LIVE session
(CM-live-owner-claim-guard)."""

from __future__ import annotations

from ...core import outcome as O
from ...services.claimguards import ClaimContext, register
from ...services.lanes import owner as OW


def _refuse_stale_owner(ctx: ClaimContext) -> O.Outcome | None:
    """The refusal when this session owned the lane at an older epoch (`[lane_owner] fence`), or
    when another control session that is decidably alive owns it now. Neither is skipped for a
    re-claim or `--force`: the lane's name is what two sessions would share."""
    here = OW.current_instance(ctx.cfg)
    why = OW.fenced(ctx.events, ctx.cfg, ctx.me, here)
    if why and OW.fence_refuses(ctx.cfg):
        return O.refused("item.claimed", why, id=ctx.item)
    if live := OW.live_other_owner(ctx.events, ctx.cfg, ctx.me, here):
        return O.refused("item.claimed", live, id=ctx.item)
    return None


register("lane_owner", _refuse_stale_owner, order=90)
