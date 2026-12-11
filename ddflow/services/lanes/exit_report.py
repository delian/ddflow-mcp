"""A lane's exit report: what it did with each item it held, what each still owes.

Written by `ddflow stop` (the lane itself, `lane.exit_reported`); a lane that died without
writing one (an agent killed by the user or the app, an idle timeout) gets a DERIVED line built
from the ledger's own facts: last step, last event and what its item still owes. Both are read,
never stored apart from the event: pure, no clock, no IO.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

from .safe import safe as _safe

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def safe(text: str) -> str:
    """`safe`, and no control character (a terminal escape) either: one plain line."""
    return _CONTROL.sub(" ", _safe(text))


EVENT = "lane.exit_reported"


def reports(events: Iterable[Any]) -> dict[str, tuple[str, dict[str, Any]]]:
    """lane -> (ts, payload) of its newest well-formed `lane.exit_reported`."""
    out: dict[str, tuple[str, dict[str, Any]]] = {}
    for e in events:
        d = e.data if isinstance(e.data, dict) else {}
        lane = d.get("lane")
        if e.kind == EVENT and isinstance(lane, str) and lane and isinstance(d.get("items"), list):
            if e.ts >= out.get(lane, ("", {}))[0]:
                out[lane] = (e.ts, d)
    return out


def _more(shown: int, total: int) -> str:
    return f" (+{total - shown} more)" if total > shown else ""


def line(data: Mapping[str, Any], *, listed: int) -> str:
    """``exit report: paused T1 (why; owed: a, b); completed T2 (+N more); last step X``."""
    items = [i for i in data.get("items", []) if isinstance(i, Mapping)]
    keep = max(listed, 0)
    parts = []
    for i in items[:keep]:
        said = [str(i["why"])] if i.get("why") else []
        owed = [str(o) for o in i.get("owed") or []]
        if owed:
            said.append("owed: " + ", ".join(owed[:keep]) + _more(keep, len(owed)))
        if i.get("backup"):
            said.append(f"backup {i['backup']}")
        parts.append(
            f"{i.get('decision', '?')} {i.get('item', '?')}"
            + (f" ({'; '.join(said)})" if said else "")
        )
    text = "exit report: " + ("; ".join(parts) or "nothing held") + _more(keep, len(items))
    if data.get("last_step"):
        text += f"; last step {data['last_step']}"
    return safe(text)


def derived(lane: Any, owed: list[str], *, listed: int) -> str:
    """The supervisor's minimal report for a lane that wrote none."""
    step = lane.mid_gate or lane.step or "-"
    text = (
        f"exit report (derived): last step {step}, last event {lane.last_event_kind or '-'}, "
        f"class {lane.end_class or 'unknown'}"
    )
    if owed:
        keep = max(listed, 0)
        text += "; owed: " + ", ".join(owed[:keep]) + _more(keep, len(owed))
    return safe(text)
