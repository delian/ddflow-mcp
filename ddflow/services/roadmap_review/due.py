"""When the roadmap review passes fall due (RR-pass-def, D-roadmap-review-modes).

Two cadence passes ship ENABLED as defaults, declared by the `[roadmap]` knobs and evaluated here
by the due evaluator `cadence` runs with the others:

* ``roadmap_review``       the DETERMINISTIC queue review, no agent: weekly (7 days);
* ``roadmap_full_review``  the FULL AGENT review of every phase, task and open bug: every 3 weeks.

Like every calendar pass they are timed by the log (`cadence.ran`, so a run on another machine
counts). A `[cadence] every_days` entry of the same name REPLACES the default (the calendar
evaluator already reports it), so a project that scheduled `roadmap_review=7` by hand keeps working
and is not listed twice. A due row carries ``runs``: the procedure to follow, which `ddflow cadence`
prints and the session-start text points at.

Lives here, not in `services/cadence.py`, so the whole family stays in one package. It registers
itself (`register_due`) when imported, and `api/operations.py`, the one caller of `due_all`,
imports it.
"""

from __future__ import annotations

from typing import Any

from ..cadence import register_due
from ..schedule import calendar_due

#: (pass name, the procedure a due row names). The one table: `PASS_NAMES`, the evaluator and
#: `ddflow cadence --ran` all read it.
PASSES: tuple[tuple[str, str], ...] = (
    (
        "roadmap_review",
        "the deterministic queue review: `ddflow plan lint` and `ddflow waves --check`, "
        "then fix or file what they report (`ddflow roadmap review run` once it lands)",
    ),
    (
        "roadmap_full_review",
        "the full agent review of every phase, task and open bug: read-only reviewers "
        "file PROPOSALS, never queue edits (decision D-roadmap-review-modes)",
    ),
)
PASS_NAMES = tuple(name for name, _runs in PASSES)


def periods(cfg) -> dict[str, float]:
    """Each enabled pass's period in days (a period of 0 is off). Spelt out so the knobs stay
    readable by the dead-knob scan."""
    r = cfg.roadmap
    every = {
        "roadmap_review": float(r.review_every_days),
        "roadmap_full_review": float(r.full_review_every_days),
    }
    return {name: days for name, days in every.items() if days > 0}


def due(ctx) -> list[dict[str, Any]]:
    """`cadence` evaluator: the roadmap passes not recorded as run within their period, or
    ever, except a name the `[cadence] every_days` calendar already covers."""
    mine = {n: d for n, d in periods(ctx.cfg).items() if n not in ctx.calendar}
    rows = calendar_due(ctx.st, mine, ctx.now)
    runs = dict(PASSES)
    for row in rows:
        row["runs"] = runs[row["cadence"]]
    return rows


register_due("roadmap", due)
