"""A failed review gate is not a finished one (decision D-failed-review-gate, bug B85841c0846).

`merge` and `complete` refuse a review gate whose latest outcome is failed unless every
confirmed finding is followed by a later delta round that did not raise it again. Since
B5280e03da1 (decision D-review-triage-r3) the block follows the confirmed FINDING, not the gate's
outcome: a review gate that reads passed or partial while a confirmed finding is neither fixed
(a later delta round), filed (the triage probe names an existing bug or task) nor waived (the
operator's `gate skip`) holds them back too (`_confirmed_blockers`)."""

from __future__ import annotations

import re
from collections.abc import Container, Mapping, Sequence
from typing import Any

from ...config import Config
from ...core import blobref as B
from ...core.model import ABANDONED, State
from .. import logblobs as LB
from ..review_retriage import settled_by_retriage
from .defs import DEFAULT_GATES, GateDef, pipeline_for
from .reviewers import is_review
from .rounds import rounds_used
from .unanswered import settled_over_failure, why_unanswered

#: How a blocker of `failed_review_blockers` begins; `complete` never lifts these with
#: `--force` (decision D-failed-review-gate): only the operator's `gate skip --reason` does.
FAILED_REVIEW_BLOCKER = "review gate(s) failed with findings not re-reviewed: "

#: How the blocker for a review gate that is NOT failed begins: its recorded findings hold a CONFIRMED
#: finding that nobody fixed, filed or waived (B5280e03da1, operator 2026-11-24).
CONFIRMED_FINDING_BLOCKER = "confirmed review finding(s) not fixed, filed or waived: "

_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
#: A plain lowercase word ("exits", "later"): an item may carry such an id, but in a probe it is
#: prose unless the probe says `filed as <id>` (B0c9c5bdc79).
_PLAIN_WORD = re.compile(r"[a-z]+")
_FILED_AS = re.compile(r"\bfiled\s+as\s+([A-Za-z0-9][A-Za-z0-9_.-]*)", re.IGNORECASE)


def _filing_ids(state: State) -> frozenset[str]:
    """The ids a confirmed finding may be FILED under: live tracked work. A removed or abandoned
    item, and a bug closed invalid, track nothing, so naming one is no filing (B0c9c5bdc79)."""
    items = (i for i, it in state.items.items() if not it.removed and it.state != ABANDONED)
    bugs = (b for b, bug in state.bugs.items() if bug.resolution != "invalid")
    return frozenset((*items, *bugs))


def _filed(probe: str, known: Container[str] | None) -> bool:
    """Does a confirmed triage's probe name a bug or task that exists (``known``: `_filing_ids`)?
    That is the finding FILED: it is somebody's tracked work, no longer an unanswered review.
    A plain lowercase word counts only in the explicit `filed as <id>` form, so prose that
    happens to spell an item id ("the loop exits early") is no filing (B0c9c5bdc79). None: the
    caller cannot say, nothing counts as filed."""
    if known is None:
        return False
    # a token may close a sentence ("filed as B123.") or sit in brackets: trailing marks are not the id
    named = {m.rstrip("._-") for m in _FILED_AS.findall(probe or "")}
    for m in _ID.findall(probe or ""):
        token = m.rstrip("._-")
        if token in known and (token in named or not _PLAIN_WORD.fullmatch(token)):
            return True
    return False


def _findings_payload(evidence: Mapping[str, Any]) -> list[dict[str, Any]] | None:
    """The readable numbered-findings payload, including an explicit clean ``[]`` verdict.

    Null, absent, blob-unavailable, malformed and mixed payloads return None: they cannot prove
    that a reviewer dropped a finding. This deliberately differs from ``is_triageable``, whose
    non-empty-list meaning answers whether there are findings left to triage.
    """
    found = LB.full(evidence or {}).get("chunk_findings")
    if not isinstance(found, list) or not all(
        isinstance(f, dict) and isinstance(f.get("digest"), str) and f["digest"] for f in found
    ):
        return None
    return found


def _digests_of(evidence: Mapping[str, Any]) -> set[str]:
    found = _findings_payload(evidence)
    return set() if found is None else {f["digest"] for f in found}


