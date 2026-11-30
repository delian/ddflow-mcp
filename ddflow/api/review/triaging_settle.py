"""How a triage settles findings after the round cap (split out of `triaging.py`, r-small-files)."""

from __future__ import annotations

from typing import Any

from ...core import outcome as O
from ...services import gates as GD
from ...services import logblobs as LB
from ...services.gates.outcomes import _review_evidence
from ...services.gates.rounds import rounds_used as _rounds_used
from .._base import _load


def _confirmed_files(it, gate: str) -> set[str]:
    """The files a gate's CONFIRMED findings cite (their fix locations): a confirmed finding
    was fixed, so a tree move confined to these files is the fix (B-review-round-budget-
    no-fix-path), whereas a move outside them is unreviewed content (B835d22b138)."""
    files: set[str] = set()
    for verdict in (it.triage.get(gate, {}) if it is not None else {}).values():
        if verdict.get("verdict") != "confirmed":
            continue
        loc = (verdict.get("location") or "").split(":", 1)[0].strip()
        if loc:
            files.add(str(loc))
    return files


def _movement_is_confirmed_fix(
    counts: dict[str, int], moved: list[str] | None, it, gate: str
) -> bool:
    """Whether a stale tree is explained by the confirmed findings' fixes: at least one
    confirmed finding, and every moved file is cited by a confirmed finding. A refuted
    finding's file that also moved is NOT a confirmed fix's, so it keeps the stale block
    (fail closed); an all-refuted round has no confirmed files and never counts. A `moved`
    of None (no `reviewed_paths` on the round, so the moved set cannot be compared) is not
    a verified fix either: cannot compare, so the stale block stays (fail closed)."""
    if not counts.get("confirmed") or not moved:
        return False
    confirmed = _confirmed_files(it, gate)
    return bool(confirmed) and not (set(moved) - confirmed)


def _settle_mark(counts: dict[str, int], used: int, cap: int) -> dict[str, Any]:
    """The evidence of a pass recorded from settled triage (D-unify 5): passed ON
    REFUTATION, flagged, when a finding was refuted; `findings_fixed` when every one was
    confirmed -- never in `gate list --refuted` (B1396d7bd55). `rounds.settled_pass` keeps
    either off the round count."""
    rounds = {"rounds": used, "max_rounds": cap}
    refuted = counts.get("refuted", 0)
    return (
        {
            "passed_on_refutation": {
                "refuted": refuted,
                "confirmed": counts.get("confirmed", 0),
                **rounds,
            }
        }
        if refuted
        else {"findings_fixed": {"confirmed": counts.get("confirmed", 0), **rounds}}
    )


def _release_settled(
    log,
    cfg,
    it,
    gate: str,
    how: str,
    why: str,
    counts: dict[str, int],
    resolved: list[str] | None = None,
) -> O.Outcome:
    """Record a settled-triage pass without a redundant reviewer round.

    ``resolved`` names only the confirmed digests answered by unchanged-delta adjudication
    at this full review's exact head. It is resolution evidence, not reviewer evidence.
    """
    rec = it.gates.get(gate) if it is not None else None
    recorded = (rec.evidence or {}) if rec is not None else {}
    mark = _settle_mark(counts, _rounds_used(it, gate), cfg.review.max_rounds)
    if resolved:
        mark["unchanged_delta_fixed"] = {
            "reviewed_head": recorded.get("reviewed_head"),
            "digests": resolved,
        }
    GD.record(
        log,
        cfg,
        it.id,
        gate,
        "passed",
        reason="",
        evidence={**recorded, **mark},
        by=rec.by if rec is not None else "",
    )
    flag = "ON REFUTATION (flagged)" if counts.get("refuted") else "(findings fixed)"
    tag = f"{it.id}.{gate}" if it is not None else gate
    text = (
        f"{why} No round was counted: recorded {tag} = passed {flag}: every one of the "
        f"{counts.get('findings', 0)} finding(s) has a verdict with its probe "
        f"({counts.get('refuted', 0)} refuted, {counts.get('confirmed', 0)} confirmed)"
    )
    return O.ok(
        "review",
        id=getattr(it, "id", ""),
        gate=gate,
        outcome="passed",
        findings=[],
        how=how,
        text=text,
    )


