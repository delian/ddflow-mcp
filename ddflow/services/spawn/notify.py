"""A spawned lane's end, delivered to the master that started it (P-spawn.notify).

The supervisor writes ONE ``lane.ended`` event per run; the change feed (``services.changefeed``)
reads it as a BINDING ``lane`` entry (verb ``finished``, ``failed`` or ``stalled`` by its end
class), and the doors that already deliver binding changes (the hook push, the MCP note, the
brief: ``services.hookdoors``) hand it to the lane's MASTER only, once (the reader's cursor),
fenced as data and bounded like every other change. Who the master is comes from the lane
registry (``services.lanes.registry``: the caller of ``spawn --run``), on this machine.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..lanes import registry as REG

EVENT = "lane.ended"
KIND = "lane"
#: End classes that mean the worker stopped making progress rather than failed outright.
STALLED = frozenset({"idle_timeout", "permission_stall", "quota_limit"})


def verb_of(klass: str) -> str:
    """``finished`` for a clean end, ``stalled`` for a stop on silence or a limit, else
    ``failed`` (the class itself is in the summary)."""
    if klass == "ok":
        return "finished"
    return "stalled" if klass in STALLED else "failed"


def summary_of(data: Mapping[str, Any]) -> str:
    """One line: the item, the end class and the exit meaning."""
    meaning = f", {data.get('exit_meaning')}" if data.get("exit_meaning") else ""
    return (
        f"item {data.get('item', '')}: {data.get('class') or 'unchecked'}{meaning}; "
        f"read it: ddflow spawn status {data.get('lane', '')} --result"
    )


def masters(repo: Path | str) -> dict[str, str]:
    """lane -> the agent that started it, from this machine's lane registry."""
    return {e.lane: e.master for e in REG.entries(repo) if e.master}


def is_masters(entry: Any, reader: str, lane_masters: Mapping[str, str]) -> bool:
    """Whether a ``lane`` change is the reader's to hear: it started that lane."""
    return bool(reader) and lane_masters.get(entry.id) == reader
