"""What the client of this shim holds: the tool list it was last given (SU-upgrade-class).

`ddflow upgrade` says what a changed tool list means to the client of each running server. For that
it needs the list the client has, and after an upgrade the code that gave it is gone from disk. So
the shim keeps every full `tools/list` answer beside its record (`stale.hold`), with the client's
name and version, the settings its environment gives it, and whether the client is told of
a change. The connection's id says whose it is.

It is the list the client USES, not the last one sent: a client that keeps the old schema of a tool
it knows (`clients.Entry.adopts_schema`) has the entry it was first given, until it starts anew.
Whether a client of the 2026-07-28 protocol is told of a change depends on its subscription of the
moment, so that is noted when it changes (`listening`). Stdlib only; a failure to keep it is never the
client's problem: that server's tools are then said to be not compared.
"""

from __future__ import annotations

import threading
from typing import Any

from . import clients as C
from . import stale as ST
from .writing import write_json

#: The settings of the environment that the tool list depends on; no other is written down.
ENV = ("DDFLOW_MCP_", "DDFLOW_SESSION_CONTEXT_BUDGET")

#: One reader or writer of the kept list at a time. Not the output lock: that one is held while the
#: client does not read, and `listening` runs in the thread that reads the client. This one is held
#: for the file alone, and is taken after the output lock where both are.
_KEEPING = threading.Lock()


def send(shim: Any, msg: dict[str, Any]) -> None:
    """Write `msg` to the client, then note what it means to the list the client holds: under the
    output lock, so lists are kept in the order they were given."""
    with shim.out_lock:
        write_json(shim, msg)
        if isinstance(result := msg.get("result"), dict):
            with _KEEPING:
                _told(shim, result)


def _told(shim: Any, result: dict[str, Any]) -> None:
    if "protocolVersion" in result and "serverInfo" in result:  # `initialize`
        if (a := vars(shim).get("announcer")) is not None:
            a.offered = _offered(result)
        return ST.hold(shim.repo, None)  # a client that starts anew holds no list
    if "supportedVersions" in result:  # `server/discover`, the same for the 2026-07-28 protocol
        if (a := vars(shim).get("announcer")) is not None:
            a.offered = _offered(result)
        return
    if not isinstance(result.get("tools"), list):
        return
    if "nextCursor" in result:
        return ST.hold(shim.repo, None)  # a page: ddflow sends none, and a part would mislead
    a = vars(shim).get("announcer")  # there from the client's first message on
    if a is None:
        return ST.hold(shim.repo, None)
    info = {k: str(a.client_info().get(k, ""))[:80] for k in ("name", "version")}
    row, tools = C.lookup(info), result["tools"]
    if (
        row is not None
        and not row.adopts_schema
        and (before := ST.own_held(shim.repo, shim.connection))
    ):
        knew = {t["name"]: t for t in before["tools"]}
        tools = [knew.get(t.get("name"), t) for t in tools]
    ST.hold(
        shim.repo,
        {
            "connection": shim.connection,
            "client": info,
            "env": {k: v for k, v in (shim.env or {}).items() if k.startswith(ENV)},
            "modern": a.modern,
            "protocol": shim.protocol,  # what it negotiated: older ones get another list
            "announce": a.enabled,
            "listening": a.listening_tools(),
            "tools": tools,
        },
    )


def _offered(result: dict[str, Any]) -> bool | None:
    """Whether this `initialize` or `server/discover` answer says that changes of the tools are announced."""
    caps = result.get("capabilities")
    tools = caps.get("tools") if isinstance(caps, dict) else None
    said = tools.get("listChanged") if isinstance(tools, dict) else None
    return said if isinstance(said, bool) else None


def listening(shim: Any) -> None:
    """The client subscribed to changes of the tools, or ended that: note which."""
    with _KEEPING:  # a list given meanwhile is not to be lost
        on = vars(shim)["announcer"].listening_tools()
        if (data := ST.own_held(shim.repo, shim.connection)) and data["listening"] != on:
            ST.hold(shim.repo, {**data, "listening": on})
