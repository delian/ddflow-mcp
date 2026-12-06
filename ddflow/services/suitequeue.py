"""Who goes next in the full-suite queue: classes, cost-aware order, aging, fair share, an ETA.

Pure ordering over what the tickets say, plus a small per-host store of measured run seconds that
predicts a ticket's cost (SQ-priority-fair-queue; R-suite-lock-principles-2026-11-12).

Order, with ``waiting`` = the live tickets:

1. a ticket that has waited ``[suites].max_wait_factor`` times its own predicted cost -- or
   ``[suites].overdue_share`` of the wait budget ``[ci].suite_wait_s``, whichever comes first -- is OVERDUE and goes
   first (oldest first): nothing waits past that bound whatever arrives behind it. The budget
   cap matters for a long run: 3 x a 25-minute suite is far past a 30-minute budget, so without
   it the waiter gave up before aging could ever move it to the head (B726e5a138c, Bfba63e012d);
2. then by class: a fix of red main and the merge-queue integrator first, then a phase's closing
   run, then an item's run, then a baseline measurement;
3. within a class the shortest predicted run first (a short run ahead of a long one cuts the mean
   wait); ties by arrival;
4. then the fair share: one agent leads at most ``[suites].agent_share`` of the waiting tickets,
   its others queue behind the rest (never dropped: a lone agent keeps its own order).

A cost of 0 means unknown and counts as ``[suites].default_cost_s``."""

from __future__ import annotations

import contextlib
import json
import math
import re
import statistics
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from ..adapters.proc import current_pid
from ..infra import fsio

#: The classes, highest first. A ticket of any other class ranks as an item.
CLASSES = ("red_main", "integrator", "phase", "item", "baseline")
ITEM = "item"
COSTS = "costs.json"
SECONDS_PER_MINUTE = 60


def overdue_cap(wait_budget_s: float, share: float) -> float:
    """The waited seconds after which any ticket is overdue: ``share`` (`[suites].overdue_share`)
    of the wait budget (`[ci].suite_wait_s`); ``inf`` for a budget of 0 or less (no cap)."""
    return wait_budget_s * share if wait_budget_s > 0 else math.inf


@dataclass(frozen=True)
class Waiting:
    """One live ticket as the order sees it."""

    name: str
    klass: str
    cost_s: float
    agent: str
    waited_s: float
    #: This ticket's own aging cap, as its note records it (`overdue_cap` of its OWNER's wait
    #: budget and share): every waiter then agrees on who is overdue, whatever its own config.
    cap_s: float = math.inf


@dataclass
class SuiteSample:
    """Whether a slot hold measured the duration of a completed run."""

    completed: bool = True

    def record(self, directory: Path, scope: str, seconds: float, *, keep: int) -> None:
        if self.completed:
            record_cost(directory, scope, seconds, keep=keep)


def classify(holder: str, patterns: dict[str, list[str]]) -> str:
    """The class of a ticket from its holder label: the first class (in rank order) one of whose
    patterns the label matches; an item when none does."""
    for klass in CLASSES:
        if any(re.search(p, holder) for p in patterns.get(klass, ())):
            return klass
    return ITEM


def _rank(klass: str) -> int:
    return CLASSES.index(klass) if klass in CLASSES else CLASSES.index(ITEM)


def order(
    waiting: list[Waiting],
    *,
    max_wait_factor: float,
    agent_share: float,
    default_cost_s: float,
    overdue_cap_s: float,
) -> list[Waiting]:
    """``waiting`` in the order the slots are offered (see the module docstring);
    ``overdue_cap_s`` (`overdue_cap`) bounds the aging so it is reachable within the wait;
    required, so no caller can silently fall back to the unreachable cost-only bound."""

    def cost(w: Waiting) -> float:
        return w.cost_s if w.cost_s > 0 else default_cost_s

    def overdue(w: Waiting) -> bool:
        return w.waited_s >= min(max_wait_factor * max(cost(w), 1.0), w.cap_s, overdue_cap_s)

    def key(w: Waiting) -> tuple:
        if overdue(w):  # first, oldest first
            return (0, 0, 0.0, -w.waited_s)
        return (1, _rank(w.klass), cost(w), -w.waited_s)

    ranked = sorted(waiting, key=key)
    if len({w.agent for w in ranked}) <= 1:
        return ranked  # nobody to be fair to
    cap = max(1, math.ceil(agent_share * len(ranked)))
    seen: dict[str, int] = {}
    kept: list[Waiting] = []
    deferred: list[Waiting] = []
    for w in ranked:
        seen[w.agent] = seen.get(w.agent, 0) + 1
        # The aging bound outranks the share: an overdue run is never deferred, but it counts
        # against its agent's cap, so the agent's other runs wait behind everybody else's.
        (kept if overdue(w) or seen[w.agent] <= cap else deferred).append(w)
    return kept + deferred


