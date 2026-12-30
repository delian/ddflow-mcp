"""Reviewer bookkeeping for `review`: degraded reviewers, ordering and the empty-diff report (split out of `run.py`, r-small-files)."""

from __future__ import annotations

from typing import Any

from ...adapters.clock import DEFAULT as CLOCK
from ...services import gates as GD
from ...services import review as RV
from ...services import review_priority as RP
from .records import (
    _blocking_findings,
)


def _shed_degraded(revs, st, gate: str, cooldown_s: float, say) -> tuple[list, list]:
    """(reviewers, shed names) -- the gate's pool with reviewers a quota/exhaustion wall
    already marked (``RV.degraded_marks``) dropped, and the shed names said, in pool order
    (the next enabled cross-family reviewer serves). An unmarked reviewer is never dropped:
    it still gets one run to fail honestly before being marked.

    ``cooldown_s`` is `[review].degraded_cooldown_s`: a reviewer is shed only while its
    mark is younger than that many seconds. A mark at or past the cooldown is EXPIRED,
    so the reviewer is re-probed (and re-marked if the wall is still up) instead of shed
    forever -- a transient 429 used to permanently disable a cross-family reviewer
    (bug B066719c493). <= 0 re-probes on every review (the mark blocks no run).
    """
    degraded = {
        name: row
        for name, row in RV.active_degraded_marks(st, cooldown_s).items()
        if any(r.name == name for r in revs)
    }
    for name in sorted(degraded):
        say(f"→ shed {name}: degraded ({degraded[name].get('reason') or 'quota/exhaustion'})")
    return [r for r in revs if r.name not in degraded], sorted(degraded)


def _note_degraded(res, r, gate: str, cooldown_s: float, extra_evidence: dict, say) -> None:
    """Append the quota/exhaustion mark of one review to `extra_evidence` and SAY it, so a
    degraded reviewer is recorded and surfaced instead of silently folded into
    `unavailable` (B8efd3d1bc4). No mark for anything but a reviewer's own quota wall.

    The mark carries ``at`` (the epoch second it was written) so it can EXPIRE after
    `[review].degraded_cooldown_s` and the reviewer is re-probed (bug B066719c493)."""
    if extra_evidence is None:
        extra_evidence = {}
    if not res.degraded:
        _note_unanswered(res, r, extra_evidence)
        return
    if r.name in (extra_evidence.get("failover") or {}).get("chain", ()):
        # A priority-chain reviewer is governed by `[review].failover_cooldown_s` alone; a
        # second, longer shed mark would stop the resolver from retrying it after that.
        _note_unanswered(res, r, extra_evidence)
        return
    extra_evidence.setdefault("review_degraded", []).append(
        {
            "reviewer": r.name,
            "reason": res.degraded,
            "gate": gate,
            "model": r.model,
            "family": r.resolved_family(),
            "at": CLOCK.wall(),
        }
    )
    say(
        f"→ {r.name} quota/exhaustion ({res.degraded}): marked degraded and shed from "
        f"{gate} -- re-probed after {cooldown_s}s once the mark expires (the next enabled "
        f"cross-family reviewer serves meanwhile)"
    )


def _note_unanswered(res, r, evidence: dict) -> None:
    """Keep a reviewer that could not run (not signed in, no server, a quota inside a chain) for the
    closing report. Apart from ``review_degraded``, which the report reads too: that mark sheds the
    reviewer."""
    if res.status not in (RV.REVIEWED, RV.PARTIAL):
        why = str(res.degraded or res.reason or "")
        row = {"reviewer": r.name, "reason": " ".join(why.split())[:200]}
        evidence.setdefault("review_unanswered", []).append(row)


