"""What the client of this shim holds: the tool list it was last given (SU-upgrade-class).

`ddflow upgrade` says what a changed tool list means to the client of each running server. For that
it needs the list the client has, and after an upgrade the code that gave it is gone from disk. So
the shim keeps every full `tools/list` answer beside its record (`stale.hold`), with the client's
name and version, the `[mcp]` settings its environment gives it, and whether the client is told of
a change. The connection's id says whose it is. Stdlib only; a failure to keep it is never the
client's problem: that server's tools are then said to be not compared.
"""

from __future__ import annotations

from typing import Any

from . import announce as A
from . import stale as ST
from .writing import write_json

ENV = "DDFLOW_MCP_"


def send(shim: Any, msg: dict[str, Any]) -> None:
    """Write `msg` to the client, then note what it means to the list the client holds."""
    write_json(shim, msg)
    if isinstance(result := msg.get("result"), dict):
        _told(shim, result)


def _told(shim: Any, result: dict[str, Any]) -> None:
    if "protocolVersion" in result and "serverInfo" in result:
        return ST.hold(shim.repo, None)  # `initialize`: a client that starts anew holds no list
    if not isinstance(result.get("tools"), list):
        return
    if "nextCursor" in result:
        return ST.hold(shim.repo, None)  # a page: ddflow sends none, and a part would mislead
    a = A.of(shim)
    info = a.client_info()
    ST.hold(
        shim.repo,
        {
            "connection": shim.connection,
            "client": {k: str(info.get(k, ""))[:80] for k in ("name", "version")},
            "env": {k: v for k, v in (shim.env or {}).items() if k.startswith(ENV)},
            "modern": a.modern,
            "protocol": shim.protocol,  # what it negotiated: older ones get another list
            "announce": a.enabled,
            "tools": result["tools"],
        },
    )
