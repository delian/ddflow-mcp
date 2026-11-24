"""The fold of `watch.observed` (P-schedule.watch): the last value each watch saw and how many reads in a
row could not be made. `State.watch_state` is derived from the log, so it replays and merges. Pure."""

from __future__ import annotations

from ..events import Event
from ..records import State


def h_watch_observed(st: State, ev: Event) -> None:
    d = ev.data
    row = st.watch_state.setdefault(
        ev.subject, {"value": None, "digest": "", "now": 0.0, "failures": 0, "reason": ""}
    )
    row["at"] = ev.ts
    if d.get("outcome") == "ok":
        row.update(
            value=str(d.get("value", "")),
            digest=str(d.get("digest", "")),
            now=float(d.get("now", 0.0) or 0.0),
            failures=0,
            reason="",
        )
    else:
        row["failures"] = int(row.get("failures", 0)) + 1
        row["reason"] = str(d.get("reason", ""))


WATCH_HANDLERS = {"watch.observed": h_watch_observed}
