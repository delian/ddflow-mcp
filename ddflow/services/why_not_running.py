"""Why an item is not running: one derived reason line with the events it comes from.

Folds nothing new and writes nothing: the answer is read from the folded state and the event
list the caller already holds (the log stays the truth; an old log without any one of these
events simply gets the next fallback). Pure: the caller passes ``now``.

The kinds, in the order they are judged for an item that is neither done nor removed:

* ``running``  a live lease holds it: no reason is needed, ``derive`` answers None.
* ``lapsed``   a lease is recorded but its holder went silent (or its expiry was recorded).
* ``landed``   its branch merged and `complete` is still owed.
* ``paused``   an agent stepped away (`pause`, `stop`): the pause note, then the release.
* ``blocked``  an `item.blocked` reason, or an unmet dependency / cycle the plan names.
* ``released`` the last lease was given back with no pause note.
* ``ready``    nothing holds it and nothing blocks it.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from ..config import Config
from ..core.events import Event
from ..core.records.gates import BLOCKED
from ..core.schedule import plan_blocker
from . import pause_note as PN

_SHA = 12


def _last(events: Sequence[Event], item: str, *kinds: str) -> Event | None:
    return next((e for e in reversed(events) if e.subject == item and e.kind in kinds), None)


def _at(ev: Event) -> str:
    return ev.ts[:16]


def _hit(kind: str, line: str, *evidence: str) -> dict[str, Any]:
    return {"kind": kind, "line": line, "evidence": [e for e in evidence if e]}


def _paused(it, events, item, listed: int) -> dict[str, Any]:
    pause = _last(events, item, "item.paused")
    line = PN.line(it.paused, listed=listed)
    gave_back = _last(events, item, "lease.released")
    if gave_back is not None and (pause is None or gave_back.lamport >= pause.lamport):
        line += "; lease released"
        line += f", tree kept at {it.worktree}" if it.worktree else ""
    return _hit("paused", line, pause.id if pause else "", gave_back.id if gave_back else "")


def _lapsed(it, events, item) -> dict[str, Any]:
    ev = _last(events, item, "lease.expired", "lease.acquired", "lease.renewed")
    who = it.lease.holder
    return _hit(
        "lapsed",
        f"lease of {who} lapsed: it went silent without a pause or release",
        ev.id if ev else "",
    )


def _released(events, item) -> dict[str, Any] | None:
    ev = _last(events, item, "lease.released")
    if ev is None:
        return None
    who = ev.data.get("by") or ev.data.get("holder") or ev.agent
    note = ev.data.get("note") or ev.data.get("reason") or ""
    return _hit(
        "released", f"released by {who} at {_at(ev)}" + (f": {note}" if note else ""), ev.id
    )


def _blocked(st, cfg, it, events, item, now) -> dict[str, Any] | None:
    if it.state == BLOCKED:
        ev = _last(events, item, "item.blocked")
        return _hit(
            "blocked", f"blocked: {it.blocked_reason or 'no reason recorded'}", ev.id if ev else ""
        )
    why = plan_blocker(st, cfg, it, now=now, live=st.active_leases(now, cfg.lease.grace_s))
    if why is None:
        return None
    return _hit("blocked", f"blocked by {why.detail}")


def derive(
    st, cfg: Config, events: Sequence[Event], item: str, *, now: float
) -> dict[str, Any] | None:
    """``{"kind", "line", "evidence"}`` for ``item``, None when it is running, finished, removed
    or unknown (there is nothing to explain)."""
    it = st.items.get(item)
    if it is None or it.removed or it.terminal:
        return None
    lease = it.lease
    if lease is not None and lease.live(now, cfg.lease.grace_s):
        return None
    if lease is not None:
        return _lapsed(it, events, item)
    if it.merged_sha:
        sha = it.merged_sha[:_SHA]
        ev = _last(events, item, "worktree.merged")
        return _hit(
            "landed",
            f"landed as {sha}; complete is owed: `ddflow complete {item}`",
            ev.id if ev else "",
        )
    if it.paused:
        return _paused(it, events, item, cfg.lease.pause_listed_files)
    return (
        _blocked(st, cfg, it, events, item, now)
        or _released(events, item)
        or _hit("ready", "open: nothing holds it and nothing blocks it")
    )
