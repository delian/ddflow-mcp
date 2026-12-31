"""`cleanup` with `tmp`: what ended lanes left in their temp folders (`services.tmpsweep`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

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


def sweep(repo: Path, *, apply: bool, agent: str, only: str | None = None) -> O.Outcome:
    """The list of what may go and what stays, per lane, the largest first; with ``apply``, the removal.
    The look ends within `[lease].acquire_timeout_s`, a removal pass starts nothing more after
    `[ci].timeout_s`. ``only``: the one lane folder it is about, by its name."""
    repo = Path(repo)
    log, cfg, _st = _load(repo, agent)
    root, me = TR.shared_root(repo, cfg), cfg.agent.id or log.agent_id
    data: dict[str, Any] = {
        "root": str(root),
        "lanes": [],
        "removed": [],
        "bytes": 0,
        "measured": True,
        "whole": True,
    }
    data |= {"may_go": 0, "removed_count": 0, "cut": False, "unknown": ""}
    # also a root that holds the system's folder (`/`): that would be taken for a lane's
    if TR.is_system(repo, cfg) or fsio.system_temp_root().resolve().is_relative_to(root.resolve()):
        return O.nothing("cleanup.tmp", SYSTEM_NOT_OURS, **data)
    try:
        if only is not None and not SW.has_folder(root, only):
            return O.nothing("cleanup.tmp", f"There is no folder {only!r} in {root}.", **data)
    except SW.CannotTell as exc:
        said = data | {"unknown": str(exc)}
        return O.nothing("cleanup.tmp", f"{exc}; nothing was removed.", **said)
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
        only=only,
    )
    data |= bounded(got, OC._limits(cfg), str(root))
    if got.unknown:
        done = f"{len(got.removed)} removed before that" if got.removed else "nothing was removed"
        return O.nothing("cleanup.tmp", f"{got.unknown}; {done}.", **data)
    if got.failed:
        said = f"{len(got.removed)} removed, {got.failed} could not be removed"
        return O.failed("cleanup.tmp", f"{said} (permissions or I/O).", **data)
    if not got.lanes and not got.removed:
        return O.nothing("cleanup.tmp", f"Nothing of an ended lane is left in {root}.", **data)
    return O.ok("cleanup.tmp", **data)


def bounded(got: SW.Sweep, limits: tuple[int, int], root: str) -> dict[str, Any]:
    """`body` within the (rows, characters) of `[output]`; 0 characters is no limit."""
    rows, chars = limits
    data = body(got, rows)
    while chars and rows and len(json.dumps({"root": root, **data}, indent=2)) > chars:
        rows //= 2
        data = body(got, rows)
    return data


def body(got: SW.Sweep, cap: int) -> dict[str, Any]:
    """The answer: at most ``cap`` lanes, and of all of them together at most ``cap`` names that go, ``cap``
    that stay and ``cap`` that were removed. The sums are of everything."""
    room = {"goes": cap, "kept": cap}
    lanes = []
    for lane in got.lanes[:cap]:
        row = lane.row()
        for key in room:
            row[key] = row[key][: room[key]]
            room[key] -= len(row[key])
        lanes.append(row)
    named = sum(len(lane.goes) + len(lane.kept) for lane in got.lanes)
    shown = sum(len(row["goes"]) + len(row["kept"]) for row in lanes)
    return {
        "lanes": lanes,
        "removed": got.removed[:cap],
        "bytes": sum(lane.bytes for lane in got.lanes),
        "measured": all(lane.measured for lane in got.lanes),
        "whole": got.whole,
        "may_go": sum(len(lane.goes) for lane in got.lanes),
        "removed_count": len(got.removed),
        "cut": shown < named or len(got.lanes) > cap or len(got.removed) > cap,
        "unknown": got.unknown,
    }


def text(data: dict, applied: bool) -> str:
    """What ended lanes left: one line per lane, and for what stays the reason."""
    lines = [f"  removed {name}" for name in data["removed"]]
    for lane in data["lanes"]:
        if lane["count"]:
            size = f"{'' if lane['measured'] else 'at least '}{TR.human(lane['bytes'])}"
            what = "still there" if applied else f"may go, {size}"
            lines.append(f"  {lane['lane']}: {lane['count']} {what}")
        lines += [f"  {lane['lane']}: {k['name']} stays: {k['why']}" for k in lane["kept"]]
    left = data["may_go"]
    if data["cut"]:
        lines.append(
            "  ... and more: [output].max_rows says how many are shown, the sums are of all."
        )
    if data["unknown"]:
        lines.append(f"\n{data['unknown']}. {data['removed_count']} removed.")
    elif applied:
        lines.append(f"\n{data['removed_count']} removed, {left} left for the next pass.")
    else:
        exact = data["whole"] and data["measured"]
        size = f"{'' if exact else 'at least '}{TR.human(data['bytes'])}"
        lines.append(
            f"\n{left} test run(s) and scratch tree(s) of ended lanes may go, {size}. Nothing was "
            "removed: `ddflow cleanup --tmp --apply` does."
        )
    if not data["whole"]:
        lines.append("There was no time for all of it: run it again to go on.")
    return "\n".join(lines)
