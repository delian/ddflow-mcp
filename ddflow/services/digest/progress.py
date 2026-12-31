"""How far each phase is and what the scheduler offers next (OD-digest). Pure: state and plan in, rows out."""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from ...core import progress as PR
from ...core.model import ABANDONED, DONE, RUNNING, State
from ...core.schedule import Plan

BAR = 10


@dataclass(frozen=True)
class PhaseRow:
    id: str
    title: str
    done: int
    live: int
    in_flight: int
    #: Ready items of this phase; `held` says why its other open ones cannot start, by reason.
    ready: int
    held: dict[str, int]

    def as_dict(self) -> dict[str, Any]:
        return dict(vars(self))


def is_phase(st: State, pid: str) -> bool:
    it = st.items.get(pid)
    return it is not None and it.kind == "phase" and not it.removed


def is_open(st: State, pid: str) -> bool:
    return is_phase(st, pid) and st.items[pid].state not in (DONE, ABANDONED)


def moving(st: State, touched: Collection[str], watch: Collection[str] = ()) -> list[str]:
    """The unfinished phases to show: the watched ones as named, then those with the most in flight, then
    those with the most ``touched`` (finished lately). Phases nobody works on are left out."""
    lately = Counter(PR.phase_of(st, i) for i in touched)
    flying = Counter(PR.phase_of(st, t.id) for t in st.live_items() if t.state == RUNNING)
    named = [p for p in dict.fromkeys(watch) if is_open(st, p)]
    rest = [
        p
        for p in sorted(
            {*lately, *flying} - {"", *named}, key=lambda p: (-flying[p], -lately[p], p)
        )
        if is_open(st, p)
    ]
    return [*named, *rest]


def rows(st: State, plan: Plan, phases: Collection[str]) -> list[PhaseRow]:
    ready = Counter(PR.phase_of(st, i.id) for i in plan.ready)
    held: dict[str, Counter] = {}
    for b in plan.blocked:
        held.setdefault(PR.phase_of(st, b.item), Counter())[b.reason] += 1
    out = []
    for p in phases:
        n = PR.phase_tally(st, p)
        flying = sum(t.state == RUNNING for t in st.tasks(p))
        why = dict(sorted(held.get(p, Counter()).items()))
        out.append(PhaseRow(p, st.items[p].title, n.done, n.live, flying, ready[p], why))
    return out


def _bar(done: int, live: int) -> str:
    # Floor, like every percentage here: a full bar means finished.
    full = BAR * done // live if live else BAR
    return "#" * full + "." * (BAR - full)


def _held(why: dict[str, int]) -> str:
    return ", ".join(f"{n} {reason}" for reason, n in why.items())


def phase_line(r: PhaseRow) -> str:
    why = f" (held: {_held(r.held)})" if r.held and not r.ready else ""
    return f"[{_bar(r.done, r.live)}] {r.id} {r.done}/{r.live}, {r.in_flight} in flight, {r.ready} ready{why}"


def held(plan: Plan) -> dict[str, int]:
    """Why the open items that are not ready cannot start, counted by the scheduler's own reasons."""
    return dict(sorted(Counter(b.reason for b in plan.blocked).items()))


def next_lines(plan: Plan, shown: int) -> list[str]:
    """What `ddflow next` would offer first, and why the rest is held."""
    if plan.ready:
        head = "next: " + ", ".join(i.id for i in plan.ready[:shown])
        extra = len(plan.ready) - shown
        out = [head + (f" (+{extra} ready)" if extra > 0 else "")]
    else:
        out = [] if plan.capped else ["next: nothing ready"]
    if plan.capped:
        extra = len(plan.capped) - shown
        more = f" +{extra} more" if extra > 0 else ""
        out.append(f"when a slot frees: {', '.join(plan.capped[:shown])}{more} ({plan.cap_note})")
    why = held(plan)
    return out + ([f"held: {_held(why)}"] if why else [])
