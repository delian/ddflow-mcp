"""Claim guard: an agent whose author model is unknown is refused (operator decision,
REV-unknown-author-fail-closed).

Review cannot tell the author's own model from an independent one without it, so the claim is
where it is asked for, with the way to give it. Exempt: a lane the launcher reserved or launched
(`launch` declares the lane's model right after the claim), a `user` or `worker` session
(`[controllers].role`), a re-claim, `--force`, and `[lease].claim_needs_author = false`.
"""

from __future__ import annotations

from ...core import outcome as O
from ...services.claimguards import ClaimContext, register
from ...services.continuation import lane_scope
from ...services.lanes import registry as REG
from .author import _author_model

_EXEMPT_ROLES = ("user", "worker")


def _is_lane(ctx: ClaimContext) -> bool:
    """Is ``ctx.me`` a lane the launcher reserved (registry entry) or launched (`lane.launched`)?"""
    return bool(REG.valid_name(ctx.me) and REG.read(ctx.repo, ctx.me)) or bool(
        lane_scope(ctx.events, ctx.me)[0]
    )


def _refuse_unknown_author(ctx: ClaimContext) -> O.Outcome | None:
    """The refusal naming how to declare an author, or None when the author is known or exempt."""
    cfg = ctx.cfg
    if ctx.skip or not cfg.lease.claim_needs_author or cfg.controllers.role in _EXEMPT_ROLES:
        return None
    model, _source = _author_model(ctx.st, ctx.me, "", cfg)
    if model or _is_lane(ctx):
        return None
    return O.refused(
        "item.claimed",
        f"the author model of {ctx.me} is unknown, so review could not tell its own model from "
        f"an independent one. Declare it once, under this identity: `ddflow session start "
        f"--model <your model id>` (MCP: ddflow_session action=start model=<id>; a bare family "
        f"name of [agent].families is enough when the id is not known to you), or set "
        f"`[agent].family` (DDFLOW_AGENT_FAMILY) for the harness. Then claim again. "
        f"`[lease].claim_needs_author = false` turns this check off.",
        id=ctx.item,
        alternatives=[],
    )


register("author", _refuse_unknown_author, order=35)
