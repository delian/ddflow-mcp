"""Which lanes are BLOCKED: the one definition (SL-blocked-state).

A live lease is blocked only when ddflow's records show it:

* an approval or question its holder asked about the item (or a pin re-record it asked for),
  still pending for a person after `[schedule].blocked_after_s`; or
* a recorded wait on another item or a locked file: a refused widening of the lease
  that still has a holder in its way, or a live `ddflow wait` of the holder.

Nothing else is evidence. A silent or stale lane, a lane running a gate (tests, a review) or a
job, a quota pause, a parked item and a lapsed lease are not blocked. Every view reads this
module: a second definition would let `status` call blocked what another count does not.

Ports and adapters: a service over the folded state and the two machine-local registries
(`gates.running` markers, `waits` registrations); no new port. The clock is an argument.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from ..core import clock
from ..core.handlers.asks import APPROVAL, PENDING, asks_of, status
from . import jobs as JOBS
from . import waiting as WG
from . import waits as WT
from .approvals import question as Q
from .gates import running as RUN
from .lanes import states as S
from .lanes.ledger import Lane
from .pause_note import PIN_VERB


@dataclass(frozen=True)
class Blocked:
    item: str
    holder: str
    kind: str  #: "approval" | "question" | "wait"
    on: tuple[str, ...]  #: the ask ids, or the items waited for
    since: float  #: epoch seconds the oldest of them began

    def text(self, now: float) -> str:
        what = f"{self.kind} " if self.kind != "wait" else ""
        age = clock.fmt_age(max(0.0, now - self.since))
        return f"waiting on {what}{', '.join(self.on)} for {age}"


def _asked(state, item: str, holder: str, now: float) -> list[tuple[float, str, str]]:
    """(since, kind, ask id) of ``holder``'s asks about ``item`` that wait for a person."""
    out = []
    for r in asks_of(state).values():
        if r["requested_by"] != holder or r["bot_answerable"] or status(r, now) != PENDING:
            continue
        # A pin request names the pin, not an item: it is the asker's tree that waits.
        if r["verb"] == PIN_VERB or Q.record_of(r).get("item") == item:
            kind = APPROVAL if r["type"] == APPROVAL else "question"
            out.append((clock.epoch(r["requested_at"], default=now), kind, r["id"]))
    return out


def _waited(state, cfg, item: str, holder: str, lease, waits, now: float) -> list[tuple]:
    """(since, "wait", item waited for) of the recorded waits of ``item``'s lane."""
    out = []
    w = WG.standing(state, cfg, now).get(item)
    # Only a wait made under THIS lease (a refused widening): a refused claim of another item
    # says nothing about whether the lane can go on with the one it holds.
    if w is not None and w["holder"] == holder and w["lease_event"] == lease.event:
        out += [
            (w["since"], "wait", e["item"])
            for e in WG.edges(state, cfg, item, holder, w["globs"], now)
        ]
    for r in waits:
        # A real `ddflow wait` (a place in line that a refused claim holds is not one).
        if r.agent == holder and not r.woken and not r.asks:
            out += [(r.since, "wait", i) for i in r.waiting_on if i != item]
    return out


def _working(repo: Path, state, item: str) -> bool:
    """A gate run or a job is going for ``item``: its lane works, whatever it also waits for."""
    if RUN.live_runs(repo, item):
        return True
    return any(
        j.item == item and not j.ended_at and JOBS.status(j).state == "running"
        for j in state.jobs.values()
    )


def blocked(repo: Path, state, cfg, now: float) -> dict[str, Blocked]:
    """Item id -> why its live lease is blocked, for every one that is."""
    live = state.active_leases(now, cfg.lease.grace_s)
    if not live:
        return {}
    waits = WT.live_waiters(repo, now)
    delay = cfg.schedule.blocked_after_s
    out: dict[str, Blocked] = {}
    for item, lease in live.items():
        it = state.items.get(item)
        if it is None or it.removed or it.terminal or it.paused:
            continue
        asks = _asked(state, item, lease.holder, now)
        found = sorted(
            [  # only an ask is given time for its answer: a recorded wait blocks at once
                *(a for a in asks if now - a[0] >= delay),
                *_waited(state, cfg, item, lease.holder, lease, waits, now),
            ]
        )
        if not found or _working(repo, state, item):
            continue
        since, kind, _ = found[0]
        on = tuple(dict.fromkeys(f[2] for f in found if f[1] == kind))
        out[item] = Blocked(item, lease.holder, kind, on, since)
    return out


def mark(lanes: Sequence[Lane], found: dict[str, Blocked], now: float) -> list[Lane]:
    """The ledger with the blocked lanes saying so; every other lane is the same object."""
    return [_marked(ln, found.get(ln.item), now) for ln in lanes]


def _marked(ln: Lane, b: Blocked | None, now: float) -> Lane:
    if b is None or b.holder != ln.name or ln.state not in (*S.ACTIVE, *S.UNFINISHED):
        return ln
    return replace(ln, blocked=b.text(now))


def lines(found: dict[str, Blocked], now: float) -> list[str]:
    """One line per blocked lane, the longest blocked first."""
    return [
        f"{b.holder} on {b.item}: {b.text(now)}"
        for b in sorted(found.values(), key=lambda b: (b.since, b.item))
    ]
