"""The gate half of the completion report (`services.report`): each gate's outcome with its
reviewer, the gates recorded by hand, the evidence from an earlier tree, the overrides and what
was not done."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import gates as G
from . import logblobs as LB
from .completion._changed import changed_paths
from .completion.rules_notes import refine_stale_notes
from .gates.handrecord import RAN_BY
from .gates.reviewers import family_of

#: Evidence keys that show a tool or a reviewer produced the outcome. A gate with none of them
#: was recorded by hand (`gate record ... --evidence`) and its note is all there is. A bare
#: `command` string is the caller's word, not a run: only `command_digest` (`gate run`) counts.
TOOL_KEYS = (
    "command_digest",
    "reviewer",
    "covered_by",
    "roborev",
    "branch_head",
    "ci_scope",
    "scope",
)


def _family(ev: dict[str, Any], cfg) -> str:
    """The family `ddflow review` recorded, else the one the project maps the model to."""
    model = str(ev.get("model") or "")
    return str(ev.get("family") or (family_of(model, cfg) if model else ""))


def _row(gate: str, rec, cfg) -> dict[str, Any]:
    ev = rec.evidence or {}
    by_tool = any(k in ev for k in TOOL_KEYS) or ev.get("ran_by") in RAN_BY
    hand = rec.outcome in ("passed", "failed", "partial") and not by_tool
    row: dict[str, Any] = {
        "gate": gate,
        "outcome": rec.outcome,
        "by": rec.by,
        "reason": (rec.reason or "")[: cfg.session.report_note_chars],
        "model": str(ev.get("model") or ""),
        "family": _family(ev, cfg),
        "reviewer": str(ev.get("reviewer") or ""),
        "tree": str(ev.get("tree_sha") or "")[:14],
        "by_hand": hand,
        "note": str(LB.value(ev, "note") or "")[: cfg.session.report_note_chars] if hand else "",
        "branch_head": str(ev.get("branch_head") or ""),
        "rounds": ev.get("rounds") or 0,
        "findings": ev.get("findings"),
        "reviewed_sha": str(ev.get("reviewed_sha") or ""),
    }
    if ev.get("covered_by"):
        row["covered_by"] = str(ev["covered_by"])
    return row


def _review_rounds(it, gate: str, cfg) -> dict[str, Any]:
    """The round budget line of a review gate (DX-agent-final-report-rounds): rounds used of
    the cap, the full/delta split, every forced round's reason, whether it passed on
    refutation (the flag, not a verdict string), and the head the last reviewer covered so
    the report can note when that was not the commit that landed. ``it`` is the Item (never
    None here) so the count reads the gate's HISTORY, the same fold the review budget does."""
    used = G.rounds_used(it, gate)
    if not used and G.on_refutation(it, gate) is None:
        return {}
    last_head = ""
    for run in reversed(it.runs_of(gate)):
        head = (run.evidence or {}).get("reviewed_head")
        if head:
            last_head = str(head)
            break
    return {
        "used": used,
        "full": G.full_rounds(it, gate),
        "delta": G.delta_rounds(it, gate),
        "max": cfg.review.max_rounds,
        "forced": [
            str((run.evidence or {}).get("budget_forced"))
            for run in it.runs_of(gate)
            if (run.evidence or {}).get("budget_forced")
        ],
        "refutation": G.on_refutation(it, gate),
        "reviewed_head": last_head,
    }


def _same_commit(a: str, b: str) -> bool:
    """Whether ``a`` and ``b`` spell the SAME commit, so neither an abbreviation of the other
    nor a 7-char collision reads as a different one (a git short sha is a PREFIX)."""
    return a == b or a.startswith(b) or b.startswith(a)


def mark_missed_final(rows_: list[dict[str, Any]], final_head: str) -> None:
    """Set ``missed_final`` on every review row whose last reviewer covered a commit that is
    not the one that landed, so the report can note it (DX-agent-final-report-rounds).

    ``reviewed_head`` is a full sha while ``final_head`` may be abbreviated; identity is by
    ``_same_commit``, not by a fixed-length slice, so a short ``final_head`` spells the head
    the reviewer already saw, and two full shas sharing a 7-char prefix still differ."""
    if not final_head:
        return
    for r in rows_:
        rr = r.get("review_rounds")
        if rr and rr.get("reviewed_head") and not _same_commit(rr["reviewed_head"], final_head):
            rr["missed_final"] = final_head


