"""Whose lanes an explicit `recover --apply` may act on (HYB-recover-apply-own-only).

AR-owner-scope narrowed the automatic pass; the explicit command follows the same default.
Under ``[recover].owners = "own"`` (or ``--owners own``) a lease-bound effect (``expire``,
``resume``) is applied only to a lane the caller owns: one whose owner record names the caller's
coding agent on this clone (the lane's name proves nothing). A lane with no coding
agent on record, another agent's, or a user-run session's agent (`controllers.user_run`) is
skipped, and each skip says why. ``"any"`` widens it. Effects that bind no lane (job ends, gate
outcomes, requeues) are not lane-owned and pass. No side effects: the caller applies and shows.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from ..core import provenance as PV
from ..core import recovery_plan as RP
from ..core.model import State
from . import controllers as CT
from .lanes import owner as OW
from .lanes import owner_scope as OS

#: The recovery effects that act on a lane's lease.
LANE_EFFECTS = ("expire", "resume", "abandon_stale_backlog", "repair_base_ref", "cleanup")
CHOICES = ("own", "any")


def mode(cfg: Any, asked: str = "") -> str:
    """``"own"`` or ``"any"``: the per-call choice, else the knob; anything unknown is own."""
    got = (asked or cfg.recover.owners or "own").strip().lower()
    return "any" if got == "any" else "own"


def _why(rec: Any, mine: OS.Me, lease: Any) -> str:
    """Why the lane whose owner record is ``rec`` is not the caller's, or "" when it is."""
    if rec is None or not rec.harness:
        return "no coding agent on record for the lane, so no proof it is yours"
    if lease is not None and rec.at < lease.acquired_at:
        return "the owner record is older than the claim: it names a past owner"
    if not rec.clone or rec.clone != mine.clone:
        return "claimed from another clone, or from one not on record"
    if rec.harness != mine.harness:
        return (
            f"owned by {PV.clean(rec.harness)}, not by this agent "
            f"({PV.clean(mine.harness) or 'unknown'})"
        )
    return ""


def _lane_bound(a: Any) -> bool:
    """Whether ``a`` is an effect `apply` would run on a lane's lease, tree or branch. Only
    SAFE_AUTO actions run; PROPOSE and OPERATOR ones are shown, never done."""
    return a.cls == RP.SAFE_AUTO and a.evidence.get("effect") in LANE_EFFECTS


def partition(
    actions: Iterable[Any],
    *,
    log: Any,
    cfg: Any,
    st: State,
    harness: str,
    known: Mapping[str, CT.Controller],
    controller: str = "",
    asked: str = "",
) -> tuple[list[Any], list[dict[str, Any]]]:
    """``(kept, skipped)``: ``actions`` the caller may apply, and one row per lane-bound action
    it may not (``item``, ``holder``, ``effect``, ``why``, ``widen``). ``known`` and
    ``controller`` are the controller registry and the caller's id (`api.controllers`)."""
    actions = list(actions)
    if mode(cfg, asked) == "any" or not any(
        a.evidence.get("effect") in LANE_EFFECTS for a in actions
    ):
        return actions, []
    owners = OW.latest(log.read_all())
    mine = OS.me(log, harness)
    kept, skipped = [], []
    for a in actions:
        effect = a.evidence.get("effect")
        if not _lane_bound(a):
            kept.append(a)
            continue
        item = st.items.get(a.item)
        holder = a.evidence.get("holder") or (item.lease.holder if item and item.lease else "")
        other = CT.user_run(known, holder, controller) if holder else None
        why = (
            f"a user-run session's agent (controller {PV.clean(other.id)}): its user decides when it lets go"
            if other is not None
            else _why(owners.get(holder), mine, item.lease if item else None)
        )
        if why:
            skipped.append(
                {
                    "item": a.item,
                    "holder": holder,
                    "effect": effect,
                    "why": why,
                    "widen": '--owners any or [recover].owners = "any"',
                }
            )
        else:
            if effect == "expire" and holder in owners:
                a.evidence["owner_record"] = owners[holder].event  # revalidated under the log lock
            kept.append(a)
    return kept, skipped


def rows(skipped: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """The skips as `applied_rows` entries, so every renderer of an apply names them."""
    return [
        {
            "item": s["item"],
            "applied": False,
            "skipped": True,
            "note": f"skipped, not your lane ({PV.clean(s['holder']) or 'no holder'}): {s['why']}; "
            f"widen with {s['widen']}",
        }
        for s in skipped
    ]
