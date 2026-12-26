"""A recorded host restart as an EVENT, and the lanes that died with it as `transient` ends
(RS-maintenance-window, the restart half; HR-exit75 built the class).

`infra.worktree.observe_boot` notices a changed boot id and keeps the pair of ids in the
machine-local `restart.json`. A file nobody else can replay is not a record: this writes it to
the log as ONE `host.restarted` event per boot (additive, folded into nothing), and settles what
the machine took with it. A lane the registry still shows `starting` or `running` whose start
precedes the boot died with it (a process cannot outlive a reboot, so its pid proves nothing
either way): it gets its `lane.ended` of class `transient` (the supervisor's own `transient`
signal), its lease is released so the item is ready again and the next lane resumes under the
SAME holder identity, and the registry entry is ended. Nothing here signals a process.

Only the DEAD lane's lease is released: one of its holder that nobody claimed or renewed since the
boot. By the time this runs another agent may have the item, or the same one may have come back by
hand; that lease is somebody's work and stays (Bbc7e3174fb).

Idempotent: a boot already evented is not evented again, an ended lane is not ended twice. The
read of the restart record and of the registry are the existing stores; the log is the caller's.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..adapters import lanes as L
from ..adapters.clock import DEFAULT as CLOCK
from ..config import Config
from ..infra import worktree as W
from . import leases
from .lanes import ended as EN
from .lanes import registry as REG

EVENT = "host.restarted"
#: The subject of a host-wide event: it belongs to no item.
SUBJECT = "host"
_LIVE = (REG.STARTING, REG.RUNNING)


def evented_boots(events: Any) -> set[str]:
    """The boot ids the log already holds a `host.restarted` for."""
    return {
        str(e.data.get("boot_id"))
        for e in events
        if e.kind == EVENT and isinstance(e.data, dict) and e.data.get("boot_id")
    }


def died_with_boot(entries: list[REG.Entry], boot_time: float) -> list[REG.Entry]:
    """The registry entries still live whose start precedes the boot (a start time of 0 is
    unknown, never "before")."""
    return [e for e in entries if e.state in _LIVE and 0 < e.started_at < boot_time]


def settle(repo: Path, log: Any, cfg: Config, *, now: float | None = None) -> list[dict[str, Any]]:
    """Record the last restart and end the lanes that died with it; one row per lane ended.
    Empty when `[restart].settle_lanes` is off, no restart was recorded, or nothing died."""
    if not cfg.restart.settle_lanes:
        return []
    rec = W.restart_record(repo)
    if not rec:
        return []
    boot_time = _num(rec.get("boot_time"))
    at = CLOCK.wall() if now is None else now
    dead = died_with_boot(REG.entries(repo), boot_time) if boot_time else []
    if str(rec["boot_id"]) not in evented_boots(log.read_all()):
        log.append(
            EVENT,
            SUBJECT,
            {
                "previous": str(rec["previous"]),
                "boot_id": str(rec["boot_id"]),
                "detected_at": _num(rec.get("detected_at")),
                "boot_time": boot_time,
                "lanes": sorted(e.lane for e in dead),
            },
        )
    return [_end(repo, log, cfg, e, rec, at, boot_time) for e in dead]


def _num(v: Any) -> float:
    return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else 0.0


def _end(
    repo: Path,
    log: Any,
    cfg: Config,
    e: REG.Entry,
    rec: dict[str, Any],
    at: float,
    boot_time: float,
) -> dict:
    holder = e.holder or e.lane
    why = f"the host restarted (boot {str(rec['previous'])[:8]} -> {str(rec['boot_id'])[:8]})"
    data = EN.record(
        log.append,
        cfg,
        lane=e.lane,
        item=e.item,
        status=L.LaneStatus(state="failed", detail=why),
        signals=("transient",),
        detail=why,
    )
    released = bool(e.item) and leases.release(
        log,
        e.item,
        holder=holder,
        note=f"{e.lane}: {why}",
        only=lambda lease: (
            lease.holder == holder and max(lease.acquired_at, lease.renewed_at) < boot_time
        ),
    )
    REG.update(repo, e.lane, state=REG.ENDED, ended_at=at, detail=f"transient; {why}")
    return {
        "lane": e.lane,
        "item": e.item,
        "holder": holder,
        "class": (data or {}).get("class", EN.TRANSIENT),
        "released": released,
    }
