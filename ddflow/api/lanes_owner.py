"""`ddflow lanes owners` and `ddflow lanes adopt`: who owns each lane, and taking an orphan (RS-owner-epoch).

`owners` is read-only. `adopt` writes ONE `lane.owned` event (and a handoff note) when the lane's
owner is decidably gone; it starts and stops no process. The rules are `services/lanes/owner.py`.
"""

from __future__ import annotations

from pathlib import Path

from ..adapters.clock import DEFAULT as CLOCK
from ..core import outcome as O
from ..services.lanes import owner as OW
from ..services.lanes.safe import safe
from ._base import _load


def wire_shape(**fields):
    """Every field of the `lanes` wire shape, so these answers have the body the others do."""
    base = {
        "now": 0.0, "lanes": [], "external": [], "external_note": "", "gone": 0, "more": 0, "lane": "", "brief": "", "moves": [],
        "limit": {}, "text": "", "fleet": [], "fleet_total": 0, "resume": {}, "coordinator": {},
        "ended": [], "owners": {}, "owner": {}, "log": {}, "parked": [],
    }  # fmt: skip
    return {**base, **fields}


def _live_lease(st, cfg, lane: str, now: float) -> bool:
    """Whether ``lane`` holds a lease that has not lapsed."""
    return any(
        it.lease is not None
        and it.lease.holder == lane
        and not it.terminal
        and it.lease.live(now, cfg.lease.grace_s)
        for it in st.items.values()
    )


def lanes_owners(repo: Path, *, agent: str = "", show_all: bool = False) -> O.Outcome:
    """`view=owners`: mine, peers, orphans and unowned lanes."""
    log, cfg, st = _load(repo, agent)
    now = CLOCK.wall()
    data = OW.view(log.read_all(), st, cfg, now, OW.current_instance(cfg), show_all=show_all)
    base = wire_shape(view="owners", now=now, owners=data)
    base["text"] = OW.render(data)
    if not data["rows"]:
        return O.nothing("lanes", "no lane has an owner on record or holds a lease", **base)
    return O.ok("lanes", **base)


def lanes_adopt(repo: Path, lane: str, *, epoch: int | None = None, agent: str = "") -> O.Outcome:
    """`view=adopt`: take ``lane`` from its dead owner (a compare-and-swap on ``epoch``)."""
    kind = "lanes.adopt"
    if not lane.strip():
        return O.failed(kind, "a lane name is required: `ddflow lanes adopt <lane> [--epoch N]`")
    log, cfg, st = _load(repo, agent)
    now = CLOCK.wall()
    got = OW.adopt(
        log,
        cfg,
        lane,
        OW.current_instance(cfg),
        epoch=epoch,
        st=st,
        holds_live_lease=_live_lease(st, cfg, lane, now),
        now=now,
    )
    base = wire_shape(view="adopt", now=now, lane=lane)
    if not got.ok:
        return O.refused(kind, got.why, **{**base, "text": got.why})
    o = got.owned
    base["owner"] = {
        "lane": lane,
        "epoch": o.epoch,
        "session": o.session,
        "pid": o.pid,
        "via": o.via,
    }
    base["text"] = (
        f"lane {safe(lane)} is owned by session {safe(o.session)} at epoch {o.epoch}; resume it "
        f"under the same identity: DDFLOW_AGENT={safe(lane)} ddflow lanes brief {safe(lane)}"
    )
    return O.ok(kind, **base)
