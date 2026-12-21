"""The unattended resumer's plan: which stopped lanes to resume now, and why not the others (AD-unattended-resumer).

Pure: no write, no process, no clock of its own. The candidates are the rows of the RESUME LANES
plan (`services.resume_plan`: owner view, directives, recovery rows, gate pipeline: no new stored
state); the world is what the registry port read (live lanes, pause, pending approvals, held globs,
this lane's past attempts). A candidate is judged by the first rule that holds, so each skip names
one reason; `act` performs the RESUME verdicts and records every verdict.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .. import resume_plan as RP

RESUME, ADVISE, SKIP = "resume", "advise", "skip"


@dataclass(frozen=True)
class Policy:
    mode: str = "advise"
    lane_cap: int = 5
    per_tick: int = 2
    retries: int = 3
    backoff_s: int = 300
    window_s: int = 21600

    @classmethod
    def of(cls, cfg: Any) -> Policy:
        a = cfg.autodrive
        return cls(a.resume, a.lane_cap, a.per_tick, a.retries, a.backoff_s, a.window_s)


@dataclass(frozen=True)
class Candidate:
    """One RESUME LANES row: ``own`` says this controller owned the lane."""

    lane: str
    item: str
    cls: str
    epoch: int
    decided: bool = True
    own: bool = True


@dataclass(frozen=True)
class World:
    now: float
    live: int = 0  #: lanes running now
    paused: bool = False  #: the recorded dispatch pause (it drains, it does not resume)
    paused_lanes: frozenset[str] = frozenset()
    approvals: frozenset[str] = frozenset()  #: items with a pending approval
    held: Mapping[str, str] = field(default_factory=dict)  #: item -> a glob another lane holds
    attempts: Mapping[str, Sequence[float]] = field(default_factory=dict)  #: lane -> attempt times


@dataclass(frozen=True)
class Verdict:
    lane: str
    item: str
    epoch: int
    action: str
    reason: str = ""
    attempt: int = 0
    cls: str = (
        ""  #: the candidate's RESUME LANES class, kept so a later plan reads the record as before
    )


def _blocked(c: Candidate, w: World, p: Policy) -> tuple[str, int]:
    """(reason, attempts so far) the candidate may not be resumed, '' when nothing stops it."""
    recent = sorted(t for t in w.attempts.get(c.lane, ()) if w.now - t < p.window_s)
    n = len(recent)
    if c.cls == RP.PEER_LIVE:
        return "its owner is alive in another control session", n
    if not c.own:
        return "another controller owns it", n
    if c.cls not in RP.AUTO:
        return "needs a person's judgment (inspect the tree or merge)", n
    if not c.decided:
        return "its owner cannot be checked from here", n
    if w.paused or c.lane in w.paused_lanes:
        return "dispatch is paused: a pause drains and resumes nothing", n
    if c.item in w.approvals:
        return "its item waits on an operator approval", n
    if c.item in w.held:
        return f"its item waits on a held glob ({w.held[c.item]}): ddflow wait", n
    if n >= p.retries:
        return f"retry budget spent ({n} of {p.retries} in the window): the operator decides", n
    if n and w.now - recent[-1] < p.backoff_s * 2 ** (n - 1):
        return f"backing off after attempt {n}", n
    return "", n


def plan(cands: Sequence[Candidate], w: World, p: Policy) -> list[Verdict]:
    """One verdict per candidate, in order; none at all when the mode is off."""
    if p.mode == "off":
        return []
    out: list[Verdict] = []
    taken = 0
    for c in cands:
        why, n = _blocked(c, w, p)
        if not why and taken >= p.per_tick:
            why = f"per-tick limit {p.per_tick} reached"
        if not why and w.live + taken >= p.lane_cap:
            why = f"lane cap {p.lane_cap} reached ({w.live} live)"
        if why:
            out.append(Verdict(c.lane, c.item, c.epoch, SKIP, why, n, c.cls))
            continue
        taken += 1
        out.append(
            Verdict(
                c.lane, c.item, c.epoch, RESUME if p.mode == "auto" else ADVISE, "", n + 1, c.cls
            )
        )
    return out
