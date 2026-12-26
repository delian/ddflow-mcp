"""The gated verb `gate.skip.failed_review`: its canonical command and state digest.

Setting aside a FAILED review gate (a skip, or a hand-recorded pass/unavailable/partial) is the
operator's override (D-failed-review-gate). An agent may do it with a person's approval of
exactly this: this verb, this item and gate, this outcome, and the gate's failed state as it
is now (its latest outcome, why it is unresolved, every finding's verdict, how many rounds
ran). A new review round, a new triage or a changed outcome is a different state and needs a
new approval. `provider` is the state provider `ddflow approvals request` uses (registered in services/approvals/state.py)."""

from __future__ import annotations

import json

from ...core.digest import content_digest
from ..gates import failed_review as GO
from ..gates.reviewers import is_review
from .canon import Canon

VERB = "gate.skip.failed_review"


def state_digest(it, gate: str, why: str) -> str:
    """The digest of what the override would set aside."""
    triage = {d: v.get("verdict", "") for d, v in sorted((it.triage.get(gate) or {}).items())}
    record = {
        "outcome": it.gate_outcome(gate),
        "why": why,
        "rounds": len(it.runs_of(gate)),
        "triage": triage,
    }
    return content_digest(json.dumps(record, sort_keys=True, separators=(",", ":")))


def canon_for(it, gate: str, item: str, why: str, agent: str, outcome: str) -> Canon:
    return Canon(
        verb=VERB,
        agent=agent,
        item=item,
        target=gate,
        # a plain skip carries no argument, so a request filed by hand (`approvals request`) is
        # the same command; any other outcome being hand-recorded is part of what is approved
        args={} if outcome in ("", "skipped") else {"outcome": outcome},
        state=state_digest(it, gate, why),
    )


def provider(st, item: str, gate: str, args: dict[str, str]) -> str:
    it = st.items.get(item)
    if it is None:
        raise ValueError(f"no such item {item!r}")
    return state_digest(it, gate, GO.unresolved_review_failure(it, gate))


def pointless(st, item: str, gate: str, gdef) -> str:
    """Why a request to skip ``gate`` (``gdef``: the project's definition of it) asks for nothing, so
    that its approval could never be spent (B71a2c96488); "" when the skip needs one."""
    it = st.items.get(item)
    if it is None:
        return ""  # `provider` says so
    if not is_review(gate, gdef):
        is_so = "is no review gate"
    elif not GO.unresolved_review_failure(it, gate):
        is_so = f"reads {it.gate_outcome(gate) or 'not run'}"
    else:
        return ""
    return (
        f"{item}.{gate} {is_so}: only a skip over a FAILED review is the operator's to approve, so "
        f"no request was filed. `ddflow gate skip {item} {gate} --reason ...` needs none; a required "
        "gate that failed cannot be skipped at all: fix it and run it again"
    )
