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


#: The classes the review may apply on its own (D-roadmap-review-modes). A copy of
#: `services.roadmap_review.classes.MECHANICAL`, which a test keeps equal: this layer may not
#: import a service.
MECHANICAL_CLASSES = ("stale_needs", "moved_globs", "exact_duplicate", "wave_restamp")


def _classes(v: Any) -> str:
    """A list of names from the closed allow-list: configuration narrows it, never extends it."""
    if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
        return "must be a list of class names"
    bad = [x for x in v if x not in MECHANICAL_CLASSES]
    return f"unknown class {bad}: the allow-list is {list(MECHANICAL_CLASSES)}" if bad else ""


def _count(v: Any) -> str:
    ok = isinstance(v, int) and not isinstance(v, bool) and v >= 0
    return "" if ok else "must be a whole number, 0 (none) or more"


@declare("roadmap")
@dataclass
class RoadmapConfig:
    """The periodic review of the work queue: phases, tasks and open bugs checked for relevance,
    dependencies, waves, duplicates, obsolescence and descriptions."""

    mode: str = knob(
        "apply-safe",
        doc="What `ddflow roadmap review run` does with its findings (default `apply-safe`). `apply-safe` APPLIES the mechanical classes of `mechanical_classes` in one atomic batch under a before-state snapshot (every changed item's digest is recorded, so `ddflow roadmap review rollback <run>` restores them exactly) and files everything else as a PROPOSAL for the operator; `propose` applies nothing and files the mechanical findings as proposals too; `off` does nothing, and the cadence pass stays due. A proposal changes the queue only through `ddflow roadmap review apply <proposal> --approval <id>`, never by this knob.",
        choices=("apply-safe", "propose", "off"),
        strictest=("off", "the review changes nothing and files nothing"),
    )
    max_mechanical: int = knob(
        200,
        doc="The most mechanical findings one `roadmap review run` applies (default 200; they go in the class order stale needs, moved globs, exact duplicates, wave tags). The rest are counted in the report and taken by the next run, so a first run over a queue with thousands of stale needs stays one reviewable batch with a bounded audit record. 0 applies none.",
        check=_count,
    )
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
    mechanical_classes: list[str] = knob(
        factory=lambda: list(MECHANICAL_CLASSES),
        doc="Which findings the roadmap review may APPLY on its own, from a CLOSED list of four: `stale_needs` (a need on a done, abandoned or missing item), `moved_globs` (a glob naming a path a recorded rename moved), `exact_duplicate` (an exact copy of an older open, unclaimed task, abandoned with its dependents re-pointed to the older) and `wave_restamp` (an out-of-date wave tag on an incomplete task). Default all four. Narrow it to apply fewer; a name outside the list is refused, so nothing that changes intent (a new dependency, a combine, a rewrite, a phase change, closing a bug) can ever be made automatic: those are proposals for the operator. [] applies nothing.",
        check=_classes,
    )
    max_proposals: int = knob(
        50,
        doc="The most findings of one kind that a roadmap review run lists as proposals (default 50). Every finding is still counted and the report says how many were cut, so a run over a queue with thousands of overlaps stays readable and bounded. 0 lists none.",
        check=_count,
    )
    check_max_bytes: int = knob(
        4_000_000,
        doc="The largest findings file `ddflow roadmap review check` reads, in bytes (default 4 MB). A larger file is refused by name instead of read, so a reviewer cannot make the check load an unbounded document. 0 means no cap.",
        check=_count,
    )