def _round_stop(cfg, author_model: str, revs, say, evidence: dict[str, Any]):
    """``enough(res, results)``: True once ``results`` hold `[review].enough_reviews` reviews
    from outside the author's family that reviewed EVERY chunk, so the gate's remaining
    reviewers are not called. The reviewers left out are said and recorded under
    ``round_stopped``. 0, an unknown author, a partial review, one that could not answer
    or one of the author's own family never stops the round: it then runs as before.

    A week of this project's review logs spent 240 of 264 reviewer-hours on reviewers
    called after such a review was already in (B-review-retry-exceeds-request-cut-and-
    truncates-2026-12-09); the tier is `complete`'s own (`review_tier`)."""
    need = int(cfg.review.enough_reviews or 0)
    counted: list[str] = []

    def enough(res, results) -> bool:
        # A result another reviewer completed (`retried`, folded by the failover retry)
        # is no review of every chunk by ITS reviewer, so it never counts (roborev 7325).
        if need <= 0 or not author_model or res.status != RV.REVIEWED or res.requested:
            return False
        if res.retried:
            return False
        if GD.review_tier(cfg, author_model, res.model, res.family) != "family":
            return False
        counted.append(res.reviewer)
        if len(counted) < need:
            return False
        left = [r.name for r in revs if r.name not in _ran(results, evidence)]
        if left:
            evidence["round_stopped"] = {"after": list(counted), "not_run": left, "need": need}
            say(
                f"→ round complete: {', '.join(counted)} reviewed every chunk from outside the "
                f"author's family ([review].enough_reviews = {need}); not run: {', '.join(left)}"
            )
        return True

    return enough


def _ran(results, evidence: dict[str, Any]) -> set[str]:
    """Every reviewer this round called: the ones that yielded a result, the failover chain's
    attempts before its answer, and the reviewers a lost chunk was retried on."""
    ran = {r.reviewer for r in results}
    ran.update(a.get("reviewer", "") for a in (evidence.get("failover") or {}).get("attempts", ()))
    ran.update(x.get("reviewer", "") for r in results for x in (r.retried or ()))
    return ran


#: Dispatch rank by independence tier: a reviewer OUTSIDE the author's family first, a
#: different model of the same family next, and one that establishes nothing (the
#: author's own model, or a model no map recognises) last. Falls back to the tail for a
#: tier `review_tier` never returns, so an unknown enough reviewer still runs, just last.
_TIER_RANK = {"family": 0, "model": 1, "none": 2}


def _order_cross_family_first(revs, author_model: str, cfg, say, gate: str = "") -> list:
    """`revs` ordered by the gate's reviewers: the cross-family tier first, so a slow
    same-family reviewer is not paid for before an outside-family one can serve (bug
    B19066e802f), and a reviewer that establishes nothing runs last instead of first in
    config order; then the declared `priority` (LOWER first) orders reviewers of the
    SAME tier, so a fast cross-family reviewer runs before a slow one however config
    lists them.

    Within a (tier, priority), config order survives, so order only yields when a tier
    or a priority gap makes it. When the author cannot be named here (`[agent].family`
    and the session model are both empty) `review_tier` returns `none` for every
    reviewer and priority still orders within that one tier -- a gate must not reorder
    on a guess about independence, but a declared priority is a stated preference, not a
    guess.

    When `gate` is given and `[review].gate_order` names an explicit chain for it, that
    chain names and orders the gate's reviewers directly (other reviewers are dropped by
    `failover.run_reviewers`), so this function must not reorder them or print an order
    line for excluded reviewers (bug B-review-order-line-ignores-chain). Similarly, any
    `[review].priority_default` chain keeps its declared failover order while only the
    remaining un-chained reviewers are ranked here.

    Degraded/429 reviewers are shed BEFORE this runs (`_shed_degraded`), so the cascade
    B8efd3d1bc4 dropped decides the pool's members and this only orders what remains,
    and a shed higher-priority reviewer is re-probed after its mark expires (the
    configured `[review].degraded_cooldown_s`) instead of shed forever (bug B066719c493).
    """

    def rank(r):
        return (
            _TIER_RANK.get(GD.review_tier(cfg, author_model, r.model, r.family), 2),
            r.priority,
        )

    if gate:
        rc = getattr(cfg, "review", None)
        gate_order = RP.parse_gate_order(getattr(rc, "gate_order", None))
        if gate in gate_order:
            return revs
        priority_default = list(getattr(rc, "priority_default", ()) or ())
        chain, rest = RP.order(revs, gate, default=priority_default, gate_order=gate_order)
        if chain:
            ordered = sorted(rest, key=rank) + chain
            if [r.name for r in ordered] != [r.name for r in revs]:
                say(
                    "→ order (cross-family first, then priority): "
                    + ", ".join(r.name for r in ordered)
                )
            return ordered

    ordered = sorted(revs, key=rank)
    if [r.name for r in ordered] != [r.name for r in revs]:
        say("→ order (cross-family first, then priority): " + ", ".join(r.name for r in ordered))
    return ordered


