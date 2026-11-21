"""`ddflow roadmap review`: the periodic review of the work queue (RR-lint, RR-check, RR-apply).

One entry, `review`, with an operation (`action`): today `lint` -- READ-ONLY: it folds the queue,
runs the findings engine (`services.roadmap_review.lint`) and returns the classified report. It
writes nothing; the MECHANICAL classes it names are applied by a later operation under a snapshot,
and every other finding is a proposal for the operator (decision D-roadmap-review-modes).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..core import outcome as O
from ..services.roadmap_review import lint as L
from ._base import _load

KIND = "roadmap.review"
#: The operations, in help order. Extended by the RR tasks that add them.
OPS = ("lint",)


def review(repo: Path, args: dict[str, Any], agent: str = "") -> O.Outcome:
    """Run one roadmap review operation (``args["action"]``, default `lint`)."""
    op = args.get("action") or "lint"
    if op not in OPS:
        return O.refused(KIND, f"unknown roadmap review operation {op!r}: one of {', '.join(OPS)}")
    raw = args.get("limit")
    limit = raw
    if raw is not None:
        whole = isinstance(raw, int) and not isinstance(raw, bool)
        if isinstance(raw, str) and re.fullmatch(r"-?[0-9]{1,9}", raw.strip()):
            limit, whole = int(raw), True
        if not whole:
            return O.refused(KIND, f"limit must be a whole number of rows, got {raw!r}")
    if limit is not None and limit < 0:
        return O.refused(KIND, f"limit must be 0 (all rows) or more, got {limit}")
    _log, cfg, st = _load(repo, agent)
    report = L.lint_state(st, cfg)
    if not report.items:
        return O.nothing(KIND, "no live work to review", **report.as_dict())
    by = report.by_class
    reason = (
        f"{report.items} open item(s): {by['mechanical']} mechanical finding(s) "
        f"(applied by a later operation, never by lint), {by['proposal']} proposal(s), "
        f"{by['skipped']} skipped"
    )
    data = {**report.as_dict(), "action": op, "limit": limit}
    return O.Outcome(kind=KIND, data=data, exit=O.OK, reason=reason)
