"""Review round counting from ONE fold: the item's gate history (DX-review-round-count).

Every view that names how many review rounds a gate has had must count them here, from
the same fold: the gate's recorded runs (`Item.gate_history`), never the current
`GateRecord`'s evidence. A later run replaces that evidence (a duplicate run, a hand
record, a re-claim), so a view that reads it can reset or disagree with the review
budget -- `gate status` said "1 full round" where `review triage` said "2 of 2 rounds"
for the same gate. `gate status` (its "1 full round, 2 delta rounds" line), the budget
and `review triage` ("N of cap rounds"), and `review show` all use these.
"""

from __future__ import annotations

#: In the evidence of a delta that showed only what the base branch changed in the item's files since
#: the review: those files. Such a round counts for nothing (operator, Q5ccee8fec6).
BASE_ROUND = "base_round"


def _runs(it, gate: str) -> list:
    """The gate's recorded outcomes on ``it`` (an Item or None), oldest first: its
    `gate_history`, folded once, in place of a scan of the log for each question."""
    return it.runs_of(gate) if it is not None else []


def _reviewed(r) -> bool:
    """One run IS a round: it reached a reviewer with a `status` verdict and delivered an
    outcome that could BE the review's (an unavailable, errored or refused outcome is by
    definition not it -- the record `status` was carried in, the outcome is what became
    of the run), or -- the pre-status era, carried into a re-claim or hand record -- it
    carries a declared outcome without a `status` and that outcome is none of those.
    A run with no outcome at all charges nothing (full and delta rules alike)."""
    reached = r.evidence.get("status") in ("REVIEWED", "PARTIAL")
    stale_status = r.evidence.get("status") is None
    if not reached and not stale_status:
        return False
    return r.outcome not in (None, "unavailable", "error", "refused")


def kept_copy(run) -> bool:
    """A record `api.review._keep_reviewed_round` re-emitted over an outage: a copy of an
    earlier round, no round of its own (B435bbddb18). Copies written before `round_kept`
    existed are told by `unavailable_deltas`, which only that path writes. Both are
    MARKER tests, presence not truthiness: an empty list is still the marker."""
    return "round_kept" in run.evidence or "unavailable_deltas" in run.evidence


def _settlement_marker(evidence: dict, key: str, total: str) -> bool:
    """The structured verdict/accounting object `_settle_mark` writes, never a key's presence."""
    mark = evidence.get(key)
    return isinstance(mark, dict) and all(
        type(mark.get(field)) is int and mark[field] >= 0
        for field in ("rounds", "max_rounds", total)
    )


def settled_pass(run) -> bool:
    """A triage-settled pass is no review round. Accept the historical boolean/integer-one
    ``passed_on_refutation`` and today's structured marker; every other scalar/container and
    partial dictionary counts its round. ``findings_fixed`` has no legacy scalar form."""
    evidence = run.evidence
    legacy = evidence.get("passed_on_refutation")
    return run.outcome == "passed" and (
        legacy is True
        or (type(legacy) is int and legacy == 1)
        or _settlement_marker(evidence, "passed_on_refutation", "refuted")
        or _settlement_marker(evidence, "findings_fixed", "confirmed")
    )


def full_rounds(it, gate: str) -> int:
    """Full review rounds already recorded for ``it``'s ``gate``.

    Counted from the gate's HISTORY, not its current record: a later delta, a manual
    `gate skip`/`record` or a re-claim replaces that record's evidence, and the budget
    must not reset with it. Only rounds `ddflow review` tagged `review_kind = "full"`
    count: a refused round, an errored one, an interrupted one that recorded nothing
    and a `--chunk` re-run are not (`_reviewed`); a run whose record names a verdict
    it did not reach (`status` UNAVAILABLE/ERROR) charged a round it never delivered.
    A kept copy, a settled pass, a free fix round and the free retry of a partial
    round are rounds of another run, not their own.
    """
    return sum(
        1
        for r in _runs(it, gate)
        if r.evidence.get("review_kind") == "full"
        and _reviewed(r)
        and not kept_copy(r)
        and not settled_pass(r)
        and not r.evidence.get("fix_round")
        and not r.evidence.get("retry_of_partial")
        and not r.evidence.get("round_uncharged")
    )


def delta_rounds(it, gate: str) -> int:
    """Delta rechecks already recorded for ``it``'s ``gate`` (counted from its history,
    like `full_rounds`): only ones that reached a reviewer and are a round of their
    own, with the same pre-status-era declared-outcome rule full rounds get."""
    return sum(
        1
        for r in _runs(it, gate)
        if r.evidence.get("review_kind") == "delta"
        and _reviewed(r)
        and not kept_copy(r)
        and not settled_pass(r)
        and not r.evidence.get("fix_round")
        and not r.evidence.get("retry_of_partial")
        and not r.evidence.get("round_uncharged")
        and not r.evidence.get(BASE_ROUND)
    )


def rounds_used(it, gate: str) -> int:
    """Every review round of ``gate`` the budget counts: full and delta alike."""
    return full_rounds(it, gate) + delta_rounds(it, gate)


def uncharged_rounds(it, gate: str) -> int:
    """Rounds of ``gate`` already recorded free because they reviewed too little
    (`round_uncharged`): the budget's bound on how many such rounds may stay free."""
    return sum(1 for r in _runs(it, gate) if r.evidence.get("round_uncharged"))
