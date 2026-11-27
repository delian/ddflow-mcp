"""`ddflow work path|list`: the durable work directory per lane or item (RS-durable-work-dir)."""

from __future__ import annotations

from pathlib import Path

from ..core import outcome as O
from ..infra import fsio as IFS
from ..infra import worktree as W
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
    ``clean`` first removes THIS lane's own leftovers (Bc79d8ff702): pytest run directories
    no live process owns, and ci scratch trees whose owner process is gone. Everything else
    stays, and is named with why."""
    log, cfg, _st = _load(repo, agent)
    who = cfg.agent.id or log.agent_id
    extra: dict = {}
    if clean and not TR.is_system(Path(repo), cfg):
        removed, kept = _clean_lane(Path(repo), TR.lane_dir(Path(repo), cfg, who))
        extra = {"removed": removed, "kept": kept}
    rep = TR.report(Path(repo), cfg, who)
    return O.ok("work.tmp", lane=who, **rep, **extra)


def _clean_lane(repo: Path, lane: Path) -> tuple[list[str], list[dict]]:
    """Remove the provable leftovers in ``lane`` (one lane's folder, never another's)."""
    removed: list[str] = []
    kept: list[dict] = []
    if not lane.is_dir():
        return removed, kept
    for d in TR.pytest_leftovers(lane):
        IFS.rmtree_owned(d)
        removed.append(str(d.relative_to(lane)))
    for d in sorted(lane.glob(f"{CI.SCRATCH_PREFIX}*")):
        if not d.is_dir() or d.is_symlink():
            continue
        alive = PL._owner_alive(d)  # the one liveness rule for ci scratch trees
        if alive is not False:
            why = "its ci run is alive" if alive else "its owner cannot be checked"
            kept.append({"name": d.name, "why": why})
            continue
        W.git(repo, "worktree", "remove", "--force", str(d))  # registered or not
        IFS.rmtree_owned(d)
        CI.owner_marker(d).unlink(missing_ok=True)
        removed.append(d.name)
    W.git(repo, "worktree", "prune")
    return removed, kept
