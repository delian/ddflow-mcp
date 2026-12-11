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


@dataclass(frozen=True)
class Milestone:
    event: Event
    lane: str
    verb: str
    summary: str
    by: str
    lamport: int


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


def _milestone(event: Event, route: Route, verb: str, mark: int) -> Milestone:
    if event.kind == "session.note":
        return Milestone(event, route.lane, verb, f"item {route.first_item}", route.lane, mark)
    summary = f"item {event.subject}"
    if event.kind == "worktree.merged" and (sha := event.data.get("sha")):
        summary += f" at {str(sha)[:12]}"
    elif event.kind == "ask.requested":
        ask = event.data.get("id") or event.subject
        summary = f"operator decision {ask}. Read `ddflow approvals show {ask}`"
        if event.data.get("type") == "question":
            verb = "awaits decision"
            summary += (
                f"; put it to the operator with `ddflow approvals ask {ask}`, then `ddflow "
                f"approvals attest {ask}`"
            )
    elif event.kind in ("item.blocked", "item.paused"):
        summary += f". Read `ddflow show {event.subject}`"
    elif event.kind == "session.ended":
        summary = "worker session ended. Check the item separately with `ddflow show`"
    return Milestone(event, route.lane, verb, summary, event.agent, mark)


def _supervised_routes(repo: Path, actors: set[str]) -> dict[str, Route]:
    routes = {}
    for actor in actors:
        entry, present = REG.read_checked(repo, actor)
        if entry is None:
            if present:
                raise MasterUnavailable(actor)
            continue
        if entry.holder in ("", actor):
            routes[actor] = Route(entry.lane, entry.master, entry.item, entry.lane)
    return routes


#: The master of a lane whose registry entry exists and cannot be read.
UNREADABLE = "?"


def masters_of(repo: Path, events: Sequence[Event], agents: set[str]) -> dict[str, str]:
    """agent -> the session that started it: its lane registry entry's master, else the sender of
    its newest launch directive. An agent nobody here started is absent; one whose entry cannot be
    read and who has no directive is `UNREADABLE`."""
    out = {
        route.lane: route.master
        for e in events
        if (route := _native_route(e)) is not None and route.lane in agents
    }
    for agent in agents:
        try:
            out.update({a: r.master for a, r in _supervised_routes(repo, {agent}).items()})
        except MasterUnavailable:
            out.setdefault(agent, UNREADABLE)  # a launch directive still names who started it
    return out


def _initial_item_event(event: Event, item: str) -> bool:
    if event.kind == "ask.requested":
        return event.data.get("subject") == item
    return event.kind in ("item.started", "item.blocked", "item.paused") and event.subject == item


def _early_events(pending: list[Event], first_item: str) -> list[Event]:
    """Replay from the worker's assigned item start through its first terminal event."""
    start = next(
        (i for i, e in enumerate(pending) if _initial_item_event(e, first_item)),
        len(pending),
    )
    if start == len(pending):
        terminal = next(
            (event for event in reversed(pending) if event.kind == "session.ended"), None
        )
        return [terminal] if terminal else []
    end = next(
        (i + 1 for i in range(start, len(pending)) if pending[i].kind == "session.ended"),
        len(pending),
    )
    return pending[start:end]


def _routed(
    events: Sequence[Event],
    supervised: dict[str, Route],
    launches: dict[str, Route],
    actors: set[str],
) -> Iterator[tuple[Event, Route, int]]:
    native: dict[str, Route] = {}
    staged = {route.lane: [] for route in launches.values()}
    for event in events:
        if launch := launches.get(event.id):
            if launch.lane in native:
                continue
            yield event, launch, event.lamport
            early = _early_events(staged.pop(launch.lane, []), launch.first_item)
            for previous in early:
                yield previous, launch, event.lamport
            if not early or early[-1].kind != "session.ended":
                native[launch.lane] = launch
            else:
                staged[launch.lane] = []
            continue
        if event.kind == EVENT:
            route = supervised.get(event.agent)
            if route and route.lane == event.data.get("lane"):
                yield event, route, event.lamport
            continue
        if event.kind not in _MILESTONES or event.agent not in actors:
            continue
        route = supervised.get(event.agent) or native.get(event.agent)
        if route is None:
            if event.agent in staged:
                staged[event.agent].append(event)
            continue
        if event.kind == "session.ended":
            if native.pop(event.agent, None) is None:
                continue  # the supervisor supplies the observed lane exit
            staged[event.agent] = []
        yield event, route, event.lamport


def _transition(event: Event, route: Route, active: dict[str, str]) -> str:
    """Suppress retries of the current claim, preserving new lifecycle occurrences."""
    if event.kind == "session.note":
        active[route.launch] = route.first_item
        return "started"
    if event.kind == EVENT:
        active.pop(route.launch, None)
        return ""  # the ordinary change feed reports this exit
    prior = active.get(route.launch)
    if event.kind == "item.started":
        active[route.launch] = event.subject
        if prior == event.subject:
            return ""
        return "started" if prior is None else "handed off"
    if event.kind in ("item.blocked", "item.paused", "item.completed") and prior == event.subject:
        active[route.launch] = ""
    return _MILESTONES[event.kind]


def milestones(repo: Path, events: Sequence[Event], reader: str, since: int) -> list[Milestone]:
    """Project Lamport-ordered lifecycle events for the controller's change cursor."""
    actors = {e.agent for e in events if e.kind in _MILESTONES and e.lamport > since}
    actors.update(launch.lane for e in events if e.lamport > since and (launch := _native_route(e)))
    if not actors:
        return []
    supervised = _supervised_routes(repo, actors)
    launches = {
        e.id: route
        for e in events
        if (route := _native_route(e)) and route.lane in actors and route.lane not in supervised
    }
    active: dict[str, str] = {}
    reports = []
    for event, route, mark in _routed(events, supervised, launches, actors):
        if route.master != reader:
            continue
        verb = _transition(event, route, active)
        if verb and mark > since and not _quiet_ask(event):
            reports.append(_milestone(event, route, verb, mark))
    return reports


def _quiet_ask(event: Event) -> bool:
    return event.kind == "ask.requested" and event.data.get("bot_answerable") is True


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
