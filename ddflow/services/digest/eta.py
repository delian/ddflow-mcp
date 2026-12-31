"""When a phase may be done: a labelled range from two methods, or `unavailable` (OD-digest, D-OD-Q5).

The low end is `metrics.forecast`'s critical path: the longest chain of unfinished work, as if agents were
unlimited. The high end is the pace: what is left at the speed work was finished over `[digest].eta_window`,
never below the forecast's own cautious end. A chain link that waits for another item's files now adds the
usual wait for files. Pure: facts, state, config and `now` in, the same figures out.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass
from typing import Any

from ...config import Config
from ...core import clock
from ...core import progress as PR
from ...core.model import State
from ...core.records.items import WORK_KINDS
from ..eta.data import lease_waits
from ..metrics.facts import Facts
from ..metrics.forecast import forecast
from ..metrics.stats import percentile
from .entry import Entry
from .render import age

IGNORES = "ignores rework"
_MEDIAN = 50


@dataclass(frozen=True)
class Pace:
    """How fast work was finished lately. ``per_s`` is None when too little was (``reason``)."""

    per_s: float | None
    samples: int
    basis: str = ""
    reason: str = ""


@dataclass(frozen=True)
class Estimate:
    phase: str
    available: bool = False
    #: Why there is no range.
    reason: str = ""
    low_s: float | None = None
    high_s: float | None = None
    confidence: str = ""
    #: Why the confidence is low.
    doubt: str = ""
    method: str = ""
    remaining: int = 0
    pace_s: float | None = None
    files_wait_s: float = 0.0
    #: Queue entries whose answer something in the phase waits for.
    answers: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), "estimate": True, "answers": list(self.answers)}


def finished_since(facts: Facts, st: State, start: float) -> list[str]:
    """The work items claimed and first completed after ``start``. One completed without a claim (an
    import, a fold) says nothing about pace."""
    return [
        s.item
        for s in facts.spans.values()
        if s.cycle_s is not None
        and (s.completed_at or 0.0) > start
        and (it := st.items.get(s.item)) is not None
        and it.kind in WORK_KINDS
    ]


def pace(facts: Facts, st: State, cfg: Config, now: float, phase: str) -> Pace:
    """The phase's own speed when it finished enough in the window, else an equal share of the project's
    among the phases that moved."""
    begun = min(
        (s.added_at for s in facts.spans.values() if s.added_at is not None),
        default=now,
    )
    window = min(clock.parse_duration(cfg.digest.eta_window), now - begun)
    done = finished_since(facts, st, now - window)
    need = max(int(cfg.metrics.min_samples), 1)
    phases = [PR.phase_of(st, i) for i in done]
    own = phases.count(phase)
    over = f"in {age(window)}"
    if window > 0 and own >= need:
        return Pace(own / window, own, f"{own} finished {over}")
    if window > 0 and len(done) >= need:
        moving = len({phase, *phases} - {""})
        basis = f"an equal share of the {len(done)} the project finished {over}"
        return Pace(len(done) / window / moving, len(done), basis)
    return Pace(None, len(done), reason=f"{len(done)} finished {over}, need {need}")


def remaining(st: State, phase: str, chain: Sequence[str]) -> int:
    """Unfinished work in the phase, and the work outside it that its longest chain waits for."""
    inside = {t.id for t in st.tasks(phase) if not t.terminal}
    return len(inside | {i for i in chain if st.items[i].kind != "phase"})


def _files_wait(facts: Facts, cfg: Config, links: int) -> float:
    """``links`` times the median wait for another item's files; 0 when too few waits are on record."""
    waits = lease_waits(facts, list(facts.spans.values()))
    if not links or len(waits) < max(int(cfg.metrics.min_samples), 1):
        return 0.0
    return links * (percentile(waits, _MEDIAN) or 0.0)


def _answers(
    st: State, phase: str, chain: Sequence[str], pending: Iterable[Entry]
) -> tuple[str, ...]:
    ours = {phase, *chain, *(t.id for t in st.tasks(phase) if not t.terminal)}
    return tuple(e.id for e in pending if ours.intersection(e.blocks))


def estimate(
    facts: Facts,
    st: State,
    cfg: Config,
    now: float,
    phase: str,
    *,
    pending: Iterable[Entry] = (),
    contended: Iterable[str] = (),
) -> Estimate:
    """The range for ``phase``. ``pending``: the operator's open queue entries; ``contended``: items that
    wait for another item's files now."""
    path = forecast(facts, st, cfg, now, phase)
    chain = path["chain"]
    left = remaining(st, phase, chain)
    speed = pace(facts, st, cfg, now, phase)
    pace_s = None if speed.per_s is None else left / speed.per_s
    base = {
        "phase": phase,
        "remaining": left,
        "pace_s": pace_s,
        "answers": _answers(st, phase, chain, pending),
    }
    if not path["available"]:
        return Estimate(reason=path["reason"], **base)
    wait = _files_wait(facts, cfg, len(set(chain) & set(contended)))
    alone = path["low_s"]
    high = max(path["high_s"], pace_s or 0.0) + wait
    doubt = ""
    if pace_s is None:
        doubt = f"one method only: pace unavailable ({speed.reason})"
    elif max(alone, pace_s) > cfg.digest.eta_disagree * max(min(alone, pace_s), 1.0):
        doubt = f"the methods disagree: chain {age(alone)}, pace {age(pace_s)}"
    chained = f"chain of {len(chain)}, {sum(path['samples'].values())} finished items"
    return Estimate(
        available=True,
        low_s=alone + wait,
        high_s=high,
        confidence="low" if doubt else "normal",
        doubt=doubt,
        method=f"{chained}" + (f"; pace: {speed.basis}" if speed.basis else ""),
        files_wait_s=wait,
        **base,
    )


def line(e: Estimate) -> str:
    """`estimate 2d 4h to 5d + your answers (decide:X)  [chain of 3, ...; low confidence: ...]`."""
    plus = f" + your answers ({', '.join(e.answers)})" if e.answers else ""
    if not e.remaining:
        return "nothing left to do"
    if not e.available:
        alone = f"; at the present pace alone about {age(e.pace_s)}" if e.pace_s else ""
        return f"estimate unavailable: {e.reason}{alone}{plus}"
    files = f", {age(e.files_wait_s)} of it waiting for files" if e.files_wait_s else ""
    low = f"; low confidence: {e.doubt}" if e.doubt else ""
    span = f"{age(e.low_s or 0.0)} to {age(e.high_s or 0.0)}"
    return f"estimate {span}{files}{plus}  [{e.method}; {IGNORES}{low}]"
