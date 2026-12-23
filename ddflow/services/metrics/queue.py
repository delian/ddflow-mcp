"""``ddflow metrics queue``: the queue's statistics as they stand, plus what changed since.

One read for a controller that otherwise ran ``status``, ``waves``, ``list`` and a script: tasks
and bugs by state, open bugs by severity and without an open fix task, per-phase counts, open
tasks by priority, open and done per wave, phases closed and nearest to closing, the longest
open dependency chain and what changed since a time.

Ports and adapters: no new port. Reused: `core.progress.queue_totals` (the status counts),
`core.schedule.critical_path` (the chain) and `services.completion.rules.fixes_of` (which bugs a
task fixes). The plan and the changes are injected (``inputs``): the API layer owns the delta
section builders, a service never imports it. Read-only: it writes no event.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping
from typing import Any

from ...config import Config
from ...core import progress as PR
from ...core.model import ABANDONED, DONE, Item, State
from ...core.schedule import chain_cycles, critical_path
from ..completion.rules import fixes_of

#: ``wave:3`` and the older hand-written ``wave3``: the same wave, and both are in the log.
_WAVE = re.compile(r"wave:?(\d+)")
_SEVERITIES = ("critical", "high", "medium", "low", "unspecified")


def _tasks(st: State, plan: Any, phase: str) -> dict[str, int]:
    tot = PR.queue_totals(st, plan=plan, phase=phase)
    return {**tot.counts, "total": tot.total}


def _phase_bugs(st: State, phase: str) -> list:
    bugs = list(st.bugs.values())
    if not phase:
        return bugs
    return [b for b in bugs if phase in (PR.phase_of(st, b.item), PR.phase_of(st, b.fix_task))]


def _bugs(st: State, cfg: Config, phase: str) -> dict[str, Any]:
    bugs = _phase_bugs(st, phase)
    # One pass over the items, not one search per bug: a bug is covered when a task that is
    # neither removed nor finished was filed to fix it.
    live = [i for i in st.items.values() if not i.removed and not i.terminal]
    live_ids = {i.id for i in live}
    covered = {b for i in live for b in fixes_of(st, i.id, cfg)}
    severity = dict.fromkeys(_SEVERITIES, 0)
    without = []
    for b in bugs:
        if not b.open:
            continue
        sev = (b.severity or "").strip().lower()
        severity[sev if sev in severity else "unspecified"] += 1
        if b.id not in covered and b.fix_task not in live_ids:
            without.append(b)
    without.sort(
        key=lambda b: (
            _SEVERITIES.index(s) if (s := (b.severity or "").lower()) in _SEVERITIES else 4,
            b.id,
        )
    )
    by_state = Counter(b.resolution or "open" for b in bugs)
    return {
        "total": len(bugs),
        "open": by_state["open"],
        "fixed": by_state["fixed"],
        "invalid": by_state["invalid"],
        "open_by_severity": severity,
        "open_without_fix_task": len(without),
        "without_fix_task": [b.id for b in without],
    }


def _phase_rows(st: State, phase: str) -> dict[str, Any]:
    phases = [p for p in st.phases() if not phase or p.id == phase]
    rows = []
    for p in phases:
        tasks = st.tasks(p.id)
        done = sum(t.state == DONE for t in tasks)
        gone = sum(t.state == ABANDONED for t in tasks)
        rows.append(
            {
                "id": p.id,
                "state": p.state,
                "open": len(tasks) - done - gone,
                "done": done,
                "abandoned": gone,
            }
        )
    closed = sorted((p for p in phases if p.state == DONE), key=lambda p: p.completed_at)
    live = [r for r in rows if r["state"] not in (DONE, ABANDONED)]
    # Nearest to closing: work was done, the fewest tasks remain (0: only the close itself).
    near = sorted((r for r in live if r["done"]), key=lambda r: (r["open"], -r["done"], r["id"]))
    return {
        "total": len(phases),
        "done": len(closed),
        "abandoned": sum(p.state == ABANDONED for p in phases),
        "open": len(live),
        "rows": sorted(live, key=lambda r: (-r["open"], r["id"])),
        "nearest": near,
        "closed": [p.id for p in reversed(closed)],
    }


def _priorities(tasks: list[Item]) -> list[dict[str, int]]:
    seen = Counter(t.priority for t in tasks if not t.terminal)
    return [{"priority": p, "open": n} for p, n in sorted(seen.items())]


def _waves(tasks: list[Item]) -> list[dict[str, Any]]:
    waves: dict[int, Counter] = {}
    spellings: dict[int, set[str]] = {}
    for t in tasks:
        tags: dict[int, set[str]] = {}
        for tag in t.tags:
            if m := _WAVE.fullmatch(tag):
                tags.setdefault(int(m.group(1)), set()).add(tag)
        key = "done" if t.state == DONE else "abandoned" if t.state == ABANDONED else "open"
        for n, seen in tags.items():  # a task tagged both ways counts once
            waves.setdefault(n, Counter())[key] += 1
            spellings.setdefault(n, set()).update(seen)
    return [
        {
            "wave": n,
            "open": c["open"],
            "done": c["done"],
            "abandoned": c["abandoned"],
            "spellings": sorted(spellings[n]),
        }
        for n, c in sorted(waves.items())
    ]


def _chain(st: State, cfg: Config, phase: str) -> dict[str, Any]:
    if chain_cycles(st, phase, cfg=cfg):
        return {"length": 0, "ids": [], "reason": "dependency cycle: see `ddflow loops`"}
    ids = critical_path(st, phase, cfg)
    return {"length": len(ids), "ids": ids, "reason": ""}


def build(
    st: State, cfg: Config, inputs: Mapping[str, Any], phase: str = "", full: bool = False
) -> dict[str, Any]:
    """The figures. ``inputs``: ``plan`` (a scheduler plan, splitting the open tasks) and
    ``changes`` (``since`` and the ids per kind of change). Lists are cut at
    ``[delta].data_rows`` (``full`` lifts it where ``[output].allow_full`` lets it) and the
    cut is counted as ``<key>_more``; the counts are never cut."""
    tasks = st.tasks(phase)
    changes = dict(inputs["changes"])
    since = changes.pop("since")
    data: dict[str, Any] = {
        "tasks": _tasks(st, inputs["plan"], phase),
        "bugs": _bugs(st, cfg, phase),
        "phases": _phase_rows(st, phase),
        "priority": _priorities(tasks),
        "waves": _waves(tasks),
        "chain": _chain(st, cfg, phase),
        "changes": {
            "since": since,
            "counts": {k: len(v) for k, v in changes.items()},
            **changes,
        },
    }
    if not (full and cfg.output.allow_full):
        _cut(data, cfg.delta.data_rows)
    return data


def _cut(data: dict[str, Any], cap: int) -> None:
    """Cut every list of the nested figures to ``cap`` rows (0: no cut), counting the rest.
    The chain stays whole: its length is the figure and a cut chain is not a chain."""
    if cap <= 0:
        return
    for name in ("bugs", "phases", "changes"):
        part = data[name]
        for key, value in list(part.items()):
            if isinstance(value, list) and len(value) > cap:
                part[key] = value[:cap]
                part[f"{key}_more"] = len(value) - cap
    for name in ("priority", "waves"):
        if len(data[name]) > cap:
            data[f"{name}_more"] = len(data[name]) - cap
            data[name] = data[name][:cap]


def _listing(rows: list[str], more: int, cap: int, lift: str) -> list[str]:
    """``rows`` cut to ``cap`` text lines, the rest (and ``more`` cut before) counted."""
    shown = rows[:cap] if cap >= 0 else rows
    left = len(rows) - len(shown) + more
    return [f"  {r}" for r in shown] + ([f"  +{left} more ({lift})"] if left else [])


def _named(ids: list[str], more: int) -> str:
    if not ids:
        return f"+{more} more" if more else "none"
    return ", ".join(ids) + (f" +{more} more" if more else "")


def text(data: Mapping[str, Any], cfg: Config, full: bool = False) -> str:
    """The human form: one headline per figure and ``[delta].rows`` lines under it."""
    lifted = full and cfg.output.allow_full
    cap = -1 if lifted else cfg.delta.rows
    lift = "--full" if cfg.output.allow_full else "[delta].rows"

    def rows(items: list[str], more: int = 0) -> list[str]:
        return _listing(items, more, cap, lift)

    def ids(part: Mapping[str, Any], key: str) -> str:
        shown = part[key] if cap < 0 else part[key][:cap]
        return _named(shown, len(part[key]) - len(shown) + part.get(f"{key}_more", 0))

    tasks, bugs, phases = data["tasks"], data["bugs"], data["phases"]
    chain, changes = data["chain"], data["changes"]
    states = ", ".join(f"{n} {k.replace('_', ' ')}" for k, n in tasks.items() if k != "total" and n)
    severity = ", ".join(f"{n} {k}" for k, n in bugs["open_by_severity"].items() if n)
    out = [
        f"Tasks: {tasks['total']} ({states or 'none'})",
        f"Bugs: {bugs['total']} ({bugs['open']} open, {bugs['fixed']} fixed, "
        f"{bugs['invalid']} invalid); open by severity: {severity or 'none'}",
        f"  {bugs['open_without_fix_task']} open without a fix task: {ids(bugs, 'without_fix_task')}",
        f"Phases: {phases['total']} ({phases['done']} closed, {phases['open']} open, "
        f"{phases['abandoned']} abandoned); open/done/abandoned, most open first:",
        *rows(
            [f"{r['id']}: {r['open']}/{r['done']}/{r['abandoned']}" for r in phases["rows"]],
            phases.get("rows_more", 0),
        ),
        "Nearest to closed (open tasks left):",
        *rows(
            [f"{r['id']}: {r['open']} left, {r['done']} done" for r in phases["nearest"]],
            phases.get("nearest_more", 0),
        ),
        f"Closed, newest first: {ids(phases, 'closed')}",
        "Open by priority:",
        *rows(
            [f"priority {r['priority']}: {r['open']}" for r in data["priority"]],
            data.get("priority_more", 0),
        ),
        "Waves: open/done/abandoned",
        *rows(
            [
                f"wave {r['wave']}: {r['open']}/{r['done']}/{r['abandoned']}"
                f" ({', '.join(r['spellings'])})"
                for r in data["waves"]
            ],
            data.get("waves_more", 0),
        ),
    ]
    links = chain["ids"] if cap < 0 else chain["ids"][:cap]
    tail = (
        f" -> +{chain['length'] - len(links)} more ({lift})" if len(links) < chain["length"] else ""
    )
    out.append(
        f"Longest open chain: {chain['reason'] or chain['length']}"
        + (f": {' -> '.join(links)}{tail}" if links else "")
    )
    counts = changes["counts"]
    out.append(
        f"Since {changes['since']}: "
        + ", ".join(f"{n} {k.replace('_', ' ')}" for k, n in counts.items())
    )
    out.extend(f"  {k.replace('_', ' ')}: {ids(changes, k)}" for k, n in counts.items() if n)
    return "\n".join(out) + "\n"