def _is_own(r, author_model: str, cfg) -> bool:
    """Is reviewer/result ``r`` the author's own weights? One test for dispatch and the pass."""
    return GD.is_author_model(r.model, author_model, cfg.agent.families)


def _drop_author_model(
    revs, author_model: str, cfg, say, unavailable: str = ""
) -> tuple[list, str]:
    """`revs` without the reviewers that ARE the author's own weights (bug B6bb635dc70,
    D-reviewer-independence-soft): the author's own model never reviews, however the id is
    spelled, so it is neither called nor can it pass the gate; a different model of the
    same family stays (tier `model`). Only a declared author model drops anything: with
    the author unknown nothing is known to be its own (other tasks decide that case).
    Returns (kept, reason): ``unavailable`` (why dispatch already has no reviewer) passes
    through; otherwise the reason is set only when the author's own model was ALL
    that was left, so the gate is unavailable and says why."""
    if not author_model or GD.family_name_of(author_model, cfg.agent.families):
        # A bare family names no weights: a same-family reviewer is tier `model`, not the author.
        return revs, unavailable
    kept = [r for r in revs if not _is_own(r, author_model, cfg)]
    if len(kept) != len(revs):
        gone = ", ".join(r.name for r in revs if r not in kept)
        say(f"→ left out (the author's own model, never its own reviewer): {gone}")
    if revs and not kept:
        return kept, (
            f"no reviewer left that is not the author's own model ({author_model}): "
            "the author never reviews itself (D-reviewer-independence-soft)"
        )
    return kept, unavailable


def _heard_first(r) -> tuple[int, int]:
    """A reviewer's rank as the identifying pass: one that heard part of the diff (REVIEWED
    or PARTIAL) outranks one that could not run (UNAVAILABLE/ERROR) -- the latter says
    nothing about the change, and naming it over a PARTIAL peer that found a finding would
    misstate coverage and hide the finding (bug B-review-worst-reviewer-misstates-coverage)."""
    return (0 if getattr(r, "status", None) in (RV.REVIEWED, RV.PARTIAL) else 1, r.status)


def _without_author_model(results, author_model: str, cfg) -> list:
    """``results`` minus the author's own model (bug B6bb635dc70): it never names the gate's
    pass. Dispatch leaves it out; this keeps a result that slipped in (a retry, a failover)
    from being named or passing the gate: when only the author's own result is left the
    list is empty and the gate is unavailable. A bare family names no weights."""
    if not author_model or GD.family_name_of(author_model, cfg.agent.families):
        return results
    return [r for r in results if not _is_own(r, author_model, cfg)]


def _same_family_other_model(tied, author_model: str, cfg) -> Any:
    """The first tied reviewer of tier `model` (the author's family, another model), else None."""
    for r in tied:
        if GD.review_tier(cfg, author_model, r.model, r.family) == "model":
            return r
    return None


