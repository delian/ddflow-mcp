"""What an approval request shows the person besides the agent's words (GR-approval-evidence).

Every line is read from the item's own record in ddflow's state, never from the agent: which
gates are not passed and why, who reviewed (and the family when the review recorded one), and
the baseline comparison of a test gate. The agent's reason stays quoted beside it, untrusted.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from functools import partial
from typing import Any

from ...core.records.gates import GateOutcome
from .. import logblobs as LB
from ..gates.reviewers import REVIEWER_GATES
from .canon import Canon

SETTLED = GateOutcome.PASSED.value

#: Control characters, line and paragraph separators: none of them survives into the ask.
#: Also the bidirectional and zero-width formatting characters, which could reorder what the
#: person reads.
CONTROL = re.compile("[\x00-\x1f\x7f-\x9f\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff]+")

Flat = Callable[[Any], str]

AGENT_REASON = "agent's reason (untrusted, not part of the approval): "


def clip(one: str, limit: int, where: str = "ddflow approvals show") -> tuple[str, str]:
    """``(kept, marker)`` of an already flat value: when it is longer than ``limit`` it is cut at
    the last item boundary (a comma or a space) inside the limit, or at the limit itself when
    the window holds no boundary (one unbroken word), and the marker says how much was left out
    and where the whole is (Bd468d77fb3): the person decides on what the question shows, so a
    cut that says nothing would be a silent edit. ``where`` is data of the caller's (an item id
    the agent named): it is flattened like every recorded value, so it cannot add a line.
    ``(value, "")`` when nothing was cut."""
    limit = max(limit, 0)  # a configured limit below zero is none: never an index into nothing
    if len(one) <= limit:
        return one, ""
    where = " ".join(CONTROL.sub(" ", where).split())[:120]
    window = one[:limit]
    if one[len(window)] in ", ":  # the limit falls exactly between two items: all of them fit
        at = len(window)
    else:
        at = max(window.rfind(","), window.rfind(" "))
    kept = (window[:at] if at > 0 else window).rstrip(" ,")
    return kept, f"(+{len(one) - len(kept)} more characters; {where})"


def untrusted(reason: str, limit: int) -> str:
    """The agent's words as one quoted, control-free, clipped line the person reads as data."""
    if limit <= 0:
        return '"(not shown)"'
    flat = CONTROL.sub(" ", reason).strip()
    kept, marker = clip(flat, limit)
    quoted = '"' + kept.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return f"{quoted} {marker}" if marker else quoted


def full_reason(text: str, reason: str) -> str:
    """Replace the request's clipped agent-reason line with its whole recorded reason.

    The bounded text remains what a pending-question surface relays. ``approvals show`` is the
    full view named by the clip marker, so it renders the same untrusted value without that cap.
    Legacy asks have no separately recorded reason and their text is left untouched.
    """
    marker = "\n  " + AGENT_REASON
    head, found, rest = text.rpartition(marker)
    if not found or not reason:
        return text
    _clipped, newline, below = rest.partition("\n")  # what a standing rule adds stays
    return head + found + untrusted(reason, max(len(reason), 1)) + newline + below


def _flat(text: str, limit: int, where: str = "ddflow approvals show") -> str:
    """One recorded value as a control-free line: the person reads these as ddflow's words, so
    a reviewer name or reason must not be able to add a line or move the cursor. ``limit`` is
    `[approvals].reason_chars`; a longer value ends with the `clip` marker naming where the whole
    is (`ddflow show`)."""
    kept, marker = clip(
        " ".join(CONTROL.sub(" ", "" if text is None else str(text)).split()), limit, where
    )
    return f"{kept} {marker}".lstrip() if marker else kept


def _baseline(ev: dict[str, Any], flat: Flat) -> str:
    base = LB.value(ev, "baseline")  # out of line: the person must read the real comparison
    if not isinstance(base, dict):
        return ""
    if base.get("compared") is False or (base.get("why") and not flat(base.get("base_sha"))):
        return f"baseline not compared ({flat(base.get('why')) or 'no base measured'})"
    new = base.get("new_failures") or []
    old = base.get("still_failing") or []
    return (
        f"baseline {flat(base.get('base_sha'))[:8] or '-'}: {len(new)} new listed (the record caps the list), "
        f"{len(old)} still failing, red={flat(base.get('red'))}"
    )


def _gate_lines(gate: str, rec: Any, flat: Flat) -> list[str]:
    ev = rec.evidence or {}
    gate, by, outcome = flat(gate), flat(rec.by), flat(rec.outcome)
    out = []
    if outcome != SETTLED:
        reason = flat(rec.reason)
        why = f" ({reason})" if reason else ""
        out.append(f"    {gate}: {outcome or 'no outcome'}{why}")
    who, family = flat(ev.get("reviewer") or ""), flat(ev.get("family") or "")
    if who or family:
        out.append(f"    {gate} reviewed by {who or by} family {family or 'not recorded'}")
    elif outcome == SETTLED and gate in REVIEWER_GATES:
        out.append(f"    {gate} passed by {by or '-'}, no reviewer family recorded")
    if line := _baseline(ev, flat):
        out.append(f"    {gate} {line}")
    return out


def lines(state: Any, canon: Canon, limit: int) -> list[str]:
    """The evidence lines for the item ``canon`` is about (one line saying so when none); every
    recorded value is cut to ``limit`` characters."""
    flat: Flat = partial(_flat, limit=limit, where=f"ddflow show {canon.item or '<item>'}")
    if canon.verb == "pins.regenerate":
        return []  # its `item` is a recipe name, not a work item: the door adds the claimed item
    item = getattr(state, "items", {}).get(canon.item) if canon.item else None
    if item is None:
        return [f"  evidence: no record of item {flat(canon.item) or '-'} in ddflow's state"]
    out = ["  evidence (from ddflow's state, not the agent):"]
    for gate, rec in item.gates.items():
        out += _gate_lines(gate, rec, flat)
    if not item.gates:
        return [*out, "    no gate has been recorded for this item"]
    return out if len(out) > 1 else [*out, "    every recorded gate is passed"]
