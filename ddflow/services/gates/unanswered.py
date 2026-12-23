"""A reviewer's failure that no `ddflow review` round carries, and whether anything answered it.

A failure recorded by hand (`gate record --outcome failed`, the way a roborev verdict reaches the
standards gate) has no numbered findings, so no triage can answer it. Triage settles the round its
findings belong to and nothing else: every route that turns settled findings into a pass or an
"answered" failure asks here first (bug B-triage-passes-other-reviewers-failure)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ...config_sections.agent import AgentConfig, match_family
from ...core.weights import same_weights
from .rounds import settled_pass


def is_round(evidence: Mapping[str, Any] | None) -> bool:
    """Does this evidence belong to a `ddflow review` round, not a hand record? Findings the
    fold carried onto a hand record (`findings_carried`) belong to the round before it."""
    ev = evidence or {}
    return ("review_kind" in ev or "chunk_findings" in ev) and not ev.get("findings_carried")


def _superseded(failure, ev: Mapping[str, Any]) -> bool:
    """A finished full round answers an earlier failure of the SAME reviewer, or one that named
    no reviewer. Another reviewer's round says nothing about this one's verdict."""
    if ev.get("review_kind") != "full" or ev.get("status") != "REVIEWED":
        return False
    who = str((failure.evidence or {}).get("model") or "")
    hints = AgentConfig().families
    return not who or same_weights(
        who, str(ev.get("model") or ""), is_model=lambda m: match_family(m, hints) is not None
    )


def unanswered_failure(it, gate: str):
    """The newest hand-recorded failure of ``gate`` (a `GateRun`) that nothing answered, or None.

    Read from the history: an outage or a newer round replaces the gate's record, not the verdict.
    A pass that triage did not make, a skip, or `_superseded` answers it."""
    left = None
    for run in it.runs_of(gate) if it is not None else []:
        ev = run.evidence or {}
        if run.outcome == "failed" and not is_round(ev):
            left = run
        elif run.outcome == "skipped" or (run.outcome == "passed" and not settled_pass(run)):
            left = None
        elif left is not None and run.outcome in ("failed", "partial") and _superseded(left, ev):
            left = None
    return left


def why_unanswered(it, gate: str) -> str:
    """Which failure of ``gate`` is unanswered and what answers it, or ""."""
    run = unanswered_failure(it, gate)
    if run is None:
        return ""
    ev = run.evidence or {}
    job = (ev.get("roborev") or {}).get("job") if isinstance(ev.get("roborev"), Mapping) else None
    where = "".join(
        (
            f", roborev job {job}" if job else "",
            f", on {str(ev['reviewed_sha'])[:12]}" if ev.get("reviewed_sha") else "",
            f", at {run.at[:19]}" if run.at else "",
        )
    )
    return (
        f"the failed verdict of {ev.get('model') or 'an unnamed reviewer'} "
        f"(recorded by hand{where}) is unanswered, and it has no numbered findings a triage could "
        f"settle. If it is right, fix it, run that reviewer on the new head and record its clean "
        f"result (`ddflow gate record {it.id} {gate} --outcome passed --reviewer-model <model> "
        f"--reviewed-sha <sha> ...`); if it is wrong, the operator waives it on your probe "
        f'(`ddflow gate skip {it.id} {gate} --reason "<finding, and the probe that refutes it>"`, '
        f"which files the approval request)"
    )
