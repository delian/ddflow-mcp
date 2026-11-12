"""`ddflow identify` -- who this shell is, and which layer said so (read-only).

The MCP `ddflow_identify` DECLARES an identity for a connection; a shell has no connection
to declare it on, so here the name comes from `--agent`, `DDFLOW_AGENT`, config, an
identity a harness declared over MCP, or the working tree. This reports the winner.
"""

from __future__ import annotations

import sys

from ...api import identity as ID
from ..context import OK, Ctx
from ..registry import Command, Param
from ..render import emit_json

REFUSED = 3


def _declare_alias(a, c: Ctx) -> int:
    """`identify --alias NAME --item ID`: the lease's holder (or the operator) says NAME is the
    same agent as the holder, for as long as that lease lives (`services.identity_alias`)."""
    if not a.item:
        print("--alias needs --item: the lease whose holder the alias names", file=sys.stderr)
        return REFUSED
    ok, why = ID.declare_alias(
        c.repo,
        a.item,
        a.alias,
        by=c.identity.id,
        operator=not ID.agent_marker(c.requested_agent),
        grace_s=c.cfg.lease.grace_s,
    )
    if c.json:
        emit_json({"alias": a.alias, "item": a.item, "declared": ok, "reason": why})
        return OK if ok else REFUSED
    if not ok:
        print(f"refusing: {why}", file=sys.stderr)
        return REFUSED
    print(f"{a.alias!r} now acts as the holder of {a.item} until that lease ends")
    return OK


def cmd_identify(a, c: Ctx) -> int:
    if getattr(a, "alias", ""):
        return _declare_alias(a, c)
    who = c.identity
    if c.json:
        emit_json({"agent": who.id, "source": who.source})
        return OK
    print(f"identified as {who.id!r} ({who.source})")
    if who.source in ("derived",):
        print(
            "Not declared: every agent in this working tree derives this same name. If you are "
            "one of several here, pass `--agent NAME` or set DDFLOW_AGENT."
        )
    return OK


COMMAND = Command(
    path=("identify",),
    summary="who this shell is and which layer named it (declaring is `--agent` / DDFLOW_AGENT)",
    params=(
        Param(
            "alias",
            help="declare this name as an alias of the holder of --item's lease",
            default="",
        ),
        Param("item", help="with --alias: the item whose live lease carries the alias", default=""),
    ),
    handler=cmd_identify,
    via=("ddflow_identify",),
    flag_exempt={
        "--alias": "a shell-side declaration; the MCP connection declares its own name with ddflow_identify",
        "--item": "only meaningful with --alias",
    },
)
