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
REMOVED = "task.removed"
ABANDONED = "item.abandoned"
TERMINATED = frozenset((REMOVED, ABANDONED))
# `block --reopen` and re-claiming abandoned work also write non-terminal state directly.
REOPENED = frozenset(("item.reopened", "item.reworked", "item.blocked", "item.started"))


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
    removed: set[str] = field(default_factory=set)
    abandoned: set[str] = field(default_factory=set)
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

    def _past(self, assignment: Assignment) -> Assignment:
        cursor = assignment.cursor
        chain = assignment.chain
        while cursor < len(chain) and chain[cursor] in self.completed:
            cursor += 1
        cause = ""
        if cursor < len(chain):
            item = chain[cursor]
            if item in self.removed:
                cause = REMOVED
            elif item in self.abandoned:
                cause = ABANDONED
        return replace(assignment, cursor=cursor, cause=cause)

    def _rewound(self, item: str) -> dict[str, Assignment]:
        rewound = {}
        for lane, assignment in self.by_lane.items():
            if assignment.next_item and item in assignment.chain[: assignment.cursor]:
                rewound[lane] = replace(assignment, cursor=assignment.chain.index(item))
        return rewound

    def terminal(self, kind: str, item: str) -> list[tuple[str, str, dict[str, Any]]]:
        """Apply a queue end and return any cursor audit records in lane order."""
        rewound = {}
        if kind == COMPLETED:
            self.completed.add(item)
            self.abandoned.discard(item)
        elif kind == REMOVED:
            self.removed.add(item)
        elif kind == ABANDONED:
            if item in self.completed:
                self.completed.remove(item)
                rewound = self._rewound(item)
            self.abandoned.add(item)
        else:
            return []
        waiting = set(self._by_next.get(item, ()))
        waiting.update(rewound)
        progress = []
        for lane in sorted(waiting):
            before = rewound.get(lane, self.by_lane[lane])
            after = self._past(before)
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
        self.abandoned.discard(item)
        if not completed:
            return
        for lane, assignment in self._rewound(item).items():
            self._set(lane, self._past(assignment))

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
                self._set(event.subject, self._past(assignment))
        elif event.kind == "task.added":
            # A new definition clears removal while keeping the existing terminal state.
            self.removed.discard(event.subject)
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
