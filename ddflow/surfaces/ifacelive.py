"""What the code on disk means to the client of a running server (SU-upgrade-class).

`view(repo)` gives `api.upgrade` the comparison it may not make itself (the tool lists and
`ifacedigest` are surfaces). It takes the list a client was last given (`mcpshim.held`), builds the
one this code gives the same client with the same settings, and puts both and the client's
capability to `ifacedigest.classify`. Reads only.

The capability is judged now, not when the list was kept: a runtime observation counts before the
client table (`clients.capability`). A client of the 2026-07-28 protocol is told exactly while it is
subscribed, so there the subscription decides alone. A client that ddflow does not tell of changes
([mcp].announce_list_changed off) lists nothing again, whatever it could do.
Prompts are not compared. The agent type, for a budget per type, is told by the client's name alone:
the environment that may tell a server more is not kept.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..api import surf_mcp
from ..config import Config
from ..mcpshim import clients as C
from ..mcpshim import clientstore as CS
from ..mcpshim.announce import Observations
from . import ifacedigest as D
from .mcp import Server
from .tools import profiles as P
from .tools import tiers as T

#: The rungs of `ifacedigest.classify` that are soft and need words of their own.
UNCHANGED, TOLD, PENDING = 1, 2, 3
#: Changes named in a reason; the rest is a count.
SHOWN = 3


def tools(repo: Path, held: dict[str, Any]) -> list[dict[str, Any]]:
    """The tool list this code gives the client that got `held`."""
    cfg, client = Config.load(repo, env=held["env"]), held["client"]
    budget, limits = surf_mcp.profile_inputs(repo, client, held["env"])
    server = Server(repo)
    server.tier = P.settle(T.tier_of(cfg), client.get("name", ""), budget=budget, limits=limits)
    server.protocol = held["protocol"] or server.protocol
    server.rare = T.rare_of(cfg)
    server.output_schemas = cfg.mcp.output_schemas == "on"
    return server._m_tools_list({"id": 0}, held["modern"])["result"]["tools"]


def _capability(repo: Path, cfg: Config, held: dict[str, Any]) -> str:
    if not held["announce"]:
        return D.IGNORES
    if held["modern"]:  # it is sent nothing that it did not subscribe to on this connection
        return D.HONOURS if held["listening"] else D.IGNORES
    rows, days = cfg.mcp.observe_cache_rows, cfg.mcp.observe_cache_days
    store = CS.FileStore(CS.path(repo), max_age_days=days) if rows > 0 else None
    return C.capability(held["client"], observed=Observations(store).state(held["client"]))


def _named(changes: tuple[str, ...]) -> str:
    more = f", +{len(changes) - SHOWN} more" if len(changes) > SHOWN else ""
    return ", ".join(changes[:SHOWN]) + more


def _why(v: D.Verdict, held: dict[str, Any], able: str) -> str:
    """One clause for a person. The client is "its client": the report names it."""
    if v.rung == UNCHANGED:
        return "its client's tools are unchanged"
    if v.rung == TOLD:
        return f"its client is told and lists its tools again ({_named(v.reasons[1:])})"
    if v.rung == PENDING:
        new = sum(p.startswith("tool ") and ":" not in p for p in v.pending)
        return f"{new} new and {len(v.pending) - new} extended tool(s) appear after its agent is restarted"
    how = {
        D.HONOURS: "lists its tools again but keeps the old form of a changed one",
        D.IGNORES: "does not list its tools again",
        D.UNKNOWN: "may not list its tools again (nothing is known of it)",
    }[able]
    if not held["announce"]:
        how = "is not told of changes ([mcp].announce_list_changed is off)"
    elif held["modern"] and able == D.IGNORES:
        how = "did not subscribe to changes, so it is not told"
    return f"its client {how}: {_named(v.reasons[1:])}"


def view(repo: Path) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """The comparison for `api.upgrade(client_view=...)`: a kept list -> {kind, rung, why}."""
    cfg = Config.load(repo)
    made: dict[str, list[dict[str, Any]]] = {}

    def now(held: dict[str, Any]) -> list[dict[str, Any]]:
        key = repr((held["client"], sorted(held["env"].items()), held["modern"], held["protocol"]))
        if key not in made:  # many servers have the same client and settings
            made[key] = tools(repo, held)
        return made[key]

    def judge(held: dict[str, Any]) -> dict[str, Any]:
        able = _capability(repo, cfg, held)
        row = C.lookup(held["client"])
        v = D.classify(
            D.snapshot(tools=held["tools"]),
            D.snapshot(tools=now(held)),
            able,
            adopts_schema=row is None or row.adopts_schema,
        )
        return {"kind": v.kind, "rung": v.rung, "why": _why(v, held, able)}

    return judge