def _whole_cut(ev: Mapping[str, Any]) -> bool:
    """Does ``ev`` list every chunk 1..chunks_total of its cut as reviewed, with no gap left, no
    narrowed `wanted` subset and no delta cut? Fails closed on any malformed field."""
    total, reviewed, wanted = ev.get("chunks_total"), ev.get("reviewed"), ev.get("wanted")
    if not isinstance(total, int) or isinstance(total, bool) or total < 1:
        return False
    if not isinstance(reviewed, list):
        return False
    if any(not isinstance(n, int) or isinstance(n, bool) for n in reviewed):
        return False
    if sorted(reviewed) != list(range(1, total + 1)):
        return False
    if "wanted" in ev and wanted != list(range(1, total + 1)):
        return False
    # The cumulative delta_rounds counter is emitted for every review shape.
    return not ev.get("unreviewed") and not any(
        (key.startswith("delta_") and key != "delta_rounds") or key == "full_coverage" for key in ev
    )


def _assembled_full(ev: Mapping[str, Any], earlier: Sequence[Any] = ()) -> bool:
    """Is ``ev`` a full-diff review finished chunk by chunk? Re-running the missing chunks of a
    partial full round leaves ``review_kind=chunk`` with every chunk of the ORIGINAL cut reviewed.
    That is full coverage only when the record proves it (`_whole_cut`) AND an ``earlier`` run of
    the gate is the full round it completes: same reviewer, diff digest and reviewed head."""
    if ev.get("review_kind") != "chunk" or not _whole_cut(ev):
        return False
    key = tuple(ev.get(k) for k in ("reviewer", "diff_sha", "reviewed_head"))
    if not all(key):
        return False
    return any(
        (e := r.evidence or {}).get("review_kind") == "full"
        and tuple(e.get(k) for k in ("reviewer", "diff_sha", "reviewed_head")) == key
        for r in earlier
    )


def _complete_full_review(ev: Mapping[str, Any], earlier: Sequence[Any] = ()) -> bool:
    """A complete reviewed full head with a readable verdict, shared by both adjudicators.
    A verified full assembly of chunk re-runs (`_assembled_full`, given the gate's ``earlier``
    runs) counts as one."""
    return (
        (ev.get("review_kind") == "full" or _assembled_full(ev, earlier))
        and ev.get("status") == "REVIEWED"
        and bool(ev.get("reviewed_head"))
        and _findings_payload(ev) is not None
    )


def _is_delta_round(ev: Mapping[str, Any]) -> bool:
    """A delta round that reached a reviewer in full and recorded what it raised itself."""
    return (
        ev.get("review_kind") == "delta" and ev.get("status") == "REVIEWED" and "delta_raised" in ev
    )


def _cleared_by_unchanged_delta(
    ev: Mapping[str, Any], digest: str, earlier: Sequence[Any] = ()
) -> bool:
    """Did the review service resolve exactly ``digest`` at this full review's exact head?

    This is adjudication evidence, not another reviewer round. The marker is valid only on a
    complete full review, only when its head matches, and only for a finding that review no longer
    carries. Generic triage ``findings_fixed`` flags and malformed or scope-mismatched markers do
    not clear a confirmed finding.
    """
    resolution = ev.get("unchanged_delta_fixed")
    if not isinstance(resolution, Mapping) or not _complete_full_review(ev, earlier):
        return False
    digests = resolution.get("digests")
    return bool(
        resolution.get("reviewed_head")
        and resolution.get("reviewed_head") == ev.get("reviewed_head")
        and isinstance(digests, list)
        and all(isinstance(d, str) and d for d in digests)
        and digest in digests
        and digest not in _digests_of(ev)
    )


def _cleared_after_delta(runs: list, digest: str) -> bool:
    """Is ``digest`` answered: after the LAST round that raised it, did a complete delta
    round run that did not raise it again, or did an unchanged-delta adjudication resolve that
    exact digest at its full review's head? A delta records the digests it raised itself
    (`delta_raised`); any other round that carries the finding (a full round, a hand
    record) raises it afresh and undoes an earlier clearing."""
    first = next((i for i, r in enumerate(runs) if digest in _digests_of(r.evidence)), None)
    if first is None:
        return False
    cleared = False
    for at, run in enumerate(runs[first + 1 :], first + 1):
        ev = run.evidence or {}
        before = runs[:at]
        if _cleared_by_unchanged_delta(ev, digest, before):
            cleared = True
        elif str(ev.get("status") or "").upper() in ("UNAVAILABLE", "ERROR", "PARTIAL"):
            # Neutral runs neither clear an uncleared finding nor undo a prior clearing.
            if digest in _digests_of(ev):
                cleared = False
        elif _complete_full_review(ev, before) and digest not in _digests_of(ev):
            # A complete clean full recheck is an independent recheck of the fixed tree.
            # It clears the old confirmed finding even if it did not re-carry it.
            cleared = True
        elif _is_delta_round(ev):
            cleared = digest not in set(ev["delta_raised"] or [])
        elif (
            ev.get("review_kind") in ("full", "delta") and _findings_payload(ev) is None
        ) or digest in _digests_of(ev):
            # An unreadable review round is fail-closed; an unrelated hand record is neutral.
            cleared = False
    return cleared


