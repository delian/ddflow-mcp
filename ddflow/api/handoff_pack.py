"""`ddflow handoff`: the handoff pack, derived from the log, read-only (DX-handoff-pack)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..core import outcome as O
from ..services import handoff_pack as HP
from ..services import schedule as SC
from ..services import suitelock as SL
from ..services import transcripts as TR
from ._base import _load
from .lifecycle.planning import plan_for

#: The agent the plan is computed for: nobody, so every live lease is another lane's.
NOBODY = "\0lanes"


def handoff(repo: Path, *, agent: str = "", now: float | None = None) -> O.Outcome:
    """The pack and its one-screen text; ``handoff`` holds the sections, ``text`` the render."""
    log, cfg, st = _load(repo, agent)
    at = CLOCK.wall() if now is None else now
    events = log.read_all()
    plan = plan_for(Path(repo), log, cfg, st, purpose="view", agent=NOBODY, now=at, events=events)
    defs = [d.row() for d in SC.definitions(Path(repo), cfg, st).jobs.values()]
    suites, _queued = SL.running(cfg, now=at)
    reader = TR.reader(cfg, Path(repo)) if cfg.handoff_pack.transcript_fallback else None
    pack: dict[str, Any] = HP.build(
        events,
        st,
        cfg,
        at,
        plan,
        schedules=defs,
        suites=suites,
        transcript_reader=reader,
        repo=Path(repo),
    )
    return O.ok("handoff", handoff=pack, text=HP.render(pack, at))
