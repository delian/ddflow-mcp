"""`cleanup` with `tmp`: what ended lanes left in their temp folders (`services.tmpsweep`)."""

from __future__ import annotations

from pathlib import Path

from ..adapters.clock import DEFAULT as CLOCK
from ..core import outcome as O
from ..infra import fsio
from ..services import ci as CI
from ..services import tmproot as TR
from ..services import tmpsweep as SW
from ..services.cleanup import plan as PL
from ..views import output_caps as OC
from ._base import _load
from .workdir import SYSTEM_NOT_OURS


def sweep(repo: Path, *, apply: bool, agent: str) -> O.Outcome:
    """The list of what may go and what stays, per lane, the largest first; with ``apply``, the removal.
    The look ends within `[lease].acquire_timeout_s`, a removal pass starts nothing more after
    `[ci].timeout_s`."""
    repo = Path(repo)
    log, cfg, _st = _load(repo, agent)
    root, me = TR.shared_root(repo, cfg), cfg.agent.id or log.agent_id
    data = {"root": str(root), "lanes": [], "removed": [], "bytes": 0, "whole": True}
    data |= {"may_go": 0, "removed_count": 0, "cut": False}
    if TR.is_system(repo, cfg) or root.resolve() == fsio.system_temp_root().resolve():
        return O.nothing("cleanup.tmp", SYSTEM_NOT_OURS, **data)
    quiet = int(cfg.tmp.keep_failed_hours) * 3600.0

    def live() -> dict[str, str]:
        log, cfg, st = _load(repo, agent)  # read anew: this is asked before every removal
        return SW.live_lanes(repo, cfg, st, log.shards(), me, quiet_after_s=quiet)

    got = SW.sweep(
        repo,
        root,
        TR.ScratchRule(CI.SCRATCH_PREFIX, CI.owner_marker, PL._owner_alive),
        live=live,
        now=CLOCK.wall(),
        quiet_after_s=quiet,
        limit_s=(float(cfg.ci.timeout_s) or quiet) if apply else float(cfg.lease.acquire_timeout_s),
        apply=apply,
    )
    cap = OC._limits(cfg)[0]
    lanes = [lane.row() for lane in got.lanes]
    shown = [
        {k: v[:cap] if isinstance(v, list) else v for k, v in lane.items()} for lane in lanes[:cap]
    ]
    data |= {
        "lanes": shown,
        "removed": got.removed[:cap],
        "bytes": sum(lane.bytes for lane in got.lanes),
        "whole": got.whole,
        "may_go": sum(len(lane.goes) for lane in got.lanes),
        "removed_count": len(got.removed),
        "cut": shown != lanes or len(got.removed) > cap,
    }
    if not got.lanes and not got.removed:
        return O.nothing("cleanup.tmp", f"Nothing of an ended lane is left in {root}.", **data)
    return O.ok("cleanup.tmp", **data)


def text(data: dict, applied: bool) -> str:
    """What ended lanes left: one line per lane, and for what stays the reason."""
    lines = [f"  removed {name}" for name in data["removed"]]
    for lane in data["lanes"]:
        if lane["goes"]:
            size = f"{'' if lane['measured'] else 'at least '}{TR.human(lane['bytes'])}"
            what = "still there" if applied else f"may go, {size}"
            lines.append(f"  {lane['lane']}: {len(lane['goes'])} {what}")
        lines += [f"  {lane['lane']}: {k['name']} stays: {k['why']}" for k in lane["kept"]]
    left = data["may_go"]
    if data["cut"]:
        lines.append(
            "  ... and more: [output].max_rows says how many are shown, the sums are of all."
        )
    if applied:
        lines.append(f"\n{data['removed_count']} removed, {left} left for the next pass.")
    else:
        size = f"{'' if data['whole'] else 'at least '}{TR.human(data['bytes'])}"
        lines.append(
            f"\n{left} test run(s) and scratch tree(s) of ended lanes may go, {size}. Nothing was "
            "removed: `ddflow cleanup --tmp --apply` does."
        )
    if not data["whole"]:
        lines.append("There was no time for all of it: run it again to go on.")
    return "\n".join(lines)
