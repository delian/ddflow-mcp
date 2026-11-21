"""The `[roadmap]` section: the periodic review of the work queue (D-roadmap-review-modes).

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from ._docs import declare, knob


def _days(v: Any) -> str:
    """A period in days: a finite number, 0 (off) or more."""
    ok = isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v) and v >= 0
    return "" if ok else "must be a finite number of days, 0 (off) or more"


@declare("roadmap")
@dataclass
class RoadmapConfig:
    """The periodic review of the work queue: phases, tasks and open bugs checked for relevance,
    dependencies, waves, duplicates, obsolescence and descriptions."""

    review_every_days: float = knob(
        7.0,
        doc="How often the DETERMINISTIC roadmap review falls due, in days (default 7, once a week; the cadence pass `roadmap_review`): `ddflow cadence`, `doctor` and the session-start text list it as due when it has not been recorded within that many days, or ever. It needs no agent: it checks the open queue for stale dependencies, out-of-date wave tags, duplicates, tasks that edit the same files with no ordering edge and the other mechanical findings. Record a run with `ddflow cadence --ran roadmap_review`. 0 turns the pass off. A `[cadence] every_days` entry named `roadmap_review` replaces this default.",
        check=_days,
    )
    full_review_every_days: float = knob(
        21.0,
        doc="How often the FULL AGENT review of every phase, task and open bug falls due, in days (default 21, every three weeks; the cadence pass `roadmap_full_review`). An agent judges relevance against the project goals and rules, descriptions, contradictions between rules and decisions, obsolete work and tasks to combine, and files its findings as PROPOSALS for the operator; it never changes the queue. Record a run with `ddflow cadence --ran roadmap_full_review`. 0 turns the pass off. A `[cadence] every_days` entry named `roadmap_full_review` replaces this default.",
        check=_days,
    )
