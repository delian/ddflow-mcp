"""`ddflow work path|list`: the durable work directory per lane or item (RS-durable-work-dir)."""

from __future__ import annotations

from pathlib import Path

from ..adapters.clock import DEFAULT as CLOCK
from ..core import outcome as O
from ..services import ci as CI
from ..services import tmproot as TR
from ..services import workdir as WD
from ..services.cleanup import plan as PL
from ._base import _load


def work_path(repo: Path, name: str = "", *, agent: str = "") -> O.Outcome:
    """Print, creating it if missing, the work directory of ``name`` (default: the caller's lane).
    Refused, with its size and the cap, when the directory is already past ``[work] max_bytes``."""
    log, cfg, _st = _load(repo, agent)
    who = name or cfg.agent.id or log.agent_id
    got = WD.ensure(Path(repo), cfg, who)
    if not got.ok:
        return O.refused(
            "work.path",
            got.reason,
            name=who,
            path=str(got.path or ""),
            bytes=got.bytes,
            cap=got.cap,
        )
    return O.ok(
        "work.path", name=who, path=str(got.path), created=got.created, bytes=got.bytes, cap=got.cap
    )


def work_list(repo: Path, *, agent: str = "") -> O.Outcome:
    """The work directories, newest first, with size and whether each is over its cap."""
    _log, cfg, _st = _load(repo, agent)
    rows = WD.listing(Path(repo), cfg)
    more = WD.listing_more(Path(repo), cfg)
    if not rows:
        return O.nothing(
            "work.list",
            "no work directory yet: `ddflow work path <name>` makes one",
            work=[],
            more=0,
        )
    return O.ok("work.list", work=rows, more=more)


def work_tmp(repo: Path, *, agent: str = "", clean: bool = False) -> O.Outcome:
    """Where this lane's temporary data lives, how much it holds and the cap (TMP-root).
    ``clean`` first removes THIS lane's own provable leftovers (Bc79d8ff702, see
    `tmproot.clean_lane`); what stays is named with why."""
    log, cfg, _st = _load(repo, agent)
    who = cfg.agent.id or log.agent_id
    extra: dict = {}
    if clean:
        if TR.is_system(Path(repo), cfg):  # nothing ddflow may clean: exit 2, never a clean 0
            rep = TR.report(Path(repo), cfg, who)
            kept = [{"name": "(system temp)", "why": SYSTEM_NOT_OURS}]
            return O.nothing("work.tmp", SYSTEM_NOT_OURS, lane=who, **rep, removed=[], kept=kept)
        else:
            lane = TR.lane_dir(Path(repo), cfg, who)
            rule = TR.ScratchRule(CI.SCRATCH_PREFIX, CI.owner_marker, PL._owner_alive)
            quiet = int(cfg.tmp.keep_failed_hours) * 3600.0  # a markerless run: left this long
            removed, kept = TR.clean_lane(
                Path(repo), lane, rule, now=CLOCK.wall(), quiet_after_s=quiet
            )
            extra = {"removed": removed, "kept": kept}
    rep = TR.report(Path(repo), cfg, who)
    return O.ok("work.tmp", lane=who, **rep, **extra)


#: Why `--clean` removes nothing when the temp root is the system's (`[tmp].allow_system`).
SYSTEM_NOT_OURS = (
    "the temp root is the system temp directory ([tmp].allow_system): shared, not ddflow's to clean"
)
