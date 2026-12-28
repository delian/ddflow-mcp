"""The pause note: the handoff of a pause: who stopped, why, what comes next and what is still owed.

`item.paused` carries the agent's words (``note``), the next step (``next``) and what the item
still owes (``owed``: unsettled gate ids and pending approval ids), all taken when the pause was
written. Every view (`show`, `brief`, the MCP results) prints the same one line from the folded
``Item.paused``; a log written before these fields renders without them. Pure: no IO, no clock.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from ..core.handlers.asks import asks_of
from . import gates as G
from .ask import engine as E


def pending_approvals(state, item_id: str, now: float) -> list[str]:
    """Ids of the asks still waiting for a person whose command names ``item_id``."""
    out = []
    for r in asks_of(state).values():
        if E.status(r, now) != "pending":
            continue
        try:
            named = json.loads(r.get("canon") or "{}").get("item")
        except (json.JSONDecodeError, TypeError, AttributeError):
            continue
        if named == item_id:
            out.append(r["id"])
    return sorted(out)


#: The gated verb whose request names a pin, not an item: it is the requester's tree that waits.
PIN_VERB = "pins.regenerate"


def pending_pin_requests(state, holder: str, now: float) -> list[str]:
    """Ids of ``holder``'s own pin re-record requests still waiting for a person. Such a
    request names the pin it re-records, so `pending_approvals` cannot tie it to an item
    (B978b46ac45): a merge of what that agent holds would land the pin it asked to repair."""
    if not holder:
        return []
    return sorted(
        r["id"]
        for r in asks_of(state).values()
        if r.get("verb") == PIN_VERB
        and r.get("requested_by") == holder
        and E.status(r, now) == "pending"
    )


def owed(state, cfg, item_id: str, now: float, **change: Any) -> list[str]:
    """What ``item_id`` still owes: the pending approvals as ``approval <id>`` (a person's, so
    first and never cut by a listing cap), then its unsettled gates in pipeline order. ``change``
    is what `gates.status` needs to judge the item by the paths it changed (``defs``, ``diff``,
    ``repo``), as `show` does: a documents-only item owes no code gate (Bab8e8521c4). Without it
    the gates are those of the declared pipeline."""
    gates: list[str] = []
    if item_id in state.items:
        gs = G.status(state, cfg, item_id, **change)
        gates = [g for g in gs.pipeline if g not in gs.done and g not in gs.not_applicable]
    return [*(f"approval {a}" for a in pending_approvals(state, item_id, now)), *gates]


def default_next(item_id: str, owing: list[str]) -> str:
    """The next step when the agent gave none: resume the item, then the first owed gate."""
    first = next((o for o in owing if not o.startswith("approval ")), "")
    return f"resume with `ddflow claim {item_id}`" + (f", then the {first} gate" if first else "")


def view(paused: Mapping[str, Any]) -> dict[str, Any]:
    """The structured handoff of a folded ``Item.paused`` ({} when none stands)."""
    if not paused:
        return {}
    return {
        "by": paused.get("by", ""),
        "at": paused.get("at", ""),
        "reason": paused.get("note", ""),
        "next": paused.get("next", ""),
        "owed": list(paused.get("owed") or []),
    }


def carry(paused: Mapping[str, Any], *, listed: int) -> str:
    """``; next: <step>; owed: <gates>`` (empty for a pause logged before those fields)."""
    return _tail(paused, listed)


def _tail(paused: Mapping[str, Any], listed: int) -> str:
    h = view(paused)
    text = f"; next: {h['next']}" if h.get("next") else ""
    owed = h.get("owed") or []
    asks = [o for o in owed if o.startswith("approval ")]  # a person's: never cut by the cap
    gates = [o for o in owed if not o.startswith("approval ")]
    if owed:
        keep = max(listed, 0)
        more = len(gates) - keep
        text += f"; owed: {', '.join([*asks, *gates[:keep]])}"
        text += f" (+{more} more)" if more > 0 else ""
    return text


def line(paused: Mapping[str, Any], *, listed: int) -> str:
    """``paused by <agent> at <time>: <reason>; next: <step>; owed: <gates> (+N more)``."""
    h = view(paused)
    if not h:
        return ""
    return f"paused by {h['by']} at {h['at'][:16]}: {h['reason']}" + _tail(paused, listed)
