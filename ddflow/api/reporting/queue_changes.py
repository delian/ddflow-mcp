"""What `ddflow metrics queue` needs from the API layer: the plan and the changes since a time.

The changes come from the `ddflow delta` section builders (progress and bugs), so "completed",
"merged" or "fixed" means here what it means there.

Ports and adapters: no new port; `services.metrics.queue` receives the result as data.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .delta import _OneRead, _parse_since
from .delta_sections import DeltaContext, _bugs, _ids, _progress


def queue_inputs(
    repo: Path, log: Any, cfg: Any, st: Any, since: str, now: float, agent: str
) -> dict[str, Any]:
    """``plan`` and ``changes`` for the queue view. ``since``: a duration back or a date or
    time, default ``[delta].coordinator_since``; ``ValueError`` when it is neither or in the
    future."""
    start = _parse_since(since or cfg.delta.coordinator_since, now)
    ctx = DeltaContext(
        repo=repo, log=_OneRead(log), cfg=cfg, st=st, now=now, since=start, agent=agent
    )
    progress, bugs = _progress(ctx).data, _bugs(ctx).data
    return {
        "plan": ctx.plan,
        "changes": {
            "since": since or cfg.delta.coordinator_since,
            "added": _ids(ctx.recent, ("task.added",)),
            "claimed": progress["claimed"],
            "merged": progress["merged"],
            "completed": progress["completed"],
            "bugs_filed": [r["id"] for r in bugs["new"]],
            "bugs_fixed": bugs["fixed"],
        },
    }
