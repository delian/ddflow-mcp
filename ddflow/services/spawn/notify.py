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
#: Ends that are neither a success nor a failure: a restartable stop, or an end nobody could read.
INTERRUPTED = frozenset({"transient", "operator_stopped"})
UNKNOWN = frozenset({"", "unchecked"})


def verb_of(klass: str) -> str:
    """``finished`` (ok), ``stalled`` (silence or a limit), ``interrupted`` (transient or an
    operator's stop: restartable), ``ended`` (no readable class: nothing is claimed), else
    ``failed``; the class itself is in the summary."""
    klass = klass or ""
    if klass == "ok":
        return "finished"
    if klass in STALLED:
        return "stalled"
    if klass in INTERRUPTED:
        return "interrupted"
    return "ended" if klass in UNKNOWN else "failed"


def summary_of(data: Mapping[str, Any]) -> str:
    """One line: the item, the end class and the exit meaning."""
    meaning = f", {data.get('exit_meaning')}" if data.get("exit_meaning") else ""
    return (
        f"item {data.get('item', '')}: {data.get('class') or 'unchecked'}{meaning}; "
        f"read it: ddflow spawn status {data.get('lane', '')} --result"
    )


class MasterUnavailable(RuntimeError):
    """An existing lane registry entry cannot be read, so its master is unresolved."""

    def __init__(self, lane: str) -> None:
        super().__init__(
            f"lane {lane}: registry entry exists but is unreadable; restore a valid lane registry "
            "entry and retry before acknowledging lane events"
        )


class Masters:
    """lane -> the master its registry entry names, read per lane (one small file each, no
    listing cap) and remembered for the call. An unreadable entry is not an absent one: its lookup
    returns None and is retried rather than cached."""

    def __init__(self, repo: Path | str) -> None:
        self._repo, self._seen = repo, {}

    def of(self, lane: str) -> str | None:
        if lane not in self._seen:
            if not REG.valid_name(lane):
                self._seen[lane] = ""
                return ""
            e = REG.read(self._repo, lane)
            if e is not None:
                self._seen[lane] = e.master
            else:
                try:
                    REG.path(self._repo, lane).stat()
                except FileNotFoundError:
                    self._seen[lane] = ""
                except OSError:
                    return None
                else:
                    return None
        return self._seen[lane]


def masters(repo: Path | str) -> Masters:
    """The master lookup for ``repo``'s lanes."""
    return Masters(repo)


def is_masters(entry: Any, reader: str, lanes: Masters | Mapping[str, str | None]) -> bool:
    """Whether a ``lane`` change is the reader's to hear: it started that lane. An unresolved
    registry entry blocks the change-door operation rather than acknowledging the end as nobody's."""
    who = lanes.of(entry.id) if isinstance(lanes, Masters) else lanes.get(entry.id, "")
    if who is None:
        raise MasterUnavailable(entry.id)
    return bool(reader) and who == reader
