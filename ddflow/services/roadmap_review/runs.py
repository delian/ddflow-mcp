"""A roadmap review's runs, read back from the log (RR-apply).

A run is recorded as a `cadence.ran` event whose ``evidence`` carries what it changed and the
digest each changed item had afterwards, so the log alone can undo it (`apply.rollback_plan`)
and no side file can drift from it. Three subjects:

* ``roadmap_review``           the deterministic pass itself (resets the cadence), with its counts and proposals;
* ``roadmap_full_review``      the agent pass: a run's findings collected (resets the full-review cadence);
* ``roadmap_review.apply``     a batch that changed items: a mechanical run, or one approved proposal;
* ``roadmap_review.rollback``  an undo, naming the run it undid.
"""

from __future__ import annotations

from typing import Any

PASS = "roadmap_review"
FULL = "roadmap_full_review"
APPLY = "roadmap_review.apply"
ROLLBACK = "roadmap_review.rollback"
SUBJECTS = (PASS, FULL, APPLY, ROLLBACK)


def runs(state) -> list[dict[str, Any]]:
    """Every recorded event of the three subjects, oldest first: ``{"subject", "at", "by",
    "result", "evidence", "run"}``."""
    out = []
    for subject in SUBJECTS:
        for r in state.cadences.get(subject, []):
            ev = r.get("evidence") if isinstance(r.get("evidence"), dict) else {}
            out.append({"subject": subject, **r, "evidence": ev, "run": str(ev.get("run", ""))})
    return sorted(out, key=lambda r: r["at"])


def rolled_back(state) -> set[str]:
    """The run ids an undo names."""
    return {
        str(r["evidence"].get("undid", ""))
        for r in state.cadences.get(ROLLBACK, [])
        if isinstance(r.get("evidence"), dict)
    }


def find(state, run_id: str) -> dict[str, Any] | None:
    """The batch event (`APPLY`) of run ``run_id``, or None."""
    for r in runs(state):
        if r["subject"] == APPLY and r["run"] == run_id:
            return r
    return None
