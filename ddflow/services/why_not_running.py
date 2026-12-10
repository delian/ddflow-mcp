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
* ``stranded`` a lane's run ended (`lane.ended`, any class but ok) with it still open.
* ``released`` the last lease was given back with no pause note.
* ``ready``    nothing holds it and nothing blocks it.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import ddflow.services.lanes.ended as LE

from ..config import Config
from ..core.events import Event
from ..core.handlers.parking import DISCARDED, PARKED, parked_of
from ..core.records.gates import ABANDONED, BLOCKED, RUNNING
from ..core.schedule import plan_blocker
from . import pause_note as PN

_SHA = 12


def _last(events: Sequence[Event], item: str, *kinds: str) -> Event | None:
    return next((e for e in reversed(events) if e.subject == item and e.kind in kinds), None)


def _at(ev: Event) -> str:
    return ev.ts[:16]


def _hit(
    kind: str, line: str, *evidence: str, by: str = "", at: str = "", seq: int = 0
) -> dict[str, Any]:
    """``by`` is whoever wrote the words in ``line`` (the fence origin when it is shown)."""
    return {
        "kind": kind,
        "line": line,
        "evidence": [e for e in evidence if e],
        "by": by,
        "at": at,
        "seq": seq,
    }


def _paused(it, events, item, listed: int) -> dict[str, Any]:
    pause = _last(events, item, "item.paused")
    line = PN.line(it.paused, listed=listed)
    gave_back = _last(events, item, "lease.released")
    if gave_back is not None and (pause is None or gave_back.lamport >= pause.lamport):
        who = gave_back.data.get("by") or gave_back.data.get("holder") or gave_back.agent
        line += f"; lease released by {who} at {_at(gave_back)}"
        line += f", tree kept at {it.worktree}" if it.worktree else ""
    return _hit(
        "paused", line, pause.id if pause else "", gave_back.id if gave_back else "",
        by=it.paused.get("by", ""),
    )  # fmt: skip


def _lapsed(it, events, item) -> dict[str, Any]:
    ev = _last(events, item, "lease.expired", "lease.acquired", "lease.renewed")
    who = it.lease.holder
    return _hit(
        "lapsed",
        f"lease of {who} lapsed: it went silent without a pause or release",
        ev.id if ev else "",
        by=who,
    )


def _released(events, item) -> dict[str, Any] | None:
    ev = _last(events, item, "lease.released")
    if ev is None:
        return None
    who = ev.data.get("by") or ev.data.get("holder") or ev.agent
    note = ev.data.get("note") or ev.data.get("reason") or ""
    line = f"released by {who} at {_at(ev)}" + (f": {note}" if note else "")
    return _hit("released", line, ev.id, by=ev.agent, at=ev.ts, seq=ev.lamport)


def _stranded(events, item) -> dict[str, Any] | None:
    """A lane's run ended with the item still open (`lane.ended`, any class but a clean ok)."""

    best: tuple[str, str, dict[str, Any]] | None = None
    for lane, items in LE.ends_by_lane_item(events).items():
        got = items.get(item)
        if got and (best is None or got[0] >= best[0]):
            best = (got[0], lane, got[1])
    if best is None or best[2].get("class") in ("ok", None):
        return None
    ts, lane, data = best
    sentence, _cmd = LE.move_for(str(data["class"]), lane, str(data.get("reset") or ""))
    ended = next(
        (e for e in events if e.kind == "lane.ended" and e.ts == ts and e.data == data), None
    )
    return _hit(
        "stranded",
        f"lane {lane} ended ({data['class']}) with it unfinished: {sentence}",
        ended.id if ended else "",
        by=lane,
        at=ts,
        seq=ended.lamport if ended else 0,
    )


def _abandoned(it, events, item) -> dict[str, Any]:
    ev = _last(events, item, "item.abandoned")
    if ev is None:
        return _hit("abandoned", "abandoned: no event recorded who or why")
    why = ev.data.get("reason") or "no reason recorded"
    return _hit("abandoned", f"abandoned by {ev.agent} at {_at(ev)}: {why}", ev.id, by=ev.agent)


