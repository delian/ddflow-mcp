"""Who created a scheduled job, who changed it last, and who ran it, when and for how long.

Read from the folded log only (SJ-run-provenance): a recorded job keeps its first definition's author
and its last change; a job in a file has the first tick that saw it (`schedule.seen`); a `[cadence]`
pass is a setting, whose author ddflow does not record. A fire has its claim and its outcome. Pure:
the caller gives ``now``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..core import clock
from ..core import schedule_fire as SF
from ..core.model import State
from . import schedule as SV
from . import schedule_spec as SP

FIRST_SEEN = "first seen by a tick"
THESE_SEEN = "these were first seen by a tick"
UNSEEN = "not seen by a tick yet"
IN_A_FILE = "in a file; nothing records who wrote it"
CHANGED_BACK = "changed back to earlier triggers; when is not recorded"
SETTING = "a setting in [cadence]"


def _iso(epoch_s: Any) -> str:
    return clock.iso_at(float(epoch_s), timespec="seconds") if epoch_s else ""


def origin(st: State, d: SV.Defined) -> dict[str, dict[str, Any]]:
    """``created`` ({at, by}, and ``how`` when it is not a recorded definition) and ``changed``
    ({at, by, fields}; empty when nobody changed the job since)."""
    jid = d.job.id
    if d.source == SV.SOURCE_LOG:
        changed = dict(st.schedule_changed.get(jid, {}))
        return {"created": {"at": d.job.at, "by": d.job.by}, "changed": changed}
    if d.source == SV.SOURCE_CADENCE:
        return {"created": {"how": SETTING}, "changed": {}}
    if not SP.triggers_of(d.job):  # no tick records a sighting of it
        return {"created": {"how": IN_A_FILE}, "changed": {}}
    seen = st.schedule_seen.get(jid, {})
    if not seen:
        return {"created": {"how": UNSEEN}, "changed": {}}
    first = min(seen.values(), key=lambda e: e["now"])
    return {"created": _sighting(first), "changed": _file_change(seen, first, d)}


def _sighting(e: Mapping[str, Any]) -> dict[str, Any]:
    return {"at": _iso(e["now"]), "by": e["by"], "how": FIRST_SEEN}


def _file_change(seen: Mapping[str, Any], first: Mapping[str, Any], d: SV.Defined) -> dict:
    """What is known of the last change of a file job's triggers. Only the first sighting of each set
    of triggers is recorded: a set that came back, or that no tick saw yet, has no time, and one that
    was changed to and fro shows its first sighting, which the row says."""
    present = seen.get(SP.trigger_digest(d.job))
    if present is None:
        return {"fields": ["triggers"], "how": UNSEEN}
    if any(e["now"] > present["now"] for e in seen.values()):
        return {"fields": ["triggers"], "how": CHANGED_BACK}
    return (
        {}
        if present is first
        else {
            **_sighting(present),
            "fields": ["triggers"],
            "how": THESE_SEEN,
        }
    )


def fire_row(e: Mapping[str, Any], now: float) -> dict[str, Any]:
    """One fire: when it was due, started and ended, how long it took, its outcome and who ran it.
    A claim without an outcome has its age and its limit instead of an end; an occurrence that was
    never started (a skip) has neither a start nor an end. ``at`` is when the outcome was recorded."""
    state, began = e.get("state", ""), e.get("claimed_now")
    # an interrupted run is closed by the tick that noticed it: when it ended, nobody knows
    ended = state not in (SF.CLAIMED, SF.INTERRUPTED) and (bool(began) or state != SF.SKIPPED)
    row: dict[str, Any] = {
        "key": e.get("key", ""),
        "state": state,
        "at": e.get("finished_at") or e.get("at", ""),
        "scheduled": e.get("scheduled", ""),
        "started": _iso(began),
        "ended": _iso(e.get("finished_now")) if ended else "",
        "by": e.get("by", ""),
        "via": e.get("finished_via") or e.get("via", ""),
        "session": e.get("session", ""),
        "running": SF.is_live(e, now),
    }
    if state == SF.CLAIMED:
        row["age_s"] = round(max(0.0, now - float(began or 0.0)), 1)
        row["limit_s"] = float(e.get("ttl_s") or 0.0)
    elif ended:
        row["took_s"] = round(float(e.get("took_s") or 0.0), 1)
    return row