def rows(st, cfg, it, events, order: list[str] | None = None) -> list[dict[str, Any]]:
    """One row per recorded gate, in pipeline order (then any gate outside it), with the
    triage counts of a review gate."""
    order = G.pipeline_for(it, cfg) if order is None else order
    names = [g for g in order if g in it.gates] + [g for g in it.gates if g not in order]
    out = []
    for g in names:
        row = _row(g, it.gates[g], cfg)
        counts = G.triage_counts(it, g)
        if counts:
            row["triage"] = counts
        rounds_ = _review_rounds(it, g, cfg)
        if rounds_:
            row["review_rounds"] = rounds_
        out.append(row)
    return out


def earlier_tree(st, cfg, item_id: str, repo: Path, landed: str) -> dict[str, str]:
    """gate -> why, for each gate whose pass describes another tree than the one that landed
    (the note `complete` prints). Empty when git cannot say."""
    try:
        it = st.items[item_id]
        own = changed_paths(repo, it)
        notes = G.stale_evidence_detail(st, cfg, item_id, repo, landed=landed, own=own)
        # The narrowing `complete` applies: a merge of the base that touches none of the
        # reviewed files is not a different tree for the review.
        notes = [
            n
            for n in refine_stale_notes(
                notes,
                it,
                repo,
                landed,
                own,
                cfg.review.triage_ignore_globs,
                cfg.review.doc_globs,
                cfg.locks.review_reuse,
            )
            if not n.reused
        ]
    except Exception:
        return {}
    return {
        n.gate: (("could not be checked: " if n.unverified else "") + n.why)[
            : cfg.session.report_note_chars
        ]
        for n in notes
    }


def _approval_tail(it, gate: str) -> str:
    """` (approved by X via chat at L2, approval Q...)` when an operator's approval was spent on
    the gate's skip (RA-audit-wire), else ""."""
    runs = it.runs_of(gate)
    ap = (
        (runs[-1].evidence or {}).get("approval") if runs else None
    )  # the skip on record, not an older one
    if isinstance(ap, dict) and ap.get("ask"):
        return (
            f" (approved by {ap.get('approved_by', '?')} via {ap.get('via', '?')} "
            f"at L{ap.get('level', '?')}, approval {ap['ask']})"
        )
    return ""


def overrides(it, led: dict[str, Any], tests: list[dict], rows_: list[dict]) -> list[str]:
    """Every excuse on the record: a forced completion and what it overrode, skipped gates,
    a forced review round and its reason, a regression check that was overridden."""
    out = []
    if led.get("forced"):
        who = led.get("override_by") or "complete --force"
        out.append(f"{who} overrode: " + "; ".join(led.get("overridden") or ["(nothing named)"]))
    for g, rec in it.gates.items():
        if rec.outcome == "skipped":
            out.append(
                f"gate {g} skipped: {rec.reason or 'no reason recorded'}{_approval_tail(it, g)}"
            )
    for run in it.gate_history:
        why = (run.evidence or {}).get("budget_forced")
        if why:
            out.append(f"review {run.gate} forced past the round budget: {why}")
    for t in tests:
        if t["verified"] == "overridden":
            out.append(
                f"{t['bug']}: regression check skipped (--skip-regression-verify): {t['reason']}"
            )
        elif t["verified"] == "could-not-run":
            out.append(f"{t['bug']}: regression check could not run: {t['reason']}")
    return out


def not_done(
    it, led: dict[str, Any], rows_: list[dict], pipeline: list[str], tests: list[dict]
) -> list[str]:
    """What the record says was NOT done: a pipeline gate with no pass, a bug still open, an
    item that did not land, a review finding with no verdict."""
    out = []
    state = {r["gate"]: r["outcome"] for r in rows_}
    for g in pipeline:
        if state.get(g) != "passed":
            out.append(f"gate {g}: {state.get(g) or 'never recorded'}")
    out += [f"{t['bug']} is still open" for t in tests if t["open"]]
    if not (it.merged_sha or led.get("sha")):
        out.append("not merged")
    if it.state != "done":
        out.append(f"not completed (state {it.state})")
    for g in it.gates:
        counts = G.triage_counts(it, g)
        if counts and counts["untriaged"]:
            out.append(f"review {g}: {counts['untriaged']} finding(s) untriaged")
    return out
