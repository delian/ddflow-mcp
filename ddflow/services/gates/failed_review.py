"""A failed review gate is not a finished one (decision D-failed-review-gate, bug B85841c0846).

`merge` and `complete` refuse a review gate whose latest outcome is failed unless every
confirmed finding is followed by a later delta round that did not raise it again."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ...config import Config
from ...core import blobref as B
from ...core.model import State
from .. import logblobs as LB
from .defs import DEFAULT_GATES, GateDef, pipeline_for
from .rounds import rounds_used

#: How a blocker of `failed_review_blockers` begins; `complete` never lifts these with
#: `--force` (decision D-failed-review-gate): only the operator's `gate skip --reason` does.
FAILED_REVIEW_BLOCKER = "review gate(s) failed with findings not re-reviewed: "


def _digests_of(evidence: Mapping[str, Any]) -> set[str]:
    from .outcomes import is_triageable  # lazy: outcomes imports us back (see below)

    found = LB.full(evidence or {}).get("chunk_findings")
    if not is_triageable(found):
        return set()
    return {f["digest"] for f in found}


def _is_delta_round(ev: Mapping[str, Any]) -> bool:
    """A delta round that reached a reviewer in full and recorded what it raised itself."""
    return (
        ev.get("review_kind") == "delta" and ev.get("status") == "REVIEWED" and "delta_raised" in ev
    )


def _cleared_after_delta(runs: list, digest: str) -> bool:
    """Is ``digest`` answered: after the LAST round that raised it, did a complete delta
    round run that did not raise it again? A delta records the digests it raised itself
    (`delta_raised`); any other round that carries the finding (a full round, a hand
    record) raises it afresh and undoes an earlier clearing."""
    first = next((i for i, r in enumerate(runs) if digest in _digests_of(r.evidence)), None)
    if first is None:
        return False
    cleared = False
    for run in runs[first + 1 :]:
        ev = run.evidence or {}
        if _is_delta_round(ev):
            cleared = digest not in set(ev["delta_raised"] or [])
        elif digest in _digests_of(ev):
            cleared = False
    return cleared


def unresolved_review_failure(it, gate: str, *, confirmed_only: bool = False) -> str:
    """Why ``gate``'s FAILED outcome is still unanswered, or "" (decision
    D-failed-review-gate): a gate not failed, one whose findings were all refuted, or one
    whose every confirmed finding a later delta round did not raise again, is answered.
    Findings without a verdict, and a failure with no numbered findings (a hand record),
    are not: nothing re-reviewed them. ``confirmed_only`` looks at the confirmed findings
    alone: a hand PASS over findings nobody has triaged yet is an established way to settle
    them (B29667ba4b4), a hand PASS over a CONFIRMED defect nobody re-checked is not."""
    from .outcomes import is_triageable, triage_counts  # lazy: outcomes imports us back

    if it.gate_outcome(gate) != "failed":
        return ""
    counts = triage_counts(it, gate)
    if not confirmed_only:
        if counts is None:
            return "failed with no triaged findings on record"
        if counts["untriaged"]:
            return f"{counts['untriaged']} finding(s) without a verdict"
    mine = it.triage.get(gate, {})
    runs = it.runs_of(gate)
    # EVERY confirmed finding the gate ever recorded, not only those the latest round carries:
    # a later full round that merely did not raise one has not re-checked the fix.
    seen: dict[str, str] = {}
    for run in runs:
        found = LB.full(run.evidence or {}).get("chunk_findings")
        if isinstance(found, B.Unavailable):  # could not read back is not "no findings"
            return f"findings that cannot be read back ({found})"
        for f in found if is_triageable(found) else []:
            seen.setdefault(f["digest"], str(f.get("title") or f.get("location") or "a finding"))
    left = [
        title
        for digest, title in seen.items()
        if mine.get(digest, {}).get("verdict") == "confirmed"
        and not _cleared_after_delta(runs, digest)
    ]
    if not left:
        return ""
    return (
        f"confirmed finding(s) {', '.join(repr(t) for t in left)} have no later delta round "
        "that did not raise them"
    )


def retriage_settles_hint(it, cfg: Config, gate: str) -> str:
    """What settles a FAILED review gate whose every finding already has a verdict while its
    round budget is spent, or "" (bug B8243ea43e2).

    A round past the cap (a forced one) that re-raises findings already triaged by digest
    leaves the gate failed with nothing untriaged, so no triage ran after it and nothing
    settled it. Only another `--force` round (an operator approval) was ever named, though a
    triage of any one finding settles the gate from the recorded verdicts (passed on
    refutation, or findings fixed; a stale tree or an unfinished finding still holds it, and
    the triage says so). The hint never settles anything itself."""
    from .outcomes import triage_counts  # lazy: outcomes imports us back

    cap = cfg.review.max_rounds
    if it.gate_outcome(gate) != "failed" or cap <= 0:
        return ""
    counts = triage_counts(it, gate)
    if not counts or counts["untriaged"] or counts.get("unavailable"):
        return ""
    if (used := rounds_used(it, gate)) < cap:
        return ""
    return (
        f"every finding of {gate} already has a verdict and its review budget is spent "
        f"({used} of {cap} rounds), so a further round would add nothing: re-state one verdict "
        f"(`ddflow review triage {it.id} --gate {gate} --finding 1 --refuted|--confirmed "
        '--probe "..."`) and the gate settles from the verdicts on record. A confirmed verdict '
        "says the finding is FIXED: fix it first, and the triage names what still holds the gate"
    )


def failed_review_blockers(
    state: State,
    cfg: Config,
    item_id: str,
    defs: Mapping[str, GateDef] | None,
) -> list[str]:
    """One blocker for the review gates (any gate with a `reviewer`) of ``item_id``'s
    pipeline that are FAILED and unanswered (`unresolved_review_failure`). The operator's way past is `gate skip --reason`."""
    it = state.items.get(item_id)
    if it is None:
        return []
    rows: list[str] = []
    notes: list[str] = []
    for g in pipeline_for(it, cfg):
        gd = (defs or {}).get(g) or DEFAULT_GATES.get(g)
        if gd is None or not gd.reviewer:
            continue
        if why := unresolved_review_failure(it, g):
            rows.append(f"{g} ({why})")
            if hint := retriage_settles_hint(it, cfg, g):
                notes.append(hint)
    if not rows:
        return []
    # The re-run a refusal names must be one that actually works (B-merge-refusal-says-delta-
    # is-free-of-max-rounds): `review triage` is always allowed, a true fix round is free of
    # max_rounds only when [review].fix_round_free allows it AND it addresses every finding,
    # and a plain re-run past the cap is refused -- so name the forced re-run, never a plain
    # one review will then refuse.
    fix_hint = (
        " (a fix round that addresses every finding is free of max_rounds)"
        if cfg.review.fix_round_free
        else ""
    )
    return [
        FAILED_REVIEW_BLOCKER
        + "; ".join(rows)
        + ("".join(f". Note: {n}" for n in notes) if notes else "")
        + f". Fix, then settle each finding with `ddflow review triage {item_id} --gate <gate>` "
        f"(always allowed) and, if the code changed, re-review with `ddflow review {item_id} "
        f'--gate <gate> --force --reason "..."`{fix_hint}, or the OPERATOR records the reason '
        f"with `ddflow gate skip {item_id} <gate> --reason ...` (a merge/complete `--force` "
        "does not lift it)."
    ]
