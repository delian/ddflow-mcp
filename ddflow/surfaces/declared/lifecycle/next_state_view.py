"""`next --state STATE` (NV-next-state-filter): the items of one report state as a list, and its text.

Split out of `navigate.py` (B9ade06f600: that module passed the 30k file-size ratchet); `navigate`
imports these for the `next` command, unchanged in behaviour.
"""

from __future__ import annotations

from ....core.plain import plain
from ....core.schedule import wave_of
from ....core.tier import tier_of
from ._shared import NOTHING, OK

#: The report states `next --state` lists (NV-next-state-filter): each is one of `next`'s
#: sections -- the ready list, the cap-held ready items, the blocked rows, the ready upstream
#: blocking dependencies, the running items, the interrupted ones (RUNNING with no live
#: lease), the merged-not-completed ids and the items waiting on review.
STATES = (
    "interrupted",
    "running",
    "blocked",
    "ready",
    "merged",
    "held",
    "review",
    "blocking_deps",
)


def _state_token(
    state: str,
    kind: str = "",
    phase: str = "",
    phase_only: bool = False,
    tags: tuple[str, ...] = (),
) -> str:
    """The `command` token `output_caps` reads for `next --state`: it pages the state list.
    Carries kind, phase and the tag filters (as `lane_token` does for the lane call), so a
    cut list's next-page call keeps the whole selection."""
    return (
        f"next --state {state}"
        + (f" --kind {kind}" if kind else "")
        + (f" --phase {phase}" if phase else "")
        + (" --phase-only" if phase_only else "")
        + "".join(f" --tag {t}" for t in tags)
    )


def _item_row(i) -> dict:
    """A plain item row in the ready-row shape (`wave`/`tier` beside the item's own fields)."""
    row = plain(i)
    row["wave"] = wave_of(i.tags)
    if tier := tier_of(i.tags):
        row["tier"] = tier
    return row


def _item_rows_of(data: dict, attr: str) -> list:
    """`data`'s `_render.plan` `attr` item list (running, review) as ready-shaped rows."""
    return [_item_row(i) for i in getattr(data["_render"]["plan"], attr)]


def _interrupted_rows(data: dict) -> list:
    """The RUNNING items with no live lease: `next`'s `interrupted` ids matched against the
    running items (an `interrupted` note is "<id> is RUNNING with no live lease..."; ids
    hold no spaces)."""
    p = data["_render"]["plan"]
    ids = {n.split(" ", 1)[0] for n in data.get("interrupted", [])}
    why = data.get("why") or {}
    return [
        {**_item_row(i), **({"why": why[i.id]} if i.id in why else {})}
        for i in p.running
        if i.id in ids
    ]


#: state -> the list `next`'s data holds for it: a data key, or a row-builder for the
#: states whose rows `next` does not carry directly.
_STATE_ROW_BUILDER = {
    "ready": lambda d: d.get("ready", []),
    "held": lambda d: d.get("held_by_cap", []),
    "blocked": lambda d: d.get("blocked", []),
    "blocking_deps": lambda d: d.get("blocking_deps", []),
    "merged": lambda d: [{"item": i} for i in d.get("needs_complete", [])],
    "running": lambda d: _item_rows_of(d, "running"),
    "review": lambda d: _item_rows_of(d, "review"),
    "interrupted": _interrupted_rows,
}


def _state_rows(out, state: str) -> list:
    """The items of one report state, straight from `next`'s data or built as full rows."""
    return _STATE_ROW_BUILDER[state](out.data) if state in _STATE_ROW_BUILDER else []


def _state_answer(out, state: str, phase: str, tags: tuple[str, ...]):
    """`out` reshaped to a state listing: the state echoed, its items, the count, and the
    selection echoed under `filter`. An unknown `--phase`/`--tag` refusal stays the refusal;
    an exit-0/exit-2 answer becomes the listing (an empty one is a result, not an error)."""
    if out.exit not in (OK, NOTHING):
        return out
    rows = _state_rows(out, state)
    out.data = {
        "state": state,
        "items": rows,
        "count": len(rows),
        "filter": {"state": state, "phase": phase, "tag": list(tags)},
    }
    out.exit = OK
    return out


def _state_row_lines(row: dict) -> list[str]:
    """One list row: a blocked/merged row (`item`) as `item: reason — detail`, an item row
    (`id`) as the ready list prints one, with globs and needs."""
    if "item" in row:
        parts = [row["item"]]
        if row.get("reason"):
            parts.append(row["reason"])
        if row.get("detail"):
            parts.append(row["detail"])
        return ["  " + " — ".join(parts)]
    lines = [f"  {row['id']}  {row.get('title', '')}"]
    if row.get("why"):
        lines.append(f"      why: {row['why']}")
    if row.get("globs"):
        lines.append(f"      writes: {', '.join(row['globs'])}")
    if row.get("needs"):
        lines.append(f"      needs: {', '.join(row['needs'])}")
    return lines


def _state_text(out, a, ctx) -> str:
    """The `next --state` text: the state's list, then the cap footer when the list was cut."""
    d = out.data
    head = {
        "interrupted": "Interrupted",
        "running": "Running",
        "blocked": "Blocked",
        "ready": "Ready",
        "merged": "Merged, not completed",
        "held": "Ready but held by the cap",
        "review": "In review",
        "blocking_deps": "Blocking dependencies",
    }.get(d["state"], d["state"])
    lines = [f"{head} ({d.get('count', len(d.get('items', [])))}):"]
    for row in d.get("items", []):
        lines.extend(_state_row_lines(row))
    if note := d.get("_footer"):
        lines.append(note)
    return "\n".join(lines)
