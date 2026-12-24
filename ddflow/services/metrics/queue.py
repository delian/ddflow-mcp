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
from ...core.records.content import STOPPED_FAILING
from ...core.schedule import chain_cycles, critical_path
from ..completion.rules import fixes_of

#: ``wave:3`` and the older hand-written ``wave3``: the same wave, and both are in the log.
_WAVE = re.compile(r"wave:?(\d+)")


def _tasks(st: State, plan: Any, phase: str) -> dict[str, int]:
    tot = PR.queue_totals(st, plan=plan, phase=phase)
    return {**tot.counts, "total": tot.total}


def _under(st: State, phase: str) -> set[str]:
    """The phase and every task under it."""
    return {phase, *(t.id for t in st.tasks(phase))}


def _phase_bugs(st: State, cfg: Config, phase: str) -> list:
    """The phase's bugs (all of them without ``phase``): found on its items, linked to a fix
    task under it, or named by one of its tasks (`fixes_of`, a hand-filed `fix-<bug>`)."""
    bugs = list(st.bugs.values())
    if not phase:
        return bugs
    under = _under(st, phase)
    named = {b for t in under for b in fixes_of(st, t, cfg)}
    return [b for b in bugs if b.id in named or b.item in under or b.fix_task in under]


def _bugs(st: State, cfg: Config, phase: str, inputs: Mapping[str, Any]) -> dict[str, Any]:
    bugs = _phase_bugs(st, cfg, phase)
    unfiled, order, bucket = inputs["unfiled"], inputs["severities"], inputs["severity"]
    # ``unfiled`` is `bug file_tasks`' answer (the link a bug carries). A task also covers a
    # bug by naming it (a hand-filed `fix-<bug>`), read in one pass over the items.
    covered = {b for i in st.live_items() if not i.terminal for b in fixes_of(st, i.id, cfg)}
    severity = dict.fromkeys(order, 0)
    without = []
    for b in bugs:
        if not b.open:
            continue
        severity[bucket(b)] += 1
        # a DONE fix task (the bug was reopened) is not an open one, whatever the link says
        linked = st.items.get(b.fix_task)
        if b.id not in covered and (b.id in unfiled or (linked is not None and linked.terminal)):
            without.append(b)
    without.sort(key=lambda b: (order.index(bucket(b)), b.id))
    by_state = Counter(b.resolution or "open" for b in bugs)
    return {
        "total": len(bugs),
        "open": by_state["open"],
        "fixed": by_state["fixed"],
        "invalid": by_state["invalid"],
        **({STOPPED_FAILING: n} if (n := by_state[STOPPED_FAILING]) else {}),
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
    live = [r for p, r in zip(phases, rows, strict=True) if not p.terminal]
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
    if chain_cycles(st, phase, cfg=cfg, skip_abandoned=True):
        return {"length": 0, "ids": [], "reason": "dependency cycle: see `ddflow loops`"}
    ids = critical_path(st, phase, cfg, skip_abandoned=True)
    return {"length": len(ids), "ids": ids, "reason": ""}


def _changes(st: State, cfg: Config, inputs: Mapping[str, Any], phase: str) -> dict[str, Any]:
    """What changed since the window's start: the ids per kind of change, and their counts."""
    changes = dict(inputs["changes"])
    since = changes.pop("since")
    if phase:
        items = _under(st, phase)
        bugs = {b.id for b in _phase_bugs(st, cfg, phase)}
        changes = {
            k: [i for i in v if i in (bugs if k.startswith("bugs_") else items)]
            for k, v in changes.items()
        }
    return {"since": since, "counts": {k: len(v) for k, v in changes.items()}, **changes}


def build(st: State, cfg: Config, inputs: Mapping[str, Any], phase: str = "") -> dict[str, Any]:
    """The figures, uncut (see `cut`). ``inputs``: ``plan`` (a scheduler plan, splitting the
    open tasks), ``unfiled`` (the open bugs `bug file_tasks` would file a task for),
    ``severity`` with its ``severities`` order and ``changes`` (``since`` and the ids per kind
    of change)."""
    tasks = st.tasks(phase)
    return {
        "tasks": _tasks(st, inputs["plan"], phase),
        "bugs": _bugs(st, cfg, phase, inputs),
        "phases": _phase_rows(st, phase),
        "priority": _priorities(tasks),
        "waves": _waves(tasks),
        "chain": _chain(st, cfg, phase),
        "changes": _changes(st, cfg, inputs, phase),
    }


def cut(data: dict[str, Any], cfg: Config, full: bool = False) -> None:
    """Cut every list of the nested figures to ``[delta].data_rows`` rows (0: no cut; ``full``
    lifts it where ``[output].allow_full`` lets it), counting the rest as ``<key>_more``.
    The chain keeps its whole ``length``; only the ids listed are cut. The counts are never
    cut. Call it after `text`, which has its own limit."""
    cap = cfg.delta.data_rows
    if cfg.output.allow_full:
        if cap <= 0 or full:
            return
    elif cap <= 0:  # locked: 0 does not lift the cut, the shipped limit applies
        cap = type(cfg.delta)().data_rows
    for name in ("bugs", "phases", "changes", "chain"):
        part = data[name]
        for key, value in list(part.items()):
            if isinstance(value, list) and len(value) > cap:
                part[key] = value[:cap]
                part[f"{key}_more"] = len(value) - cap
    for name in ("priority", "waves"):
        if len(data[name]) > cap:
            data[f"{name}_more"] = len(data[name]) - cap
            data[name] = data[name][:cap]


def _listing(rows: list[str], cap: int, lift: str) -> list[str]:
    """``rows`` cut to ``cap`` text lines (-1: all), the rest counted."""
    shown = rows[:cap] if cap >= 0 else rows
    left = len(rows) - len(shown)
    return [f"  {r}" for r in shown] + ([f"  +{left} more ({lift})"] if left else [])


def _named(ids: list[str], more: int) -> str:
    if not ids:
        return f"+{more} more" if more else "none"
    return ", ".join(ids) + (f" +{more} more" if more else "")


class _View:
    """How much of each list the text shows: ``[delta].rows`` lines, all of them when ``full``."""

    def __init__(self, cfg: Config, full: bool) -> None:
        self.cap = -1 if full and cfg.output.allow_full else cfg.delta.rows
        self.lift = "--full" if cfg.output.allow_full else "[delta].rows"

    def rows(self, items: list[str]) -> list[str]:
        """Detail lines; none at all when ``[delta].rows`` is 0 (headlines only)."""
        if not self.cap:
            return []
        return _listing(items, self.cap, self.lift)

    def ids(self, part: Mapping[str, Any], key: str) -> str:
        shown = part[key] if self.cap < 0 else part[key][: self.cap]
        return _named(shown, len(part[key]) - len(shown))


def _counted(counts: Mapping[str, int], skip: str = "") -> str:
    return ", ".join(f"{n} {k.replace('_', ' ')}" for k, n in counts.items() if n and k != skip)


def _head_lines(data: Mapping[str, Any], v: _View) -> list[str]:
    tasks, bugs = data["tasks"], data["bugs"]
    severity = _counted(bugs["open_by_severity"])
    return [
        f"Tasks: {tasks['total']} ({_counted(tasks, 'total') or 'none'})",
        f"Bugs: {bugs['total']} ({bugs['open']} open, {bugs['fixed']} fixed, "
        f"{bugs['invalid']} invalid"
        + (f", {bugs[STOPPED_FAILING]} stopped failing" if STOPPED_FAILING in bugs else "")
        + f"); open by severity: {severity or 'none'}",
        f"  {bugs['open_without_fix_task']} open without a fix task"
        + (f": {v.ids(bugs, 'without_fix_task')}" if v.cap else ""),
    ]


def _phase_lines(phases: Mapping[str, Any], v: _View) -> list[str]:
    return [
        f"Phases: {phases['total']} ({phases['done']} closed, {phases['open']} open, "
        f"{phases['abandoned']} abandoned); open/done/abandoned, most open first:",
        *v.rows(
            [f"{r['id']}: {r['open']}/{r['done']}/{r['abandoned']}" for r in phases["rows"]],
        ),
        "Nearest to closed (open tasks left):",
        *v.rows(
            [f"{r['id']}: {r['open']} left, {r['done']} done" for r in phases["nearest"]],
        ),
        *([f"Closed, newest first: {v.ids(phases, 'closed')}"] if v.cap else []),
    ]


def _table_lines(data: Mapping[str, Any], v: _View) -> list[str]:
    return [
        "Open by priority:",
        *v.rows(
            [f"priority {r['priority']}: {r['open']}" for r in data["priority"]],
        ),
        "Waves: open/done/abandoned",
        *v.rows(
            [
                f"wave {r['wave']}: {r['open']}/{r['done']}/{r['abandoned']}"
                f" ({', '.join(r['spellings'])})"
                for r in data["waves"]
            ],
        ),
    ]


def _chain_line(chain: Mapping[str, Any], v: _View) -> str:
    if not v.cap:
        return f"Longest open chain: {chain['reason'] or chain['length']}"
    links = chain["ids"] if v.cap < 0 else chain["ids"][: v.cap]
    left = chain["length"] - len(links)
    tail = f" -> +{left} more ({v.lift})" if left else ""
    path = f": {' -> '.join(links)}{tail}" if links else ""
    return f"Longest open chain: {chain['reason'] or chain['length']}{path}"


def _change_lines(changes: Mapping[str, Any], v: _View) -> list[str]:
    counts = changes["counts"]
    head = ", ".join(f"{n} {k.replace('_', ' ')}" for k, n in counts.items())
    return [
        f"Since {changes['since']}: {head}",
        *(
            f"  {k.replace('_', ' ')}: {v.ids(changes, k)}"
            for k, n in counts.items()
            if n and v.cap
        ),
    ]


def text(data: Mapping[str, Any], cfg: Config, full: bool = False) -> str:
    """The human form: one headline per figure and ``[delta].rows`` lines under it."""
    v = _View(cfg, full)
    out = [
        *_head_lines(data, v),
        *_phase_lines(data["phases"], v),
        *_table_lines(data, v),
        _chain_line(data["chain"], v),
        *_change_lines(data["changes"], v),
    ]
    return "\n".join(out) + "\n"
