"""`ddflow coordinator-report`: the use case (AA-coordinator-report).

Loads the log once, builds the delta context and hands the delta section builders to
`services/lanes/report.py`, which owns what the report says and how it is cut.

Ports and adapters: no new port. Reused: `adapters.clock` (now), `api._base._load` (the log, the
config, the folded state) and, through the service, git for the stale-gate and landing reads.
New: this use case, the service and the declared surface `surfaces/declared/lanes_report.py`.
"""

from __future__ import annotations

from pathlib import Path

from ...adapters.clock import DEFAULT as CLOCK
from ...core import outcome as O
from ...services.lanes import report as LR
from .._base import _load
from .delta import _OneRead, _parse_since
from .delta_sections import DeltaContext, _approvals, _bugs, _lanes, _main

VERB = "coordinator-report"


def coordinator_report(
    repo: Path,
    *,
    since: str = "",
    rows: int = 0,
    lines: int = 0,
    items: str = "",
    merges: int = 0,
    agent: str = "",
) -> O.Outcome:
    """The hourly check as data and text. ``rows``: most rows per part and running items
    inspected (0: ``[delta].rows``); ``lines``: most lines of text (0: `[delta].coordinator_lines`).
    ``items``: comma-separated ids to list with their state, gate step, holder, heartbeat and last
    merge; ``merges``: the last N merges instead of the window's (0: the window's).
    Read-only: writes no event."""
    log, cfg, st = _load(repo, agent)
    now = CLOCK.wall()
    try:
        start = _parse_since(since or cfg.delta.coordinator_since, now)
    except ValueError as exc:
        return O.failed(VERB, str(exc))
    ctx = DeltaContext(
        repo=repo, log=_OneRead(log), cfg=cfg, st=st, now=now, since=start, agent=agent
    )
    parts = {"lanes": _lanes, "main": _main, "approvals": _approvals, "bugs": _bugs}
    cap = max(rows or cfg.delta.rows, 1)
    chosen = [i.strip() for i in items.split(",") if i.strip()]
    data = LR.collect(ctx, parts, cap, chosen, max(merges, 0))
    data["text"] = LR.render(data, max(lines or cfg.delta.coordinator_lines, 1), cap)
    return O.ok(VERB, **data)
