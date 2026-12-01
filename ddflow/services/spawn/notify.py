"""A spawned lane's end, delivered to the master that started it (P-spawn.notify).

The supervisor writes ONE ``lane.ended`` event per run; the change feed (``services.changefeed``)
reads it as a BINDING ``lane`` entry (verb ``finished``, ``failed`` or ``stalled`` by its end
class), and the doors that already deliver binding changes (the hook push, the MCP note, the
brief: ``services.hookdoors``) hand it to the lane's MASTER only, once (the reader's cursor),
fenced as data and bounded like every other change. Who the master is comes from the lane
registry (``services.lanes.registry``: the caller of ``spawn --run``), on this machine.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...core.clock import epoch
from ...core.events import Event
from .. import lane_directive as LD
from ..lanes import registry as REG

EVENT = "lane.ended"
KIND = "lane"
#: End classes that mean the worker stopped making progress rather than failed outright.
STALLED = frozenset({"idle_timeout", "permission_stall", "quota_limit"})
#: Ends that are neither a success nor a failure: a restartable stop, or an end nobody could read.
INTERRUPTED = frozenset({"transient", "operator_stopped"})
UNKNOWN = frozenset({"", "unchecked"})

_MILESTONES = {
    "item.started": "started",
    "item.blocked": "blocked",
    "item.paused": "paused",
    "worktree.merged": "merged",
    "item.completed": "completed",
    "ask.requested": "awaits approval",
    "session.ended": "ended",
}


@dataclass(frozen=True)
class Route:
    lane: str
    master: str
    first_item: str
    launch: str
    native: bool = False
    started_at: float = 0.0


@dataclass(frozen=True)
class Milestone:
    event: Event
    lane: str
    verb: str
    summary: str
    by: str


def _native_route(event: Event) -> Route | None:
    data = event.data
    if event.kind != "session.note" or data.get("source") != LD.DIRECTIVE:
        return None
    if not (data.get("launch") and data.get("agent_id") and data.get("item") and event.agent):
        return None
    target = LD.TARGET.match(str(data.get("text", "")))
    if target is None or target[1] == event.agent:
        return None
    return Route(target[1], event.agent, str(data["item"]), event.id, native=True)


def _milestone(event: Event, route: Route) -> Milestone:
    if event.kind == "session.note":
        return Milestone(event, route.lane, "started", f"item {route.first_item}", route.lane)
    verb = _MILESTONES[event.kind]
    summary = f"item {event.subject}"
    if event.kind == "item.started" and event.subject != route.first_item:
        verb = "handed off"
    elif event.kind == "worktree.merged" and (sha := event.data.get("sha")):
        summary += f" at {str(sha)[:12]}"
    elif event.kind == "ask.requested":
        ask = event.data.get("id") or event.subject
        if event.data.get("type") == "question":
            verb = "awaits decision"
        summary = f"operator decision {ask}. Read `ddflow approvals show {ask}`"
    elif event.kind in ("item.blocked", "item.paused"):
        summary += f". Read `ddflow show {event.subject}`"
    elif event.kind == "session.ended":
        summary = "worker session ended. Check the item separately with `ddflow show`"
    return Milestone(event, route.lane, verb, summary, event.agent)


def _routed(
    events: Sequence[Event], supervised: dict[str, Route], actors: set[str]
) -> Iterator[tuple[Event, Route]]:
    native: dict[str, Route] = {}
    for event in events:
        if launch := _native_route(event):
            if (
                launch.lane in actors
                and launch.lane not in supervised
                and launch.lane not in native
            ):
                native[launch.lane] = launch
                yield event, launch
            continue
        if event.kind not in _MILESTONES or event.agent not in actors:
            continue
        route = supervised.get(event.agent) or native.get(event.agent)
        if route is None or (route.started_at and epoch(event.ts) < route.started_at):
            continue
        if event.kind == "session.ended" and native.pop(event.agent, None) is None:
            continue  # only its supervisor observes the supervised lane exit
        yield event, route


def _belongs(event: Event, route: Route, reader: str) -> bool:
    if route.master != reader:
        return False
    if event.kind == "session.note":
        return True
    if event.agent == reader or (
        event.kind == "ask.requested" and event.data.get("bot_answerable") is True
    ):
        return False
    return not (route.native and event.kind == "item.started" and event.subject == route.first_item)


def milestones(repo: Path, events: Sequence[Event], reader: str, since: int) -> list[Milestone]:
    """Project existing lifecycle events for the controller, with one report per milestone.

    Native routes start with the controller's recorded launch directive. Supervised routes
    use the same registry as their terminal event. Older events establish the dedupe keys,
    so a renewed claim after the reader's cursor advances does not report a second start.
    """
    actors = {e.agent for e in events if e.kind in _MILESTONES and e.lamport > since}
    actors.update(launch.lane for e in events if e.lamport > since and (launch := _native_route(e)))
    if not actors:
        return []
    supervised = {
        entry.holder or entry.lane: Route(
            entry.lane, entry.master, entry.item, entry.lane, started_at=entry.started_at
        )
        for entry in REG.entries(repo)
    }
    seen: set[tuple[str, str, str, str]] = set()
    reports = []
    for event, route in _routed(events, supervised, actors):
        if not _belongs(event, route, reader):
            continue
        key = (route.lane, route.launch, event.kind, event.subject)
        if key not in seen and event.lamport > since:
            reports.append(_milestone(event, route))
        seen.add(key)
    return reports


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
            e, present = REG.read_checked(self._repo, lane)
            if e is not None:
                self._seen[lane] = e.master
            elif present:
                return None
            else:
                self._seen[lane] = ""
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