def _settle_after_cap(
    log,
    cfg,
    it,
    gate: str,
    counts: dict[str, int],
    *,
    stale: str = "",
    moved: list[str] | None = None,
) -> str:
    """What the triage means for a gate whose review budget is spent (decision
    D-gate-economy 2, D-unify 5): "" while rounds remain (a re-review settles it).

    Once `[review].max_rounds` rounds are used and EVERY finding on the gate's record
    has a verdict with its probe, the gate is recorded passed ON REFUTATION: the
    review's own evidence and reviewer, plus `passed_on_refutation` (the refuted and
    confirmed counts and the rounds), which gate status shows so the operator can
    spot-check it. A finding still without a verdict holds the gate where it is, and the
    answer says how to finish: settle it, or ask the operator for one more round."""
    cap = cfg.review.max_rounds
    used = _rounds_used(it, gate)
    rec = it.gates.get(gate)
    if cap <= 0 or used < cap or (rec is not None and rec.outcome == "passed"):
        return ""
    if stale and not _movement_is_confirmed_fix(counts, moved, it, gate):
        # A stale round blocks a pass unless the moved tree is exactly the confirmed
        # findings' fixes (B-review-round-budget-no-fix-path): a pure refutation says the
        # reviewed tree is fine as it is, so it must be the tree the item holds now
        # (B835d22b138), and a refuted finding's file that moved for its own reason is
        # unreviewed content even with a sibling confirmed fix. When the relax applies, the
        # settle below records it (`findings_fixed`, or `passed_on_refutation` for a mixed
        # set) instead of leaving a gate with no path once its budget is spent. Confirmed
        # findings still hold the gate until every finding has a verdict (the untriaged
        # check just below).
        return f"{gate} stays {rec.outcome if rec is not None else 'failed'}: {stale}"
    if counts.get("untriaged", 1):
        return (
            f"the review budget is spent ({used} of {cap} rounds) and "
            f"{counts.get('untriaged')} finding(s) have no verdict: settle each with `ddflow "
            f"review triage`, and the gate is recorded passed on refutation; one you cannot "
            f'settle goes to the operator (`ddflow review {it.id} --gate {gate} --force --reason "..."` '
            "is theirs to grant)"
        )
    # D-unify 5 flags a pass on REFUTATION. A gate whose every finding was confirmed (and
    # fixed) is a fix: passed, shown as fixed, never in `gate list --refuted` (B1396d7bd55).
    refuted = counts["refuted"]
    mark = _settle_mark(counts, used, cap)
    GD.record(
        log,
        cfg,
        it.id,
        gate,
        "passed",
        by=rec.by if rec is not None else "",
        reason="",
        evidence={**_review_evidence(it, gate), **mark},
    )
    verdicts = (
        f"every one of the {counts['findings']} finding(s) has a verdict with its probe "
        f"({refuted} refuted, {counts['confirmed']} confirmed) after {used} of {cap} review rounds"
    )
    if not refuted:
        return f"recorded {it.id}.{gate} = passed (findings fixed): {verdicts}"
    return f"recorded {it.id}.{gate} = passed ON REFUTATION (flagged): {verdicts}"


def _revoke_refutation_pass(log, cfg, st, item: str, gate: str, mirrored, verdict: str) -> str:
    """Re-triaging a finding to CONFIRMED after ``gate`` passed on refutation revives a
    confirmed, unfixed defect the pass no longer covers, so the pass is revoked: the gate is
    re-recorded failed with its `passed_on_refutation` flag dropped (bug B31e91454f8). One
    line per revoked gate, or "".

    ``st`` is the state as folded in `triage` BEFORE `_settle_chain` runs: it excludes any
    pass that settle may record in this same call. That is the desired read — a pass recorded
    by this very call already accounts for the just-confirmed finding — so do not re-load the
    state after settling here."""
    if verdict != "confirmed":
        return ""
    parts: list[str] = []
    for g in (gate, *(mirrored or [])):
        it = st.items.get(item)
        rec = it.gates.get(g) if it is not None else None
        if rec is None or rec.outcome != "passed":
            continue
        flag = (rec.evidence or {}).get("passed_on_refutation")
        if not isinstance(flag, dict):
            continue
        live = GD.triage_counts(it, g) or {}
        # Skip a gate whose confirmed count did NOT grow: the pass already accounted for
        # it. triage_counts is per gate, and a mirrored finding counted only for the
        # primary gate leaves the mirror's count below the snapshot, so the mirror keeps
        # its pass while the primary (whose count grew) revokes below.
        if live.get("confirmed", 0) <= int(flag.get("confirmed", 0)):
            continue
        ev = {k: v for k, v in (rec.evidence or {}).items() if k != "passed_on_refutation"}
        GD.record(
            log,
            cfg,
            item,
            g,
            "failed",
            reason="a finding was re-triaged confirmed over the refutation pass",
            evidence=ev,
            by=rec.by,
        )
        parts.append(f"{item}.{g} reverted to failed: {live['confirmed']} confirmed finding(s)")
    return "\n".join(parts)


def _pass_on_refutation(
    repo, item: str, gate: str, mirrored: list[str], agent: str, text: str, passed: bool
) -> tuple[str, bool]:
    """Apply the former review_settle wrapper exactly once after the core triage."""
    # Local import: triaging imports this module's settlement helpers during startup.
    from .triaging import reviewed_other_tree

    for g in (gate, *(mirrored or [])):
        log, cfg, st = _load(repo, agent)
        it = st.items.get(item)
        rec = it.gates.get(g) if it else None
        if rec is None or rec.outcome != "failed" or not cfg.review.settle_all_refuted:
            continue
        counts = GD.triage_counts(it, g) or {}
        if counts.get("untriaged", 1) or not counts.get("refuted"):
            continue
        if GD.unresolved_review_failure(it, g, confirmed_only=True):
            continue
        if stale := reviewed_other_tree(repo, cfg, st, item, g):
            if stale not in text:
                text = f"{text}\n{g} stays {rec.outcome}: {stale}"
            continue
        mine = it.triage.get(g, {})
        found = LB.full(rec.evidence or {}).get("chunk_findings") or []
        refutations = [
            {"finding": n, "digest": f["digest"], "probe": mine[f["digest"]].get("probe", "")}
            for n, f in enumerate(found, 1)
            if mine.get(f["digest"], {}).get("verdict") == "refuted"
        ]
        mark = {
            "passed_on_refutation": {
                "refuted": counts["refuted"],
                "confirmed": counts["confirmed"],
                "rounds": _rounds_used(it, g),
                "max_rounds": cfg.review.max_rounds,
                "refutations": refutations,
            }
        }
        GD.record(
            log,
            cfg,
            item,
            g,
            "passed",
            reason="",
            evidence={**(rec.evidence or {}), **mark},
            by=rec.by,
        )
        text = (
            f"{text}\nrecorded {item}.{g} = passed ON REFUTATION (flagged): "
            f"{counts['refuted']} refuted, {counts['confirmed']} confirmed (fixed); "
            f"no hand-recording needed"
        )
        if g == gate:
            passed = True
    return text, passed
