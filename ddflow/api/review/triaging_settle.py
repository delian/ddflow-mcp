"""How a triage settles findings after the round cap (split out of `triaging.py`, r-small-files)."""

from __future__ import annotations

from typing import Any

from ...core import outcome as O
from ...services import gates as GD
from ...services import logblobs as LB
from ...services.gates.failed_review import _complete_full_review, _findings_payload
from ...services.gates.outcomes import _review_evidence
from ...services.gates.rounds import rounds_used as _rounds_used
from ...services.gates.unanswered import is_round, why_unanswered
from .records import _unrechecked_confirmed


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


def _record_settled(log, cfg, it, gate: str, evidence: dict[str, Any], by: str) -> None:
    """Record ``gate`` passed on its settled triage, credited to ``by``, the round's reviewer.
    The tree is the one held now, which triage has compared with the round's content."""
    evidence = {k: v for k, v in evidence.items() if k != "reviewed_tree"}
    GD.record(log, cfg, it.id, gate, "passed", reason="", evidence=evidence, by=by)


def _record_refutation_pass(log, cfg, it, gate: str, rec, counts: dict[str, int]) -> None:
    """Record ``gate``'s failed round ``rec`` passed ON REFUTATION, each probe as evidence."""
    mine = it.triage.get(gate, {})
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
            "rounds": _rounds_used(it, gate),
            "max_rounds": cfg.review.max_rounds,
            "refutations": refutations,
        }
    }
    _record_settled(log, cfg, it, gate, {**(rec.evidence or {}), **mark}, rec.by)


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
    by = rec.by if rec is not None else ""
    _record_settled(log, cfg, it, gate, {**recorded, **mark}, by)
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
    if other := why_unanswered(it, gate):  # triage answers its own round, no other verdict
        return f"{gate} stays {rec.outcome if rec is not None else 'failed'}: {other}"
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
    evidence = _review_evidence(it, gate)
    # Credited to the reviewer of the settled round: a later hand record names somebody else.
    hand = rec is None or not is_round(rec.evidence)
    by = str(evidence.get("model") or "") if hand else rec.by
    _record_settled(log, cfg, it, gate, {**evidence, **mark}, by)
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


def _delta_waits_for_unchanged(rec, counts: dict[str, int]) -> bool:
    """Whether immediate refutation settlement would steal a delta's recorded outcome."""
    return (rec.evidence or {}).get("review_kind") == "delta" and not counts.get("confirmed")


def _hold_shape(ev: dict[str, Any]) -> bool:
    """Is ``ev`` the record of a clean delta an untriaged earlier finding held (``_hold``)?
    New records carry the `held_pass` marker; one written before it existed has the same
    shape without it: a delta REVIEWED with no finding of its own can end `failed` only
    through `_hold`, so `_held_and_settled` releases both (flag first, since the marker
    says the review was clean; with neither, the shape is false)."""
    if ev.get("held_pass") is True:
        return True
    return (
        ev.get("review_kind") == "delta"
        and ev.get("status") == "REVIEWED"
        and not ev.get("delta_findings")
    )


def _held_and_settled(it, gate: str) -> dict[str, int] | None:
    """The gate's triage counts when its `failed` is ONLY the hold of a clean delta over
    untriaged earlier findings (`_hold`), with every finding settled since; None otherwise.
    The hold's promise -- "the next clean delta then passes" -- is kept without new commits
    only for that shape: nothing changed since the reviewed head means the reviewer already
    saw everything a pass would ride on (B10ad449deb)."""
    if it is None:
        return None
    rec = it.gates.get(gate)
    if rec is None or rec.outcome != "failed" or not _hold_shape(dict(rec.evidence or {})):
        return None
    counts = GD.triage_counts(it, gate) or {}
    if not counts.get("findings") or counts.get("untriaged"):
        return None
    return counts


def _why_outcome(log, cfg, it, gate: str, how: str, why: str, sargs: dict[str, Any]) -> O.Outcome:
    """The refusal `why` of a review that will not run, as its outcome: an unchanged delta
    re-evaluates the gate (`_unchanged_delta`); every other why is refused, which is exit 3
    unless `_scope` named it exit 2 (nothing to review)."""
    if sargs.get("unchanged_delta"):
        return _unchanged_delta(log, cfg, it, gate, how, why)
    return O.Outcome(
        kind="review",
        data={
            "id": sargs.get("item", ""),
            "gate": gate,
            "outcome": "",
            "findings": [],
            "how": how,
            "text": why,
        },
        exit=sargs.get("refusal_exit", O.REFUSED),
        reason=why,
    )