def unresolved_review_failure(
    it, gate: str, *, confirmed_only: bool = False, known: Container[str] | None = None
) -> str:
    """Why ``gate``'s FAILED outcome is still unanswered, or "" (decision
    D-failed-review-gate): a gate not failed, one whose findings were all refuted, or one
    whose every confirmed finding a later delta round did not raise again, is answered.
    Findings without a verdict, and a failure with no numbered findings (a hand record),
    are not: nothing re-reviewed them. Neither is a hand-recorded failure of another reviewer
    whose verdict nothing answered, however the round's findings stand (`why_unanswered`).
    ``confirmed_only`` looks at the confirmed findings
    alone: a hand PASS over findings nobody has triaged yet is an established way to settle
    them (B29667ba4b4), a hand PASS over a CONFIRMED defect nobody re-checked is not."""
    return _failure_and_counts(it, gate, confirmed_only=confirmed_only, known=known)[0]


def standing_failure(it, gate: str) -> str:
    """Why a failed review of ``gate`` still stands, or "": `unresolved_review_failure`, and a verdict
    recorded by hand that a later outage or partial result replaced as the gate's record without
    answering it (`why_unanswered`). What a skip sets aside, and what holds merge and complete."""
    return unresolved_review_failure(it, gate) or why_unanswered(it, gate)


def _failure_and_counts(
    it,
    gate: str,
    *,
    confirmed_only: bool = False,
    known: Container[str] | None = None,
    any_outcome: bool = False,
) -> tuple[str, dict[str, int] | None]:
    """`unresolved_review_failure`'s answer with the triage counts it read (None when the
    gate is not failed or reported no numbered findings), so a caller that also wants the
    counts reads them once."""
    from .outcomes import is_triageable, triage_counts  # lazy: outcomes imports us back

    if it.gate_outcome(gate) != "failed" and not any_outcome:
        return "", None
    counts = triage_counts(it, gate)
    if not confirmed_only and not any_outcome:
        if counts is None:
            return "failed with no triaged findings on record", counts
        if counts["untriaged"]:
            return f"{counts['untriaged']} finding(s) without a verdict", counts
        if other := why_unanswered(it, gate):
            return other, counts
    left = _confirmed_left(it, gate, known, is_triageable)
    if isinstance(left, str):  # findings that cannot be read back are no "none"
        return f"findings that cannot be read back ({left})", counts
    if not left:
        return "", counts
    return (
        f"confirmed finding(s) {', '.join(repr(t) for t in left)} have no later delta round "
        "that did not raise them"
    ), counts


def _confirmed_left(it, gate: str, known: Container[str] | None, is_triageable) -> list[str] | str:
    """The titles of the confirmed findings of ``gate`` that are still unresolved (not cleared by
    a later delta round, not filed), or the reason the recorded findings cannot be read back.
    EVERY confirmed finding the gate ever recorded counts, not only those the latest round
    carries: a later full round that merely did not raise one has not re-checked the fix."""
    mine = it.triage.get(gate, {})
    runs = it.runs_of(gate)
    seen: dict[str, str] = {}
    for run in runs:
        found = LB.full(run.evidence or {}).get("chunk_findings")
        if isinstance(found, B.Unavailable):
            return str(found)
        for f in found if is_triageable(found) else []:
            seen.setdefault(f["digest"], str(f.get("title") or f.get("location") or "a finding"))
    return [
        title
        for digest, title in seen.items()
        if mine.get(digest, {}).get("verdict") == "confirmed"
        and not _cleared_after_delta(runs, digest)
        and not _filed(str(mine[digest].get("probe") or ""), known)
    ]


def _held_confirmed(
    it, rows, known: Container[str] | None, is_triageable, defs=None
) -> dict[str, str]:
    """gate -> "complete holds N confirmed finding(s) ..." for a review gate of ``rows`` (not
    skipped: the operator's waiver) whose recorded confirmed findings `complete` still blocks on
    (B4e861b3f09): `gate status` shows them, since its counts describe the latest round only."""
    out: dict[str, str] = {}
    for g, o in rows:
        gd = (defs or {}).get(g) or DEFAULT_GATES.get(g)  # complete asks review gates only
        if o in ("skipped", None) or gd is None or not gd.reviewer:
            continue
        left = _confirmed_left(it, g, known, is_triageable)
        if isinstance(left, str):  # complete refuses on these too: never silence
            out[g] = f"complete holds findings that cannot be read back ({left})"
        elif left:
            out[g] = (
                f"complete holds {len(left)} confirmed finding(s) no later delta round cleared: "
                + ", ".join(repr(t) for t in left)
            )
        elif other := settled_over_failure(it, g):
            out[g] = f"complete holds this gate: {other}"
    return out


