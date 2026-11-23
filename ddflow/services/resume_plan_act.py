"""What a session start does with the RESUME LANES plan: record it, and in ``auto`` take the lanes (RS-session-start-resume).

Every decision about a lane is one ``lane.resume`` event: ``proposed`` (it was listed),
``started`` (``auto`` adopted it: a compare-and-swap on the owner epoch, nothing is signalled and no
process is started: launching the agent is the control session's own act) or ``skipped`` with the
reason. An identical decision of the last hour is not written again, so a session that reads the
brief a dozen times writes each once. ``auto`` is bounded by ``[dispatch] resume_per_lane_h`` (per
lane, per hour) and ``[dispatch] actions_max`` (per pass), asks once when a restart took more than
``[recovery] ask_lanes`` lanes, never takes a lane that needs a person's judgment (a dirty tree,
finished work to merge) or one whose owner lives, and writes nothing in a ``dry_run`` probe.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ..config import Config
from ..core import clock as CK
from ..core import provenance as PV
from ..core.events import Event
from ..infra import procowner as PO
from . import resume_plan as RP
from . import sessions as S
from .lanes import owner as OW

KIND = "lane.resume"
PROPOSED, STARTED, SKIPPED = "proposed", "started", "skipped"


def _recent(events: Sequence[Event], now: float, window_s: float) -> list[Event]:
    return [e for e in events if e.kind == KIND and now - CK.epoch(e.ts) < window_s]


def _started_count(recent: Sequence[Event], lane: str) -> int:
    return sum(1 for e in recent if e.data.get("lane") == lane and e.data.get("outcome") == STARTED)


def _data(row: Mapping[str, Any], mode: str, outcome: str, reason: str, session: str) -> dict:
    return {
        "lane": row["lane"],
        "item": row["item"],
        "class": row["class"],
        "epoch": int(row["epoch"]),
        "mode": mode,
        "outcome": outcome,
        "reason": PV.clean(reason)[:200],
        "session": PV.clean(session),
    }


def _known(recent: Sequence[Event], d: Mapping[str, Any]) -> bool:
    keys = ("lane", "class", "epoch", "outcome", "reason")
    return any(all(e.data.get(k) == d[k] for k in keys) for e in recent)


def apply(
    log: Any,
    cfg: Config,
    st: Any,
    events: Sequence[Event],
    plan: dict[str, Any],
    here: PO.Instance | None,
    now: float,
    *,
    holds_live_lease: Any = None,
) -> dict[str, Any]:
    """Record the plan's decisions and, in ``auto``, adopt what may be adopted. Marks each row's
    ``done`` ('adopted', 'skipped: why', 'proposed') and returns ``plan`` (the same dict)."""
    mode = plan.get("mode")
    if mode not in ("propose", "auto") or not plan.get("rows"):
        return plan
    session, _how = S.resolve(log, "")
    sid = here.session if here is not None else ""
    recent = _recent(events, now, float(cfg.recovery.window_s))
    actions = 0
    for row in plan["rows"]:
        if row["class"] == RP.PEER_LIVE or row.get("done"):
            continue  # another session's lane (read-only), or one this session already took
        outcome, reason = PROPOSED, ""
        if mode == "auto":
            outcome, reason = _auto(cfg, plan, row, here, recent, actions)
        if outcome == STARTED:
            got = OW.adopt(
                log,
                cfg,
                row["lane"],
                here,
                epoch=int(row["epoch"]),
                st=st,
                holds_live_lease=bool(holds_live_lease and holds_live_lease(row["lane"])),
                now=now,
            )
            if got.ok:
                actions += 1
                row["done"] = "adopted"
            else:
                outcome, reason = SKIPPED, got.why
        if outcome == SKIPPED:
            row["done"] = f"skipped: {PV.clean(reason)[:80]}"
        elif outcome == PROPOSED:
            row["done"] = ""
        d = _data(row, mode, outcome, reason, sid)
        if outcome == STARTED or not _known(recent, d):
            log.append(KIND, session, d)
    return plan


def _auto(
    cfg: Config,
    plan: Mapping[str, Any],
    row: Mapping[str, Any],
    here: PO.Instance | None,
    recent: Sequence[Event],
    actions: int,
) -> tuple[str, str]:
    """``(outcome, reason)`` for one row in ``auto`` mode, before the adoption is tried."""
    if row["class"] not in RP.AUTO:
        return SKIPPED, "asks first: " + (
            "inspect the uncommitted work" if row["class"] == RP.DIRTY_TREE else "merging asks"
        )
    if plan.get("ask"):
        return SKIPPED, (
            f"the restart took more than {cfg.recovery.ask_lanes} lanes: ask the operator once"
        )
    if not row["decided"]:
        return SKIPPED, "its owner cannot be checked from here: ask the operator"
    if here is None:
        return SKIPPED, "this command runs under no known control session"
    if actions >= int(cfg.dispatch.actions_max):
        return SKIPPED, f"[dispatch] actions_max {cfg.dispatch.actions_max} reached"
    if _started_count(recent, row["lane"]) >= int(cfg.dispatch.resume_per_lane_h):
        return SKIPPED, f"[dispatch] resume_per_lane_h {cfg.dispatch.resume_per_lane_h} reached"
    return STARTED, ""