def estimate(
    ordered: list[Waiting], name: str, *, free_in_s: list[float], default_cost_s: float = 600.0
) -> dict:
    """Where ``name`` stands: its place, the tickets ahead, the seconds it should wait and its own
    predicted run. ``free_in_s`` is when each slot frees (0 for an idle one, the running suite's
    remaining seconds for a held one); the tickets ahead take the earliest-free slot in turn, and
    ``name`` waits for the earliest that is left. An unknown cost counts as ``default_cost_s``."""
    names = [w.name for w in ordered]
    at = names.index(name) if name in names else len(names)

    def cost(w: Waiting) -> float:
        return w.cost_s if w.cost_s > 0 else default_cost_s

    free = sorted(max(0.0, t) for t in free_in_s) or [0.0]
    for w in ordered[:at]:
        free.sort()
        free[0] += cost(w)
    mine = cost(ordered[at]) if at < len(ordered) else 0.0
    return {"position": at + 1, "ahead": at, "wait_s": min(free), "predicted_s": mine}


def _minutes(seconds: float) -> str:
    if seconds < SECONDS_PER_MINUTE:
        return f"{seconds:.0f}s"
    return f"{seconds / SECONDS_PER_MINUTE:.0f}m"


def say_estimate(est: dict) -> str:
    """What follows ``you are #4 in the queue``: ``estimated wait 14m (3 ahead, predicted 31m)``."""
    return (
        f"estimated wait {_minutes(est['wait_s'])} "
        f"({est['ahead']} ahead, predicted {_minutes(est['predicted_s'])})"
    )


# -- the cost store -------------------------------------------------------------------------


def _read(directory: Path) -> dict[str, list[float]]:
    try:
        data = json.loads((directory / COSTS).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def record_cost(directory: Path, key: str, seconds: float, *, keep: int) -> None:
    """Remember that a run of ``key`` (its gate and scope) took ``seconds``: the newest ``keep``."""
    directory.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError, fsio.LockTimeout):
        with fsio.file_lock(directory / "costs.lock", 5.0):
            data = _read(directory)
            runs = [float(x) for x in data.get(key, []) if isinstance(x, int | float)]
            data[key] = [*runs, float(seconds)][-max(1, keep) :]
            fsio.replace_text(directory / COSTS, json.dumps(data), fsync=False)


def predicted_cost(directory: Path, key: str, *, keep: int) -> float:
    """The median of the newest ``keep`` measured runs of ``key``; 0.0 (unknown) with none."""
    runs = [x for x in _read(directory).get(key, []) if isinstance(x, int | float)]
    return float(statistics.median(runs[-max(1, keep) :])) if runs else 0.0


# -- the ticket's note ----------------------------------------------------------------------


def write_note(path: Path, klass: str, cost_s: float, agent: str, cap_s: float = 0.0) -> None:
    """The ticket's note; ``cap_s`` is the ticket's own aging cap (`overdue_cap` of its owner's
    wait budget and share), which every observer reads verbatim (0: none recorded)."""
    body: dict[str, Any] = {"class": klass, "cost_s": cost_s, "agent": agent}
    if 0 < cap_s < math.inf:
        body["cap_s"] = cap_s
    with contextlib.suppress(OSError):
        fsio.write_in_place(path, json.dumps(body))


def read_note(path: Path) -> dict[str, Any]:
    try:
        note = json.loads(path.read_text() or "{}")
    except (OSError, ValueError):
        return {}
    return note if isinstance(note, dict) else {}


def write_holder_note(
    note: Path, holder: str, now: float, ticket: tuple[str, float, str, float] | None, run_id: str
) -> None:
    """Record the active slot's holder and available cost prediction."""
    body: dict[str, Any] = {
        "holder": holder,
        "pid": current_pid(),
        "at": now,
        "at_iso": datetime.fromtimestamp(now).astimezone().strftime("%H:%M:%S"),
    }
    if run_id:
        body["run_id"] = run_id
    if ticket is not None:
        body["cost_s"] = ticket[1]
    fsio.replace_text(note, json.dumps(body), fsync=False)


def slot_remaining(notes: Iterable[Path], now: float, default_cost_s: float) -> list[float]:
    """Estimate each held slot's remaining time from its note."""
    busy = []
    for path in notes:
        left = float(default_cost_s)
        held = read_note(path)
        with contextlib.suppress(ValueError, TypeError, KeyError):
            if held.get("cost_s"):
                left = max(0.0, float(held["cost_s"]) - (now - float(held["at"])))
        busy.append(left)
    return busy
