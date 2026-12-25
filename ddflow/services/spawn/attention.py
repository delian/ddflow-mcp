"""Which of a master's lanes need it now (AA-wait-lane-attention). Pure: the api reads the facts.

`scan` takes the facts of every lane the caller started and the asks still waiting for a person,
and returns the NEW attention events (not in the cursor), the lanes still running, and the cursor
for the next call. An event names the lane, the reason and the next call. Reasons: ``ended`` (ok),
``unfinished``, ``failed``, ``unchecked`` (the end could not be read), ``stalled`` (a permission stall, an idle timeout, or a supervisor that
is gone), ``question`` and ``approval`` (the lane's own agent asked a person).

The cursor is the set of event keys already reported, kept only while the key can still appear
(a lane leaves the registry when `spawn.keep_ended` prunes it, an ask leaves when answered), so it
is bounded by the registry and the open asks. A resumed lane that ends again has a new end time,
so a new key: nothing is reported twice, nothing is missed. At most ``cap`` events are returned;
the rest stay out of the cursor and come with the next call.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ..approvals import hints as HI

_SEP = ","

STALLED_CLASSES = ("permission_stall", "idle_timeout")
LIVE = ("starting", "running")


@dataclass
class Scan:
    events: list[dict[str, Any]] = field(default_factory=list)
    running: list[str] = field(default_factory=list)
    more: int = 0  #: events found but not returned (over ``cap``)
    cursor: str = ""


def parse_cursor(text: Any) -> set[str]:
    if not isinstance(text, str) or not text:
        return set()
    return {k for k in text.split(_SEP) if k}


def _reason(row: Mapping[str, Any]) -> str:
    state, klass = row.get("state"), row.get("class")
    if state == "gone" or klass in STALLED_CLASSES:
        return "stalled"
    if klass == "unfinished":
        return "unfinished"
    if klass == "unchecked":  # the end could not be read: not a failure, not a success
        return "unchecked"
    if state == "failed" or klass not in (None, "ok"):
        return "failed"
    # ok only when the end record says so: no record (lanes.end_record off) is not a success
    return "ended" if klass == "ok" else "unchecked"


def _lane_event(row: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    lane = str(row["lane"])
    reason = _reason(row)
    if row.get("state") == "gone":
        # `spawn stop` is refused while the lane's own agent still runs: report the loss with a
        # call that works, and again (a new key) once settling is legal
        busy = bool(row.get("agent_alive"))
        key = f"gone:{lane}:{row.get('supervisor_pid', '')}:{'busy' if busy else 'settle'}"
        nxt = f"ddflow spawn status {lane}" if busy else f"ddflow spawn stop {lane}"
    else:
        key, nxt = (
            f"end:{lane}:{row.get('started_at', 0)}:{row.get('ended_at', 0)}:{row.get('class')}",
            f"ddflow spawn status {lane} --result",
        )
    return key, {
        "lane": lane, "item": row.get("item", ""), "reason": reason,
        "class": row.get("class"), "next": nxt,
    }  # fmt: skip


def _ask_event(lane: str, item: str, ask: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    is_q = ask.get("type") == "question"
    nxt = (
        f"ddflow approvals ask {ask['id']} (a person answers it); then `ddflow spawn wait`"
        if is_q
        else f"ddflow approvals pending (a person answers: {HI.terminal_answer(ask['id'], ask.get('min_level', 0))})"
    )
    return f"ask:{ask['id']}", {
        "lane": lane, "item": item, "reason": "question" if is_q else "approval",
        "ask": ask["id"], "verb": ask.get("verb", ""),
        "digest": ask.get("digest", ""), "expires_at": ask.get("expires_at", ""), "next": nxt,
    }  # fmt: skip


def scan(
    lanes: Iterable[Mapping[str, Any]],
    asks: Iterable[Mapping[str, Any]],
    seen: set[str],
    *,
    cap: int,
) -> Scan:
    """New attention events among ``lanes`` (rows: lane, item, state, class, holder, ended_at)."""
    rows = list(lanes)
    by_holder = {str(r.get("holder")): r for r in rows if r.get("holder")}
    found: list[tuple[str, dict[str, Any]]] = []
    for r in rows:
        if r.get("state") not in LIVE:
            found.append(_lane_event(r))
    for a in asks:
        r = by_holder.get(str(a.get("requested_by")))
        if r is not None:
            found.append(_ask_event(str(r["lane"]), str(r.get("item", "")), a))
    current = {k for k, _ in found}
    fresh = [(k, e) for k, e in found if k not in seen]
    shown = fresh[: max(0, cap)]
    kept = (seen & current) | {k for k, _ in shown}
    return Scan(
        events=[e for _, e in shown],
        running=sorted(str(r["lane"]) for r in rows if r.get("state") in LIVE),
        more=len(fresh) - len(shown),
        cursor=_SEP.join(sorted(kept)),
    )
