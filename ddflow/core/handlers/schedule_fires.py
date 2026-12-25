"""The fold of the fire ledger: `schedule.fire.claimed` and `schedule.fire.finished` (SJ-tick).

`State.schedule_fires` keeps each job's last `FIRES_KEPT` fire records, which is what the tick's
dedupe, overlap, ttl and hourly-cap rules read (`core.schedule_fire`). The first claim of a key
wins; a second one (another clone merged the same occurrence) is counted on it, never replaces it.
Pure."""

from __future__ import annotations

from ..events import Event
from ..records import State
from ..schedule_fire import CLAIMED, FIRES_KEPT


def _entry(entries: list[dict], key: str) -> dict | None:
    return next((e for e in entries if e.get("key") == key), None)


def _trim(entries: list[dict]) -> None:
    del entries[:-FIRES_KEPT]


def h_fire_claimed(st: State, ev: Event) -> None:
    d = ev.data
    key = str(d.get("key", ""))
    entries = st.schedule_fires.setdefault(ev.subject, [])
    held = _entry(entries, key)
    if held is not None:
        held["claims"] = int(held.get("claims", 1)) + 1  # a double claim, visible
        return
    entries.append(
        {
            "key": key,
            "state": CLAIMED,
            "scheduled": str(d.get("scheduled", "")),
            "claimed_now": float(d.get("now", 0.0) or 0.0),
            "ttl_s": float(d.get("ttl_s", 0) or 0),
            "via": str(d.get("via", "")),
            "session": str(d.get("session", "")),
            "digest": str(d.get("digest", "")),
            "by": ev.agent,
            "at": ev.ts,
            "claims": 1,
        }
    )
    _trim(entries)


def h_fire_finished(st: State, ev: Event) -> None:
    d = ev.data
    key = str(d.get("key", ""))
    entries = st.schedule_fires.setdefault(ev.subject, [])
    entry = _entry(entries, key)
    if entry is None:  # a skip, or an outcome whose claim is in a shard not read yet
        entry = {"key": key, "by": ev.agent, "at": ev.ts, "claims": 0, "claimed_now": None}
        entries.append(entry)
        _trim(entries)
    entry.update(
        state=str(d.get("outcome", "")),
        reason=str(d.get("reason", "")),
        finished_now=float(d.get("now", 0.0) or 0.0),
        took_s=float(d.get("took_s", 0.0) or 0.0),
        finished_at=ev.ts,
        finished_via=str(d.get("via", "")),
    )


def h_schedule_seen(st: State, ev: Event) -> None:
    """`schedule.seen`: a tick saw a job that a file defines, with these triggers, for the first
    time. A second sighting (another clone's, merged) changes nothing."""
    d = ev.data
    due = d.get("due")
    st.schedule_seen.setdefault(ev.subject, {}).setdefault(
        str(d.get("digest", "")),
        {
            "now": float(d.get("now", 0.0) or 0.0),
            "at": ev.ts,
            "by": ev.agent,
            "due": dict(due) if isinstance(due, dict) else {},
        },
    )


SCHEDULE_FIRE_HANDLERS = {
    "schedule.seen": h_schedule_seen,
    "schedule.fire.claimed": h_fire_claimed,
    "schedule.fire.finished": h_fire_finished,
}
