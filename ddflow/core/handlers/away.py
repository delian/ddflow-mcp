"""The fold of the away-window events (AWY-window): which questions were said to open a window, and
when windows were ended. Pure bookkeeping: whether a record counts is asked of the operator's answer
at read time (`services/away/window`), never decided here."""

from __future__ import annotations

from typing import Any

from ..events import Event
from ..records import State

OPENED = "away.opened"
CLOSED = "away.closed"


def away_of(st: State) -> dict[str, list[dict[str, Any]]]:
    """``{"opened": [{"ask", "agent", "at"}], "closed": [{"by", "why", "at"}]}``, oldest first."""
    away = st.__dict__.setdefault("away", getattr(st, "away", {}))
    for kind in ("opened", "closed"):
        away.setdefault(kind, [])
    return away


def h_opened(st: State, ev: Event) -> None:
    away_of(st)["opened"].append(
        {"ask": str(ev.data.get("ask", "")), "agent": ev.agent, "at": ev.ts}
    )


def h_closed(st: State, ev: Event) -> None:
    away_of(st)["closed"].append({"by": ev.agent, "why": str(ev.data.get("why", "")), "at": ev.ts})


AWAY_HANDLERS = {OPENED: h_opened, CLOSED: h_closed}
