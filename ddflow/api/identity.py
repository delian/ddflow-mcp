"""The identity answer the surfaces ask for (D-unify: surfaces reach services through api).

`resolve` is :func:`ddflow.services.identity.resolve`; `bind` records the answer on the
config. `resolve_actor` and `require` are the role and capability answer
(:mod:`ddflow.services.actors`). The CLI's `Ctx` asks here instead of importing the service.
"""

from __future__ import annotations

from ..services.actors import Actor, require, resolve_actor
from ..services.identity import (
    ENDS_A_HOLD,
    AgentId,
    agent_marker,
    allow_tree_identity,
    bind,
    note_approval_route,
    reads_the_log,
    resolve,
    token_presented,
    tree_identity,
    via_mcp,
)
from ..services.identity_alias import declare as declare_alias

__all__ = [
    "ENDS_A_HOLD",
    "Actor",
    "AgentId",
    "agent_marker",
    "allow_tree_identity",
    "bind",
    "declare_alias",
    "note_approval_route",
    "reads_the_log",
    "require",
    "resolve",
    "resolve_actor",
    "token_presented",
    "tree_identity",
    "via_mcp",
]