def _dropped_unrechecked(it, gate: str) -> list[tuple[str, str]]:
    """Unchecked confirmed findings (`_unrechecked_confirmed`) the gate's LATEST record no
    longer carries -- a later round reviewed the tree and did not raise them again. Only a
    delta asked for over a tree unchanged since the reviewed head gets here (their fix IS that
    head). A finding the latest record still carries raises no fix at all, so it is left out:
    releasing it would merge an unfixed defect. Returns the list only when EVERY unchecked
    confirmed finding was dropped; a mix (one dropped, another still carried) releases nothing."""
    unrechecked, unreadable = _unrechecked_confirmed(it, gate)
    if unreadable or not unrechecked:
        return []
    rec = it.gates.get(gate)
    evidence = (rec.evidence or {}) if rec is not None else {}
    if (
        rec is None
        or rec.outcome not in ("failed", "passed")
        or not _complete_full_review(evidence, it.runs_of(gate))
    ):
        return []
    found = _findings_payload(evidence)
    if found is None:
        return []  # no readable verdict payload is not an explicit clean review
    carried = {f["digest"] for f in found}
    dropped = [(d, fam) for d, fam in unrechecked if d not in carried]
    return dropped if len(dropped) == len(unrechecked) else []


def _unchanged_delta(log, cfg, it, gate: str, how: str, why: str) -> O.Outcome:
    """A delta over a tree unchanged since the reviewed head (B10ad449deb): no reviewer
    has anything new to see, so no round runs and none counts. The gate re-evaluates
    instead: a held pass over now-settled findings is released as passed; a failed gate
    over a CONFIRMED finding whose fix is at that reviewed head is released too, because
    the delta that would re-check the fix is empty (B-tk-delta-round-empty); anything else
    stays as recorded, and the answer says which."""
    other = why_unanswered(it, gate)
    counts = None if other else _held_and_settled(it, gate)
    if counts is not None:
        return _release_settled(log, cfg, it, gate, how, why, counts)
    rec = it.gates.get(gate) if it is not None else None
    stays = rec.outcome if rec is not None else "unreviewed"
    counts = GD.triage_counts(it, gate) or {} if it is not None else {}
    dropped = _dropped_unrechecked(it, gate) if it is not None and not other else []
    # B-tk-delta-round-empty: a FAILED gate -- or a clean PASS whose historical confirmed
    # finding still blocks merge -- over a CONFIRMED finding whose fix is now AT the reviewed
    # head. `_delta_scope` already said nothing changed since that head, so its complete full
    # review answers exactly the dropped digests; a delta round that re-checks the fix is
    # impossible because the fix IS that head. Untriaged findings still need triage, and no
    # unavailable/partial/no-response record can produce this resolution.
    if (
        rec is not None
        and rec.outcome in ("failed", "passed")
        and dropped
        and not counts.get("untriaged")
    ):
        fix_counts = dict(counts)
        # name the released CONFIRMED findings (the dropped list), not triage_counts' latest-
        # record count: the pass is emitted because those findings were fixed, and reading 0
        # would be a vacuous "0 confirmed" record (roborev job 4647).
        fix_counts["confirmed"] = len(dropped)
        if not fix_counts.get("findings"):
            fix_counts["findings"] = len(dropped)
        return _release_settled(
            log,
            cfg,
            it,
            gate,
            how,
            why,
            fix_counts,
            resolved=[digest for digest, _family in dropped],
        )
    tag = f"{it.id}.{gate}" if it is not None else gate
    reason = f"{why} No round was counted; {tag} stays {stays}."
    if other:
        reason += f" There, {other}."
    untriaged = counts.get("untriaged", 0)
    if untriaged:
        reason += (
            f" {untriaged} earlier finding(s) still have no triage verdict: `ddflow review "
            "triage` settles each."
        )
    return O.Outcome(
        kind="review",
        data={
            "id": getattr(it, "id", ""),
            "gate": gate,
            "outcome": "",
            "findings": [],
            "how": how,
            "text": reason,
        },
        exit=O.REFUSED,
        reason=reason,
    )
