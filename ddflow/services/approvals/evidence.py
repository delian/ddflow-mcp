"""What an approval request shows the person besides the agent's words (GR-approval-evidence).

Every line is read from the item's own record in ddflow's state, never from the agent: which
gates are not passed and why, who reviewed (and the family when the review recorded one), and
the baseline comparison of a test gate. The agent's reason stays quoted beside it, untrusted.
"""

from __future__ import annotations

from typing import Any

from .canon import Canon

SETTLED = "passed"
#: Characters of one recorded reason shown: the full text is in `ddflow show`.
REASON_CHARS = 160


def _flat(text: str) -> str:
    one = " ".join(str(text).split())
    return one if len(one) <= REASON_CHARS else one[: REASON_CHARS - 1] + "…"


def _baseline(ev: dict[str, Any]) -> str:
    base = ev.get("baseline")
    if not isinstance(base, dict):
        return ""
    new = base.get("new_failures") or []
    old = base.get("still_failing") or []
    return (
        f"baseline {str(base.get('base_sha', ''))[:8] or '-'}: {len(new)} new, "
        f"{len(old)} still failing, red={base.get('red')}"
    )


def lines(state: Any, canon: Canon) -> list[str]:
    """The evidence lines for the item ``canon`` is about (one line saying so when none)."""
    item = getattr(state, "items", {}).get(canon.item) if canon.item else None
    if item is None:
        return [f"  evidence: no record of item {canon.item or '-'} in ddflow's state"]
    out = ["  evidence (from ddflow's state, not the agent):"]
    for gate, rec in item.gates.items():
        ev = rec.evidence or {}
        if rec.outcome != SETTLED:
            why = f" ({_flat(rec.reason)})" if rec.reason else ""
            out.append(f"    {gate}: {rec.outcome or 'no outcome'}{why}")
        who = ev.get("reviewer") or ""
        if who or ev.get("family"):
            out.append(
                f"    {gate} reviewed by {who or rec.by} family {ev.get('family') or 'not recorded'}"
            )
        elif rec.outcome == SETTLED and gate in ("rubber_duck", "critic"):
            out.append(f"    {gate} passed by {rec.by or '-'}, no reviewer family recorded")
        if line := _baseline(ev):
            out.append(f"    {gate} {line}")
    if len(out) == 1:
        out.append("    every recorded gate is passed")
    return out
