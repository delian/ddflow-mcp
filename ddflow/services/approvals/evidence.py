"""What an approval request shows the person besides the agent's words (GR-approval-evidence).

Every line is read from the item's own record in ddflow's state, never from the agent: which
gates are not passed and why, who reviewed (and the family when the review recorded one), and
the baseline comparison of a test gate. The agent's reason stays quoted beside it, untrusted.
"""

from __future__ import annotations

import re
from typing import Any

from ...core.records.gates import GateOutcome
from ..gates.reviewers import REVIEWER_GATES
from .canon import Canon

SETTLED = GateOutcome.PASSED.value
#: Characters of one recorded reason shown: the full text is in `ddflow show`.
REASON_CHARS = 160


#: Control characters, line and paragraph separators: none of them survives into the ask.
CONTROL = re.compile("[\x00-\x1f\x7f-\x9f" + chr(0x2028) + chr(0x2029) + "]+")


def _flat(text: str) -> str:
    """One recorded value as a control-free line: the person reads these as ddflow's words, so
    a reviewer name or reason must not be able to add a line or move the cursor."""
    one = " ".join(CONTROL.sub(" ", "" if text is None else str(text)).split())
    return one if len(one) <= REASON_CHARS else one[: REASON_CHARS - 1] + "…"


def _baseline(ev: dict[str, Any]) -> str:
    base = ev.get("baseline")
    if not isinstance(base, dict):
        return ""
    if base.get("compared") is False or (base.get("why") and not _flat(base.get("base_sha"))):
        return f"baseline not compared ({_flat(base.get('why')) or 'no base measured'})"
    new = base.get("new_failures") or []
    old = base.get("still_failing") or []
    return (
        f"baseline {_flat(base.get('base_sha'))[:8] or '-'}: {len(new)} new listed (the record caps the list), "
        f"{len(old)} still failing, red={_flat(base.get('red'))}"
    )


def _gate_lines(gate: str, rec: Any) -> list[str]:
    ev = rec.evidence or {}
    gate, by, outcome = _flat(gate), _flat(rec.by), _flat(rec.outcome)
    out = []
    if outcome != SETTLED:
        reason = _flat(rec.reason)
        why = f" ({reason})" if reason else ""
        out.append(f"    {gate}: {outcome or 'no outcome'}{why}")
    who, family = _flat(ev.get("reviewer") or ""), _flat(ev.get("family") or "")
    if who or family:
        out.append(f"    {gate} reviewed by {who or by} family {family or 'not recorded'}")
    elif outcome == SETTLED and gate in REVIEWER_GATES:
        out.append(f"    {gate} passed by {by or '-'}, no reviewer family recorded")
    if line := _baseline(ev):
        out.append(f"    {gate} {line}")
    return out


def lines(state: Any, canon: Canon) -> list[str]:
    """The evidence lines for the item ``canon`` is about (one line saying so when none)."""
    item = getattr(state, "items", {}).get(canon.item) if canon.item else None
    if item is None:
        return [f"  evidence: no record of item {_flat(canon.item) or '-'} in ddflow's state"]
    out = ["  evidence (from ddflow's state, not the agent):"]
    for gate, rec in item.gates.items():
        out += _gate_lines(gate, rec)
    if not item.gates:
        return [*out, "    no gate has been recorded for this item"]
    return out if len(out) > 1 else [*out, "    every recorded gate is passed"]
