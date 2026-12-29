"""The judgement of a lane to resume, with one re-look (LN-resume-state-truth).

A `live` refusal rests on one look at a supervisor that may have exited since: the lane is read
again and judged afresh when its entry changed or its supervisor is gone, so `spawn resume`
never refuses on a stale picture. Ports and adapters: no new port; reuses the lane registry
(`services.lanes.registry`), the clock and the ended-lane records.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..services.lanes import ended as EN
from ..services.lanes import registry as REG


def depth_of(caller: str, given: int, entries: list[REG.Entry]) -> int:
    """How deep the caller is: a live spawned lane is a worker (its registry depth), anyone else
    the depth they say they are (default 0, the top)."""
    mine = [e.depth for e in entries if caller in (e.lane, e.holder)]
    return max([given, *mine])


def judged(
    repo: Path,
    lane: str,
    e: REG.Entry,
    log: Any,
    judge: Callable[[REG.Entry, Any], tuple[list, Any]],
) -> tuple[REG.Entry, Any, list, Any] | None:
    """(entry, its end record, refusals, template) as judged now; None when the entry is gone."""

    def look(x: REG.Entry) -> tuple[REG.Entry, Any, list, Any]:
        ended = EN.ended_by_lane(log.read_all()).get(lane, ("", None))[1]
        refs, t = judge(x, ended)
        return x, ended, refs, t

    first = look(e)
    if not (first[2] and first[2][0].code == "live"):
        return first
    again = REG.read(repo, lane)
    if again is None:
        return None
    if again.to_dict() != e.to_dict() or not REG.truth(again, CLOCK.wall()).live:
        return look(again)
    return first
