"""`ddflow work path|list`: the durable work directory per lane or item (RS-durable-work-dir)."""

from __future__ import annotations

from pathlib import Path

from ..core import outcome as O
from ..services import tmproot as TR
from ..services import workdir as WD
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


def work_tmp(repo: Path, *, agent: str = "") -> O.Outcome:
    """Where this lane's temporary data lives, how much it holds and the cap (TMP-root)."""
    log, cfg, _st = _load(repo, agent)
    who = cfg.agent.id or log.agent_id
    rep = TR.report(Path(repo), cfg, who)
    return O.ok("work.tmp", lane=who, **rep)
