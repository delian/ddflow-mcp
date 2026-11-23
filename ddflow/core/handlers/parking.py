"""The fold of the park events: a lane that lost its lease with work attached.

`lane.parked` records WHY and WHAT would restore it, `lane.resumed` that its work was taken
up again and `lane.discarded` that a person gave it up. Whether a parked lane may be restored
now depends on other items and on a clock, so it is answered by `services.parking`, never by
the fold: replaying a log at any time yields the same rows. Pure.
"""

from __future__ import annotations

from typing import Any

from ..events import Event
from ..records import State

PARKED = "parked"
RESUMED = "resumed"
DISCARDED = "discarded"


def parked_of(st: State) -> dict[str, dict[str, Any]]:
    """The folded parks, item id -> the newest row. Created lazily on the state, like every
    derived fold that is not a declared field."""
    return st.__dict__.setdefault("parked", {})


def _s(v: Any) -> str:
    """A text field: an absent or null value is empty, never the word None."""
    return "" if v is None else str(v)


def _restore(raw: Any) -> dict[str, str]:
    d = raw if isinstance(raw, dict) else {}
    return {k: _s(d.get(k)) for k in ("kind", "target", "at")}


def h_parked(st: State, ev: Event) -> None:
    d = ev.data
    parked_of(st)[ev.subject] = {
        "item": ev.subject,
        "holder": _s(d.get("holder")),
        "branch": _s(d.get("branch")),
        "worktree": _s(d.get("worktree")),
        "reason": _s(d.get("reason")),
        "restore": _restore(d.get("restore")),
        "gates": [_s(g) for g in d.get("gates") or []],
        "commits": [_s(c) for c in d.get("commits") or []],
        "dirty": [_s(p) for p in d.get("dirty") or []],
        "cause": _s(d.get("cause")),
        "by": ev.agent,
        "at": ev.ts,
        "state": PARKED,
        "closed_by": "",
        "closed_at": "",
        "closed_why": "",
    }


def _close(state: str):
    def handler(st: State, ev: Event) -> None:
        row = parked_of(st).get(ev.subject)
        if row is None or row["state"] != PARKED:
            return  # nothing is parked here: a late or replayed close changes nothing
        row.update(
            state=state,
            closed_by=_s(ev.data.get("by") or ev.agent),
            closed_at=ev.ts,
            closed_why=_s(ev.data.get("reason")),
        )

    return handler


PARKING_HANDLERS = {
    "lane.parked": h_parked,
    "lane.resumed": _close(RESUMED),
    "lane.discarded": _close(DISCARDED),
}