def failed_review_blockers(
    state: State,
    cfg: Config,
    item_id: str,
    defs: Mapping[str, GateDef] | None,
) -> list[str]:
    """One blocker for the review gates (`is_review`: any gate with a `reviewer`, and `standards`) of ``item_id``'s
    pipeline that are FAILED and unanswered (`unresolved_review_failure`); with none failed, the
    blocker for a gate in any other outcome that still holds a confirmed finding nobody fixed,
    filed or waived (`_confirmed_blockers`). The operator's way past is `gate skip --reason`."""
    it = state.items.get(item_id)
    if it is None:
        return []
    rows: list[str] = []
    notes: list[str] = []
    by_hand: list[str] = []  # what answers it is in the row: no `ddflow review` round to triage
    for g in pipeline_for(it, cfg):
        gd = (defs or {}).get(g) or DEFAULT_GATES.get(g)
        if not is_review(g, gd):
            continue
        if gd is not None and not gd.reviewer and (hand := why_unanswered(it, g)):
            by_hand.append(f"{g} ({hand})")
            continue
        why, counts = _failure_and_counts(it, g, known=_filing_ids(state))
        if why := why or why_unanswered(it, g):
            rows.append(f"{g} ({why})")
            used, cap = rounds_used(it, g), cfg.review.max_rounds
            settles = None if why_unanswered(it, g) else counts
            if hint := settled_by_retriage(it.id, g, it.gate_outcome(g), settles, used, cap):
                notes.append(hint)
    if not rows:
        held = [FAILED_REVIEW_BLOCKER + "; ".join(by_hand)] if by_hand else []
        return held or _confirmed_blockers(state, cfg, it, defs)
    return [_reviews_to_answer(cfg, item_id, rows, by_hand, notes)]


def _reviews_to_answer(
    cfg: Config, item_id: str, rows: list[str], by_hand: list[str], notes: list[str]
) -> str:
    """The blocker for ``rows``, reviews `ddflow review` runs, with what answers them, and beside them
    the ones recorded by hand, each of which says that itself."""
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
    return (
        FAILED_REVIEW_BLOCKER
        + "; ".join([*by_hand, *rows])
        + ("".join(f". Note: {n}" for n in notes) if notes else "")
        + (f". For {', '.join(r.split(' (')[0] for r in rows)}: fix" if by_hand else ". Fix")
        + f", then settle each finding with `ddflow review triage {item_id} --gate <gate>` "
        f"(always allowed) and, if the code changed, re-review with `ddflow review {item_id} "
        f'--gate <gate> --force --reason "..."`{fix_hint}, or the OPERATOR records the reason '
        f"with `ddflow gate skip {item_id} <gate> --reason ...` (a merge/complete `--force` "
        "does not lift it)."
    )


def _confirmed_blockers(
    state: State, cfg: Config, it, defs: Mapping[str, GateDef] | None
) -> list[str]:
    """The blocker for a review gate that does NOT read failed (passed, partial, ...) while its
    recorded findings still hold a confirmed one nobody fixed, filed or waived (B5280e03da1): the
    block follows the finding, not the gate's outcome. A skipped gate is the operator's recorded
    waiver and is never asked."""
    known = _filing_ids(state)
    rows: list[str] = []
    for g in pipeline_for(it, cfg):
        gd = (defs or {}).get(g) or DEFAULT_GATES.get(g)
        if gd is None or not gd.reviewer or it.gate_outcome(g) in ("failed", "skipped", None):
            continue
        why, _ = _failure_and_counts(it, g, confirmed_only=True, known=known, any_outcome=True)
        if why:
            rows.append(f"{g} ({why})")
    if not rows:
        return []
    return [
        CONFIRMED_FINDING_BLOCKER
        + "; ".join(rows)
        + f". Fix it and re-review (`ddflow review {it.id} --gate <gate> --delta`), file it as a "
        "bug or task and name its id in the triage probe (`ddflow review triage ... --confirmed "
        '--probe "filed as <id>" --replace`), or the OPERATOR waives it with `ddflow gate skip '
        f"{it.id} <gate> --reason ...` (forcing the completion does not lift it)."
    ]
