"""Foreign ids of a lane: handles another system gave it (a control plane's agent id, a harness
session id, a terminal handle, a tmux target, a native session id).

A lane keeps ONE ddflow identity; a foreign id is a ``(backend, kind) -> value`` fact recorded on it
(CP-foreign-ids), never a second identity. The record is the ``lane.foreign_id`` event; the ledger
is a pure replay of the log. A value is data from another system: it is checked when written and
checked again when read, shown only through ``safe``, and never opened, run or used as a path.
Generic: ``backend`` and ``kind`` are plain tokens the owning backend chooses, not a closed list.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from ...core.events import Event
from .safe import VALUE_CAP, safe

KIND = "lane.foreign_id"
#: A backend or kind name: a short lowercase token (``paseo``, ``agent-id``, ``tmux.target``).
TOKEN = re.compile(r"[a-z0-9][a-z0-9._-]{0,39}")


@dataclass(frozen=True)
class ForeignId:
    backend: str
    kind: str
    value: str
    at: str = ""

    def display(self) -> dict[str, str]:
        return {"backend": self.backend, "kind": self.kind, "value": safe(self.value)}

    def label(self) -> str:
        return f"{self.backend}/{self.kind}={safe(self.value)}"


def problem(backend: object, kind: object, value: object) -> str:
    """Why this is not a foreign id ("" when it is): untrusted input, so strict and bounded."""
    for name, token in (("backend", backend), ("kind", kind)):
        if not isinstance(token, str) or not TOKEN.fullmatch(token):
            return f"give a {name} of 1 to 40 characters: a-z, 0-9, dot, dash, underscore"
    if not isinstance(value, str) or not value or len(value) > VALUE_CAP:
        return f"give a value of 1 to {VALUE_CAP} characters"
    if any(c.isspace() or not c.isprintable() for c in value) or safe(value) != value:
        return "give a one-line value without spaces, quotes, backticks, angle brackets or control characters"
    return ""


def from_event(event: Event) -> ForeignId | None:
    d = event.data
    backend, kind, value = d.get("backend"), d.get("kind"), d.get("value")
    if problem(backend, kind, value):
        return None
    return ForeignId(backend, kind, value, event.ts)  # type: ignore[arg-type]


def ledger(events: Iterable[Event], cap: int = 0) -> dict[str, tuple[ForeignId, ...]]:
    """Each lane's current foreign ids, oldest first: a later record of the same backend and kind
    replaces the earlier one. ``cap`` (0 = none) keeps the newest ``cap`` per lane."""
    by_lane: dict[str, dict[tuple[str, str], ForeignId]] = {}
    for event in events:
        if event.kind != KIND or not event.subject:
            continue
        fid = from_event(event)
        if fid is not None:
            rows = by_lane.setdefault(event.subject, {})
            rows.pop((fid.backend, fid.kind), None)  # re-recorded: it is the newest again
            rows[(fid.backend, fid.kind)] = fid
    out = {}
    for lane, rows in by_lane.items():
        ids = tuple(rows.values())
        out[lane] = ids[-cap:] if cap else ids
    return out


def payload(backend: str, kind: str, value: str) -> dict[str, Any]:
    return {"backend": backend, "kind": kind, "value": value}
