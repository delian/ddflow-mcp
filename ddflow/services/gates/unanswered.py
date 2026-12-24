"""A reviewer's failure that no `ddflow review` round carries, and whether anything answered it.

A failure recorded by hand (`gate record --outcome failed`, the way a roborev verdict reaches the
standards gate) has no numbered findings, so no triage can answer it. Triage settles the round its
findings belong to and nothing else: every route that turns settled findings into a pass or an
"answered" failure asks here first (bug B-triage-passes-other-reviewers-failure)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ...config_sections.agent import AgentConfig, match_family
from ...core.digest import MARKER
from ...core.weights import same_weights
from .rounds import settled_pass


def is_round(evidence: Mapping[str, Any] | None) -> bool:
    """Does this evidence belong to a `ddflow review` round, not a hand record? Findings the
    fold carried onto a hand record (`findings_carried`) belong to the round before it."""
    ev = evidence or {}
    return ("review_kind" in ev or "chunk_findings" in ev) and not ev.get("findings_carried")


def _model(evidence: Mapping[str, Any] | None) -> str:
    return str((evidence or {}).get("model") or "")


def _same_reviewer(one: str, other: str) -> bool:
    """Do the two ids name one reviewer? An id the log masked could be anybody: never."""
    if MARKER.search(one) or MARKER.search(other):
        return False
    hints = AgentConfig().families
    return one == other or same_weights(
        one, other, is_model=lambda m: match_family(m, hints) is not None
    )


def unanswered_failures(it, gate: str) -> list:
    """The hand-recorded failures of ``gate`` (`GateRun`s, oldest first) that nothing answered,
    at most one per reviewer.

    Read from the history: an outage or a newer round replaces the gate's record, not the verdict.
    A pass that triage did not make, or a skip, answers them all. A newer failure replaces the
    same reviewer's older one, and a finished full round answers its own reviewer's failure and
    one that named no reviewer. Another reviewer's verdict or round answers nothing here."""
    left: list = []
    for run in it.runs_of(gate) if it is not None else []:
        ev = run.evidence or {}
        who = _model(ev)
        if run.outcome == "skipped" or (run.outcome == "passed" and not settled_pass(run)):
            left = []
        elif run.outcome == "failed" and not is_round(ev):
            left = [r for r in left if not _same_reviewer(_model(r.evidence), who)] + [run]
        elif ev.get("review_kind") == "full" and ev.get("status") == "REVIEWED":
            left = [r for r in left if (m := _model(r.evidence)) and not _same_reviewer(m, who)]
    return left


def _named(run) -> str:
    ev = run.evidence or {}
    job = ev["roborev"].get("job") if isinstance(ev.get("roborev"), Mapping) else None
    return (
        (_model(ev) or "an unnamed reviewer")
        + (f", roborev job {job}" if job else "")
        + (f", on {str(ev['reviewed_sha'])[:12]}" if ev.get("reviewed_sha") else "")
        + (f", at {run.at[:19]}" if run.at else "")
    )


def why_unanswered(it, gate: str) -> str:
    """Which failures of ``gate`` are unanswered and what answers them, or ""."""
    left = unanswered_failures(it, gate)
    if not left:
        return ""
    newest = {_model(run.evidence): run for run in left}  # masked ids read alike: one line each
    names = "; ".join(map(_named, newest.values()))
    return (
        f"a failed verdict recorded by hand is unanswered ({names}), and it "
        f"has no numbered findings a triage could settle. If it is right, fix it, run that "
        f"reviewer on the new head and record its clean result (`ddflow gate record {it.id} {gate} "
        f"--outcome passed --reviewer-model <model> --reviewed-sha <sha> ...`); if it is wrong, "
        f"the operator waives it on your probe (`ddflow gate skip {it.id} {gate} --reason "
        f'"<finding, and the probe that refutes it>"`, which files the approval request)'
    )


def settled_over_failure(it, gate: str) -> str:
    """`why_unanswered` for a gate whose recorded PASS came from triage, or "": such a pass,
    recorded before triage asked, answered nothing. Read, never rewritten, so an open item is
    held and a finished one keeps its record."""
    runs = it.runs_of(gate) if it is not None else []
    return why_unanswered(it, gate) if runs and settled_pass(runs[-1]) else ""
