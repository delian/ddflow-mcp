"""Fold handlers: gates and reviews: gate outcomes, review triage, out-of-order gates, cadence, reviewers.

`model.HANDLERS` maps each event kind to an `_h_*` function here -- directly, or through
the small wrapper or factory call it shows. Everything in this module is pure."""

from __future__ import annotations

from ..events import Event
from ..records import GateRecord, GateRun, State
from ._common import _item
from .approvals import REVIEWER, grant_row


def _count_recording(st: State, gate: str) -> None:
    st.gate_order.setdefault(gate, {"fired": 0, "recorded": 0})["recorded"] += 1


#: Who reviewed, as the review recorded it; a hand record without its own keeps them.
_REVIEWER_KEYS = (
    "model",
    "family",
    "reviewer",
    "reviewer_digest",
    "reviewer_families",
    "reviewer_panel",
)


def _carry_reviewer(prior: dict, evidence: dict) -> None:
    """A hand record of a review gate keeps the reviewer of the round it settles (bug
    Bf065905087): re-recording `passed` after triage must not make the agent the reviewer
    and break the independence check. The identity moves as a unit: stating any part of
    it (an explicit `model`) keeps no part of the prior one, or a stale family would
    override it. The reviewed sha is kept unless restated."""
    carried = []
    if not any(evidence.get(k) for k in _REVIEWER_KEYS):
        for k in _REVIEWER_KEYS:
            if prior.get(k):
                evidence[k] = prior[k]
                carried.append(k)
    if prior.get("reviewed_sha") and "reviewed_sha" not in evidence:
        evidence["reviewed_sha"] = prior["reviewed_sha"]
        carried.append("reviewed_sha")
    if carried:
        evidence["reviewer_carried"] = carried


def _h_gate(outcome: str):
    def handler(st: State, ev: Event) -> None:
        d = ev.data
        it = _item(st, ev, d.get("kind", "task"))
        gate = d.get("gate", "")
        if outcome == "started":
            rec = it.gates.setdefault(gate, GateRecord(gate=gate))
            if not rec.outcome:  # a recorded outcome keeps the time it was recorded
                rec.at = ev.ts
        else:
            # The denominator for the order-violation rate. `started` is excluded: it
            # is not a recording, and counting it would deflate the rate by the number
            # of command gates, which are the ones that emit it.
            _count_recording(st, gate)
            evidence = dict(d.get("evidence", {}))
            prior = (it.gates.get(gate).evidence or {}) if it.gates.get(gate) else {}
            # A hand record carries no review of its own: the findings of the review
            # before it stay on the gate with their numbers, so `review triage` still
            # addresses them (bug B754cfb0c96). A new `ddflow review` brings its own.
            if prior.get("chunk_findings") and "review_kind" not in evidence:
                if "chunk_findings" not in evidence:
                    evidence["chunk_findings"] = prior["chunk_findings"]
                    # Marked as carried: they belong to the EARLIER round, not to this
                    # record (bug B29667ba4b4), so a pass over them settles them.
                    evidence["findings_carried"] = True
            if "review_kind" not in evidence:
                _carry_reviewer(prior, evidence)
            it.gates[gate] = GateRecord(
                gate=gate,
                outcome=outcome,
                at=ev.ts,
                by=d.get("by", ev.agent),
                reason=d.get("reason", ""),
                evidence=evidence,
            )
            it.gate_history.append(
                GateRun(gate=gate, outcome=outcome, at=ev.ts, evidence=dict(d.get("evidence", {})))
            )

    return handler


def _h_review_triaged(st: State, ev: Event) -> None:
    it = st.items.get(ev.subject)
    d = ev.data
    if it is None or not d.get("gate") or not d.get("digest"):
        return
    it.triage.setdefault(d["gate"], {})[d["digest"]] = {
        "verdict": d.get("verdict", ""),
        "probe": d.get("probe", ""),
        "n": d.get("finding", 0),
        "severity": d.get("severity", ""),
        "title": d.get("title", ""),
        "location": d.get("location", ""),
        "by": ev.agent,
        "at": ev.ts,
    }


def _h_gate_out_of_order(st: State, ev: Event) -> None:
    """One recording that reached a gate before its predecessors had run.

    Counted rather than merely printed, because `enforce_order`'s default is a
    judgement nobody had evidence for. The denominator lives on the same record: a
    count of violations without a count of recordings is a number that can be made to
    say anything.
    """
    row = st.gate_order.setdefault(ev.data.get("gate", ev.subject), {"fired": 0, "recorded": 0})
    row["fired"] += 1


def _h_cadence(st: State, ev: Event) -> None:
    st.cadences.setdefault(ev.subject, []).append(
        {
            "at": ev.ts,
            "by": ev.agent,
            "result": ev.data.get("result", ""),
            "evidence": ev.data.get("evidence", {}),
        }
    )


def _h_reviewer_configured(st: State, ev: Event) -> None:
    dig = str(ev.data.get("digest", ""))
    if dig:
        st.reviewer_writes[dig] = {
            "name": ev.subject,
            "kind": ev.data.get("kind", ""),
            "agent": ev.agent,
            "person": bool(ev.data.get("person")),
            "user": ev.data.get("user", ""),
            "at": ev.ts,
        }


def _h_reviewer_approved(st: State, ev: Event) -> None:
    """The reviewer approval before `approval.granted` (B-uni-approval): read into both
    tables, as the new event is, so one check answers for a log of either era."""
    dig = str(ev.data.get("digest", ""))
    if dig:
        subject = REVIEWER + ev.subject
        st.approvals.setdefault(subject, []).append({**grant_row(ev, subject), "human": True})
        st.reviewer_approvals[dig] = {
            "name": ev.subject,
            "user": ev.data.get("user", ""),
            "host": ev.data.get("host", ""),
            "note": ev.data.get("note", ""),
            "at": ev.ts,
        }
