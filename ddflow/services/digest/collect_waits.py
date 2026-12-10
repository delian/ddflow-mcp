"""Collectors for what waits on a person without being a pending ask (SC-operator-view):
an approval a person already gave that nobody has spent (it lapses `[approvals].use_ttl_s`
seconds after the answer), and a paused item whose handoff note owes a pending approval.
Both are pure functions of State, Config and `now`.
"""

from __future__ import annotations

from ...core import clock
from ...core.handlers.asks import asks_of
from ..ask import engine as E
from . import entry as N
from .collect_asks import _item_of

_APPROVED = "approved"


def _ttl(row, cfg) -> int:
    return int(row.get("use_ttl_s") or 0) or int(cfg.approvals.use_ttl_s)


def _pending(st, owed: str, now: float) -> bool:
    """``owed`` is ``approval <id>`` and that ask still waits for a person."""
    if not owed.startswith("approval "):
        return False
    row = asks_of(st).get(owed.split(" ", 1)[1])
    return row is not None and E.status(row, now) == "pending"


def collect_approval_unspent(st, cfg, now, facts):
    out = []
    for row in asks_of(st).values():
        if row.get("type") != "approval" or row.get("state") != "answered":
            continue
        if row.get("outcome") != _APPROVED or not row.get("answered_at"):
            continue
        if row["uses"] and row["used"] >= row["uses"]:
            continue
        left = int(clock.epoch(row["answered_at"]) + _ttl(row, cfg) - now)
        if left <= 0:
            continue
        item = _item_of(str(row.get("subject", "")))
        out.append(
            N.make(
                st,
                cfg,
                now,
                "approval_unspent",
                row["id"],
                what=f"approval {row['id']} ({row.get('verb') or 'approval'}) for lane "
                f"{row['requested_by']} is approved and unspent",
                why=f"lapses in {left}s ({_ttl(row, cfg)}s after the answer)",
                since=row["answered_at"],
                default="leave it: the lane spends it, or it lapses and the lane asks again",
                command=f"ddflow approvals ask {row['id']}",
                blocks=[item] if item in st.items else [],
                agents=[row["requested_by"]],
                detail={"lapses_in_s": left},
                chat_ref=row["id"],
            )
        )
    return out


def collect_paused_owes(st, cfg, now, facts):
    out = []
    for it in st.items.values():
        p = it.paused
        if not p or it.removed or it.terminal:
            continue
        if it.lease is not None and it.lease.live(now, cfg.lease.grace_s):
            continue  # someone holds it again
        asks = [o for o in p.get("owed") or [] if _pending(st, str(o), now)]
        if not asks:
            continue
        out.append(
            N.make(
                st,
                cfg,
                now,
                "paused_owes",
                it.id,
                what=f"{it.id} was paused by {p.get('by', '?')} and owes {len(asks)} approval(s)",
                why=f"{p.get('note', '')}; owed: {', '.join(asks)}",
                since=p.get("at", ""),
                default="answer the approval it names; the lane resumes after",
                command=f"ddflow show {it.id}",
                blocks=[it.id],
                agents=[p["by"]] if p.get("by") else [],
            )
        )
    return out
