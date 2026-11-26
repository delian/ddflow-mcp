"""The text view of `ddflow next --related / --independent-of / --lanes` (NX-next-lanes).

A renderer only: the answer is `api.next_lanes.plan_next`'s data, unchanged in `--json`."""

from __future__ import annotations

from shlex import quote
from typing import Any

#: The `next` arguments that select one of the planning views (``per_lane`` too, so a
#: `--per-lane` without `--lanes` is refused instead of silently ignored).
LANE_ARGS = ("related", "independent_of", "lanes", "per_lane")


def asked(a: Any) -> bool:
    """Does this `next` call ask for a planning view?"""
    return any(_given(a.get(k)) for k in LANE_ARGS)


def _given(v: Any) -> bool:
    """Was the argument supplied: not absent, not blank, not an empty list (an MCP caller's
    "none"); ``0`` counts, so `--lanes 0` reaches the refusal."""
    if v is None or v == "":
        return False
    return not (isinstance(v, (list, tuple)) and not v)


def text(out: Any) -> str:
    """The planning answer as text; a refusal is its reason."""
    d = out.data
    mode = d.get("mode")
    if mode is None:
        return str(out.reason or "")
    lines = {"lanes": _lanes, "related": _related, "independent_of": _independent}[mode](d)
    if d.get("hint"):
        lines.append(f"({d['hint']})")
    return "\n".join(lines)


def _lanes(d: dict) -> list[str]:
    lines = [f"Lanes (up to {d['per_lane']} item(s) each, conflict-free):"]
    for ln in d["lanes"]:
        if not ln["items"]:
            lines.append(f"  {ln['lane']}: (nothing to place)")
            continue
        lines.append(f"  {ln['lane']} (load {ln['load']}): ddflow claim {quote(ln['first'])}")
        # Numbered by position (the claim order); the linked group is shown apart (B0de4b26055).
        for n, row in enumerate(ln["items"], start=1):
            when = "ready" if row["ready"] else "after"
            why = f"  [{'; '.join(row['why'])}]" if row["why"] else ""
            lines.append(f"    {n}. [g{row['group']}] {row['id']}  ({when}) {row['title']}{why}")
    lines += _rows("Excluded (a live lease holds their files)", d, "excluded")
    lines += [f"  deferred {r['id']}: {r['why']}" for r in d["deferred"]] + _more(d, "deferred")
    if d["unplaced"]:
        lines.append(f"  unplaced (no room): {', '.join(d['unplaced'])}{_tail(d, 'unplaced')}")
    return lines


def _related(d: dict) -> list[str]:
    lines = [f"Related to {d['item']} (same lane, in sequence):"]
    if not d["rows"]:
        lines.append("  (none)")
    for r in d["rows"]:
        lines.append(f"  {r['id']}  ({r['status']}) {r['title']}  [{'; '.join(r['relation'])}]")
    return lines + _more(d, "rows")


def _independent(d: dict) -> list[str]:
    lines = [f"Independent of {', '.join(d['targets'])} (a new parallel lane can take):"]
    if not d["rows"]:
        lines.append("  (none)")
    lines += [f"  {r['id']}  {r['title']}" for r in d["rows"]] + _more(d, "rows")
    return lines + _rows("Excluded", d, "excluded")


def _rows(head: str, d: dict, key: str) -> list[str]:
    if not d[key]:
        return []
    return [f"{head}:"] + [f"  {r['id']}: {r['why']}" for r in d[key]] + _more(d, key)


def _more(d: dict, key: str) -> list[str]:
    more = d.get(f"{key}_total", 0) - len(d.get(key, []))
    return [f"  ... and {more} more"] if more > 0 else []


def _tail(d: dict, key: str) -> str:
    more = d.get(f"{key}_total", 0) - len(d.get(key, []))
    return f" and {more} more" if more > 0 else ""
