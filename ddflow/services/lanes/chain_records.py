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
REOPENED = frozenset(("item.reopened", "item.reworked"))


@dataclass(frozen=True)
class Assignment:
    id: str
    controller: str
    handle: str
    chain: tuple[str, ...]
    assigned_at: str
    cursor: int = 0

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
        return self.chain[self.cursor] if self.cursor < len(self.chain) else ""

    def past(self, completed: set[str]) -> Assignment:
        cursor = self.cursor
        while cursor < len(self.chain) and self.chain[cursor] in completed:
            cursor += 1
        return replace(self, cursor=cursor)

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

    def complete(self, item: str) -> list[tuple[str, str, dict[str, Any]]]:
        """Move current heads and return their audit records in deterministic lane order."""
        self.completed.add(item)
        progress = []
        for lane in sorted(self._by_next.get(item, ())):
            before = self.by_lane[lane]
            after = before.past(self.completed)
            self._set(lane, after)
            progress.append(
                (
                    ADVANCED if after.next_item else ENDED,
                    lane,
                    {"assignment": before.id, "item": item, "cursor": after.cursor},
                )
            )
        return progress

    def _progress(self, event: Event) -> None:
        current = self.by_lane.get(event.subject)
        cursor = event.data.get("cursor")
        if (
            current is None
            or current.id != event.data.get("assignment")
            or type(cursor) is not int
            or not current.cursor < cursor <= len(current.chain)
            or (event.kind == ENDED) != (cursor == len(current.chain))
        ):
            return
        self._set(event.subject, replace(current, cursor=cursor))

    @classmethod
    def from_events(cls, events: Iterable[Event]) -> ChainLedger:
        ledger = cls()
        for event in events:
            if event.kind == ASSIGNED:
                if assignment := Assignment.from_event(event):
                    ledger._set(event.subject, assignment.past(ledger.completed))
            elif event.kind == "item.completed":
                ledger.complete(event.subject)
            elif event.kind in (ADVANCED, ENDED):
                ledger._progress(event)
            elif event.kind in REOPENED:
                ledger.completed.discard(event.subject)
        return ledger