def _parked(st, events, item) -> dict[str, Any] | None:
    """A lane that lost its lease with work attached (`lane.parked`), until it is resumed."""
    row = parked_of(st).get(item)
    if not row:
        return None
    ev = _last(events, item, "lane.parked", "lane.discarded", "lane.resumed")
    if row["state"] == DISCARDED:
        who = row.get("closed_by") or (ev.agent if ev else "")
        why = row.get("closed_why") or "no reason recorded"
        return _hit(
            "discarded",
            f"parked work discarded by {who} at {row['closed_at'][:16]}: {why}",
            ev.id if ev else "",
            by=who,
        )
    if row["state"] != PARKED:
        return None
    restore = row["restore"]
    wait = f"; restores when {restore['kind']} {restore['target']}" if restore.get("kind") else ""
    kept = f"; tree {row['worktree']} on {row['branch']} kept" if row["worktree"] else ""
    return _hit(
        "parked",
        f"parked by {row['by']} at {row['at'][:16]}: {row['reason'] or 'no reason'} ({row['cause'] or 'cause unrecorded'}){kept}{wait}",
        ev.id if ev else "",
        by=row["by"],
    )


def _blocked(st, cfg, it, events, item, now) -> dict[str, Any] | None:
    if it.state == BLOCKED:
        ev = _last(events, item, "item.blocked")
        return _hit(
            "blocked",
            f"blocked: {it.blocked_reason or 'no reason recorded'}",
            ev.id if ev else "",
            by=ev.agent if ev else "",
        )
    why = plan_blocker(st, cfg, it, now=now, live=st.active_leases(now, cfg.lease.grace_s))
    if why is None:
        return None
    return _hit("blocked", f"blocked by {why.detail}")


def _landed(it, events, item) -> dict[str, Any]:
    ev = _last(events, item, "worktree.merged")
    return _hit(
        "landed",
        f"landed as {it.merged_sha[:_SHA]}; complete is owed: `ddflow complete {item}`",
        ev.id if ev else "",
    )


def _interrupted(it, events, item) -> dict[str, Any]:
    """RUNNING with no lease: whoever held it left; the newest of its own records since the last
    claim says how (an older episode's release is not the reason)."""
    ev = _last(events, item, "lease.released", "lease.expired", "item.paused")
    claim = _last(events, item, "lease.acquired")
    if ev is None or (claim is not None and claim.lamport > ev.lamport):  # an earlier episode's
        ev = None
        return _hit("unknown", "unknown: no event")
    return _hit(
        "interrupted", f"running with no lease since {ev.kind} at {_at(ev)}", ev.id, by=ev.agent
    )


def _open(st, cfg, it, events, item, now) -> dict[str, Any]:
    """An open item nobody holds: parked, landed, paused, blocked, stranded, released or ready."""
    if (hit := _parked(st, events, item)) is not None:
        return hit
    if it.merged_sha:
        return _landed(it, events, item)
    if it.paused:
        return _paused(it, events, item, cfg.lease.pause_listed_files)
    if (hit := _blocked(st, cfg, it, events, item, now)) is not None:
        return hit
    # the later of the two explains the state now: a release after a lane ended supersedes it.
    # Ordered by the log's Lamport counter, not by wall-clock text; a tie keeps the release.
    ended, released = _stranded(events, item), _released(events, item)
    newest = max((h for h in (released, ended) if h), key=lambda h: h["seq"], default=None)
    return newest or _hit("ready", "open: nothing holds it and nothing blocks it")


def derive(
    st, cfg: Config, events: Sequence[Event], item: str, *, now: float
) -> dict[str, Any] | None:
    """``{"kind", "line", "evidence"}`` for ``item``, None when it is running, finished, removed
    or unknown (there is nothing to explain)."""
    it = st.items.get(item)
    if it is None or it.removed:
        return None
    if it.state == ABANDONED:
        return _abandoned(it, events, item)
    if it.terminal:
        return None
    lease = it.lease
    if lease is not None and lease.live(now, cfg.lease.grace_s):
        return None
    if lease is not None:
        return _lapsed(it, events, item)
    if it.state == RUNNING and not it.paused and _parked(st, events, item) is None:
        return _interrupted(it, events, item)
    return _open(st, cfg, it, events, item, now)


def coverage(st, cfg: Config, events: Sequence[Event], *, now: float) -> dict[str, Any]:
    """How well the log explains the items nobody is running: ``explained`` (a reason line),
    ``unknown`` (the line is 'unknown: no event') with the ids, and the count per kind. Items
    that are running, finished or removed are not counted."""
    by_kind: dict[str, int] = {}
    unknown: list[str] = []
    for item in sorted(st.items):
        found = derive(st, cfg, events, item, now=now)
        if found is None:
            continue
        by_kind[found["kind"]] = by_kind.get(found["kind"], 0) + 1
        if found["kind"] == "unknown":
            unknown.append(item)
    total = sum(by_kind.values())
    return {
        "explained": total - len(unknown),
        "unknown": len(unknown),
        "unknown_items": unknown,
        "by_kind": by_kind,
    }
