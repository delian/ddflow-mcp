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

FIRST_SEEN = "first seen by a tick"
UNSEEN = "not seen by a tick yet"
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
    seen = sorted(st.schedule_seen.get(jid, {}).values(), key=lambda e: e["now"])
    if not seen:
        return {"created": {"how": UNSEEN}, "changed": {}}
    first, last = ({"at": _iso(e["now"]), "by": e["by"]} for e in (seen[0], seen[-1]))
    return {
        "created": {**first, "how": FIRST_SEEN},
        "changed": {**last, "fields": ["triggers"], "how": FIRST_SEEN} if len(seen) > 1 else {},
    }


def fire_row(e: Mapping[str, Any], now: float) -> dict[str, Any]:
    """One fire: when it was due, started and ended, how long it took, its outcome and who ran it.
    A claim without an outcome has its age and its limit instead of an end; an occurrence that was
    never started (a skip) has neither a start nor a duration."""
    state, began = e.get("state", ""), e.get("claimed_now")
    row: dict[str, Any] = {
        "key": e.get("key", ""),
        "state": state,
        "at": e.get("finished_at") or e.get("at", ""),
        "scheduled": e.get("scheduled", ""),
        "started": _iso(began),
        "ended": "" if state == SF.CLAIMED else _iso(e.get("finished_now")),
        "by": e.get("by", ""),
        "via": e.get("finished_via") or e.get("via", ""),
        "session": e.get("session", ""),
        "running": SF.is_live(e, now),
    }
    if state == SF.CLAIMED:
        row["age_s"] = round(max(0.0, now - float(began or 0.0)), 1)
        row["limit_s"] = float(e.get("ttl_s") or 0.0)
    elif began and state in SF.RECORDED_AS_RUN:
        row["took_s"] = round(float(e.get("took_s") or 0.0), 1)
    return row