def _identifying_reviewer(results, author_model: str, cfg) -> Any:
    """The review recorded as the gate's identifying pass.

    The best review is the one with the fewest outstanding problems (its status is the
    minimum of the run); when several tie -- every reviewer came back clean, the common
    case -- a reviewer from a DIFFERENT family than the author is the one named, so a
    clean cross-family review is not discarded when a same-family reviewer also ran
    clean and happened to be listed first (bug Be2bb7ea786). The author is resolved as
    `complete` resolves it (`[agent].family`, else the session model). The reviewer's
    family is resolved as `review_tier` resolves it (declared family, else its model).
    """
    best = min(results, key=_heard_first)
    tied = [r for r in results if r.status == best.status]
    cross = [r for r in tied if GD.review_tier(cfg, author_model, r.model, r.family) == "family"]
    if cross:
        return cross[0]
    # No outside-family reviewer: a different model of the author's family (tier `model`)
    # is the better witness than a model no map recognises (tier `none`).
    if sibling := _same_family_other_model(tied, author_model, cfg):
        return sibling
    # When the author cannot be named here (`[agent].family` and the session model are
    # both empty) `review_tier` returns `none` for every reviewer, so `cross` is empty
    # and the first tied reviewer would be the author's own family when the lane also
    # serves its model (bug B2e5ca93520). The author then has exactly ONE family, so
    # when the clean reviewers span two or more distinct families, name a reviewer whose
    # family differs from the tied-first one. This is a heuristic: with the author
    # unknown no choice provably names the cross-family reviewer, and `reviewer_families`
    # still carries every family so `complete` reads the cross-family panel either way
    # (bug B1a30dc3303).
    first = _fam(tied[0]) or GD.family_of(tied[0].model, cfg).strip().lower()
    fams = {_fam(r) or GD.family_of(r.model, cfg).strip().lower() for r in tied}
    fams.discard("")
    if len(fams) > 1:
        for r in tied:
            fam = _fam(r) or GD.family_of(r.model, cfg).strip().lower()
            if fam and fam != first:
                return r
    return best


def _fam(r) -> str:
    """A reviewer's family as `review_tier` resolves it: a declared family, `unknown`
    normalised to ``""`` so the model's family is consulted, stripped and lowercased."""
    fam = (getattr(r, "family", "") or "").strip().lower()
    return "" if fam == "unknown" else fam


def _failing_reviewer(results, it, gate, converging, cfg, identifying, author_model: str = ""):
    """The reviewer whose finding blocked the gate (bug B3113b1f522), else ``identifying``.
    A failed review must name the reviewer that found the blocking defect, not a clean peer
    that ranked first (or the author's own family, listed first), and must not re-purpose a
    PARTIAL reviewer as the identifying pass (which would flip the run's exit code). The
    findings `_blocking_findings` returns are the SAME objects each reviewer's ``findings``
    held (matched by identity), so the return is one of ``results`` or ``identifying``. The
    same ``author_model`` as `_gate_outcome` decides the discount (bug B7dbf432caa): a
    same-family finding discounted over a clean cross-family verdict must not make the
    same-family reviewer the named failing one on a passed gate."""
    blocking = _blocking_findings(results, it, gate, converging, cfg, author_model)[0]
    for r in results:
        if any(b is f for b in blocking for f in r.findings):
            return r
    return identifying


def _empty_diff_report(kind: str) -> tuple[str, dict[str, Any] | None]:
    """(sentence ending, evidence) for the `unavailable` of an empty diff (after leaving
    excluded files out): a delta whose commits only touched excluded files leaves a
    reviewer nothing to review, so the earlier passed/failed round stands (its outage
    noted under `unavailable_deltas` by `_keep_reviewed_round`) instead of a
    `unavailable` that replaces it (bug Be82376964f); `_keep_reviewed_round` reads the
    `review_kind` to keep it. A full review records unavailable as before."""
    if kind == "delta":
        return "; the earlier round stands.", {"review_kind": kind}
    return ". Recording UNAVAILABLE.", None
