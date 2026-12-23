"""What `ddflow metrics queue` needs from the API layer: the plan and the changes since a time.

The changes come from the `ddflow delta` section builders (progress and bugs), so "completed",
"merged" or "fixed" means here what it means there.

Ports and adapters: no new port; `services.metrics.queue` receives the result as data.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ...core import clock
from .._base import events_or_read
from ..knowledge.bug_list import BUG_SEVERITIES
from ..knowledge.bug_tasks import _needs_fix_task
from .delta import _OneRead, _parse_since
from .delta_sections import DeltaContext, _bugs, _ids, _progress, _severity


def queue_inputs(
    repo: Path, log: Any, cfg: Any, st: Any, since: str, now: float, agent: str
) -> dict[str, Any]:
    """``events``, ``plan``, ``unfiled`` and ``changes`` for the queue view. The events are the ones the
    state was folded from: the log is not parsed again for each of them.
    ``since``: a duration back or a date or time, default ``[delta].coordinator_since``;
    ``ValueError`` when it is neither or in the future."""
    start = _parse_since(since or cfg.delta.coordinator_since, now)
    one = _OneRead(log)
    one._events = events_or_read(log, st)
    ctx = DeltaContext(repo=repo, log=one, cfg=cfg, st=st, now=now, since=start, agent=agent)
    progress, bugs = _progress(ctx).data, _bugs(ctx).data
    return {
        "events": ctx.events,
        "plan": ctx.plan,
        # worst first, the delta report's order and bucket for a bug
        "severities": (*reversed(BUG_SEVERITIES), "unspecified"),
        "severity": _severity,
        "unfiled": frozenset(
            b.id for b in st.bugs.values() if b.open and _needs_fix_task(st, b, cfg)
        ),
        "changes": {
            "since": clock.iso_at(start, timespec="seconds"),
            "added": _ids(ctx.recent, ("task.added",)),
            "claimed": progress["claimed"],
            "merged": progress["merged"],
            "completed": progress["completed"],
            "bugs_filed": [r["id"] for r in bugs["new"]],
            "bugs_fixed": bugs["fixed"],
        },
    }
