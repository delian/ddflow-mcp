"""Replay assigned lane chains and their progress from the durable event stream."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from typing import Any

from ...core.events import Event
from .safe import safe

ASSIGNED = "lane.assigned"
ADVANCED = "lane.chain.advanced"
ENDED = "lane.chain.ended"
COMPLETED = "item.completed"
TERMINATED = frozenset(("task.removed", "item.abandoned"))
REOPENED = frozenset(("item.reopened", "item.reworked"))


@dataclass(frozen=True)
class Assignment:
    id: str
    controller: str
    handle: str
    chain: tuple[str, ...]
    assigned_at: str
    cursor: int = 0
    cause: str = ""

    @classmethod
    def from_event(cls, event: Event) -> Assignment | None:
        chain = event.data.get("chain")
        controller = event.data.get("controller")
        handle = event.data.get("handle", "")
        if (
            not isinstance(chain, list)
            or not chain
            or not all(isinstance(item, str) and item for item in chain)
            or not isinstance(controller, str)
            or not controller
            or not isinstance(handle, str)
        ):
            return None
        return cls(event.id, controller, handle, tuple(chain), event.ts)

    @property
    def next_item(self) -> str:
        return self.chain[self.cursor] if not self.cause and self.cursor < len(self.chain) else ""

    def past(self, completed: set[str], terminated: dict[str, str]) -> Assignment:
        cursor = self.cursor
        while cursor < len(self.chain) and self.chain[cursor] in completed:
            cursor += 1
        cause = terminated.get(self.chain[cursor], "") if cursor < len(self.chain) else ""
        return replace(self, cursor=cursor, cause=cause)

    def display(self) -> dict[str, Any]:
        return {
            "controller": safe(self.controller),
            "handle": safe(self.handle),
            "chain": list(self.chain),
            "cursor": self.cursor,
            "next_item": self.next_item,
        }


@dataclass
class ChainLedger:
    by_lane: dict[str, Assignment] = field(default_factory=dict)
    completed: set[str] = field(default_factory=set)
    terminated: dict[str, str] = field(default_factory=dict)
    _by_next: dict[str, set[str]] = field(default_factory=dict)

    def _set(self, lane: str, assignment: Assignment) -> None:
        before = self.by_lane.get(lane)
        if before is not None and before.next_item:
            waiting = self._by_next[before.next_item]
            waiting.discard(lane)
            if not waiting:
                del self._by_next[before.next_item]
        self.by_lane[lane] = assignment
        if assignment.next_item:
            self._by_next.setdefault(assignment.next_item, set()).add(lane)

    def terminal(self, kind: str, item: str) -> list[tuple[str, str, dict[str, Any]]]:
        """Apply a queue end and return any cursor audit records in lane order."""
        if kind == COMPLETED:
            self.completed.add(item)
            self.terminated.pop(item, None)
        elif kind in TERMINATED and item not in self.completed:
            self.terminated[item] = kind
        else:
            return []
        progress = []
        for lane in sorted(self._by_next.get(item, ())):
            before = self.by_lane[lane]
            after = before.past(self.completed, self.terminated)
            self._set(lane, after)
            payload = {"assignment": before.id, "item": item, "cursor": after.cursor}
            if after.cause:
                payload["cause"] = after.cause
            progress.append((ADVANCED if after.next_item else ENDED, lane, payload))
        return progress

    def reopen(self, item: str) -> None:
        """Make an earlier outstanding item current again in active assignments."""
        completed = item in self.completed
        self.completed.discard(item)
        self.terminated.pop(item, None)
        if not completed:
            return
        for lane, assignment in self.by_lane.items():
            if assignment.next_item and item in assignment.chain[: assignment.cursor]:
                self._set(lane, replace(assignment, cursor=assignment.chain.index(item)))

    def _progress(self, event: Event) -> None:
        current = self.by_lane.get(event.subject)
        cursor = event.data.get("cursor")
        cause = event.data.get("cause", "")
        if (
            current is None
            or current.id != event.data.get("assignment")
            or not current.next_item
            or current.next_item != event.data.get("item")
            or type(cursor) is not int
        ):
            return
        if _valid_progress(event.kind, current, cursor, cause):
            self._set(event.subject, replace(current, cursor=cursor, cause=cause))

    @classmethod
    def from_events(cls, events: Iterable[Event]) -> ChainLedger:
        ledger = cls()
        for event in events:
            ledger.observe(event)
        return ledger

    def observe(self, event: Event) -> None:
        if event.kind == ASSIGNED:
            if assignment := Assignment.from_event(event):
                self._set(event.subject, assignment.past(self.completed, self.terminated))
        elif event.kind == COMPLETED or event.kind in TERMINATED:
            self.terminal(event.kind, event.subject)
        elif event.kind in (ADVANCED, ENDED):
            self._progress(event)
        elif event.kind in REOPENED:
            self.reopen(event.subject)


def _valid_progress(kind: str, current: Assignment, cursor: int, cause: object) -> bool:
    if not isinstance(cause, str):
        return False
    if cause:
        return (
            kind == ENDED and cause in TERMINATED and current.cursor <= cursor < len(current.chain)
        )
    if not current.cursor < cursor <= len(current.chain):
        return False
    return (kind == ENDED) == (cursor == len(current.chain))
