"""Which lanes wait with nothing to wake them (LN-ended-waiting-no-waker, r-no-silent-limbo).

A lane ends its turn while it waits: for an answer, for its detached job, for files another lane
holds. Something has to wake it then, and often nothing does: the harness stopped the background
command that ran `ddflow wait`, or there never was one. The lane then idles for hours, and while
its lease lasts the ledger still calls it `working`.

`flag` adds one line to a lane of the ledger (`Lane.no_waker`) and the step that resumes it
(`Lane.resume_step`). It classifies nothing anew: state, waits and last activity are the
ledger's, an ask's state is `asks.status`, a job's is `jobs.status`, a park's `parking.standing`.

It only shows. Acting on a condition that is met is the dispatcher's (AD-wake-conditions).

Ports and adapters: no new port. `flag` is a function of what it is given; `gather` reads this
clone's own files through the services that own them (`waits`, `inbox`, the lane registry, the gate
runs) and the process table through the port `adapters.proccontrol`."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

import ddflow.services.lanes.states as S

from ...adapters.proccontrol import DEFAULT as PROCS
from ...adapters.proccontrol import ProcControl
from ...config import Config
from ...core.clock import epoch, fmt_age
from ...core.handlers.asks import PENDING, asks_of
from ...core.handlers.asks import status as ask_status
from ...core.records import Job, State
from .. import inbox as IB
from .. import jobs as J
from .. import parking as PK
from .. import waiting as WG
from .. import waits as WT
from ..approvals.question import record_of
from ..approvals.wake import REASON as APPROVAL
from ..gates.running import live_runs, unproven_run
from ..procs.ledger import descends
from . import registry as REG
from .ended import NO_RESULT, UNFINISHED
from .jobwait import SUPERVISOR_ROLE
from .ledger import Lane
from .safe import safe

#: Things one lane's line names of each kind; the rest is a count.
LISTED = 4


@dataclass(frozen=True)
class Wakers:
    """What this clone knows of the things that wake a lane, by the name the lane writes as."""

    #: Lanes with a live `ddflow wait` process.
    waiting: frozenset[str] = frozenset()
    #: Lanes whose supervisor process runs: it resumes them.
    supervised: frozenset[str] = frozenset()
    #: Every lane `ddflow spawn` started, as the lane registry has it.
    spawned: Mapping[str, REG.Entry] = field(default_factory=dict)
    #: The messages about its approvals that a lane has not read: (the item, "" for none; text).
    unread: Callable[[str], Sequence[tuple[str, str]]] = lambda _lane: ()
    #: Whether a gate run of the item goes that none of these processes (the lane's jobs)
    #: started; None when that cannot be told.
    gate_by_hand: Callable[[str, Sequence[int]], bool | None] = lambda _item, _jobs: False
    #: What could not be read whole, so a waker may be missing here.
    unreadable: tuple[str, ...] = ()


def _by_hand(repo: Path, table: ProcControl, item: str, jobs: Sequence[int]) -> bool | None:
    """See `Wakers.gate_by_hand`. A live process whose marker does not prove what it is, and one
    that is gone from ``table``, cannot be told."""
    unsure = unproven_run(repo, item)
    for m in live_runs(repo, item):
        if m.pid in jobs or descends(table, m.pid, set(jobs)):
            continue
        if table.inspect(m.pid):
            return True
        unsure = True
    return None if unsure else False


def gather(repo: Path, cfg: Config, now: float, table: ProcControl = PROCS) -> Wakers:
    """The wakers registered in ``repo``'s own files."""
    entries, lanes_read = REG.entries_checked(repo)
    waiters, waits_read = WT.live_waiters_checked(repo, now)
    read = {"the lane registry": lanes_read, "the wait register": waits_read}
    return Wakers(
        # A place in line (`woken`) outlives its process on purpose: it wakes nobody.
        waiting=frozenset(w.agent for w in waiters if not w.woken),
        supervised=frozenset(e.holder or e.lane for e in entries if REG.supervisor_alive(e)),
        spawned={e.holder or e.lane: e for e in entries},
        unread=lambda lane: [
            (m.item, m.text)
            for m in IB.pending(repo, lane, ttl_s=cfg.lease.inbox_ttl_s)
            if m.reason == APPROVAL
        ],
        gate_by_hand=lambda item, jobs: _by_hand(repo, table, item, jobs),
        unreadable=tuple(what for what, whole in read.items() if not whole),
    )


def _open_item(st: State, item: str) -> bool:
    """``item`` can still be waited for (an id the queue does not know: nothing says it cannot)."""
    it = st.items.get(item)
    return it is None or not (it.terminal or it.removed)


def _asks(st: State, lane: str, now: float) -> list[str]:
    out = []
    for row in asks_of(st).values():
        if row["requested_by"] != lane or ask_status(row, now) != PENDING:
            continue
        if _open_item(st, str(record_of(row).get("item") or row["subject"])):
            out.append(f"the answer to {safe(row['id'])}")
    return out


def _jobs(st: State, lane: Lane, last: float) -> tuple[list[Job], list[str]]:
    """Its own jobs for work that is still open, on whatever item: the ones that run, and the
    ones that ended unseen. A job for no item counts only for a lane that has none either."""
    runs, over = [], []
    for j in st.jobs.values():
        if j.by != lane.name or j.role == SUPERVISOR_ROLE:
            continue
        if not _open_item(st, j.item) or (not j.item and lane.item):
            continue
        if j.ended_at:
            if epoch(j.ended_at) > last:
                over.append(f"job {safe(j.id)}")
        elif J.status(j).state in ("running", "elsewhere"):
            runs.append(j)
        else:
            over.append(f"job {safe(j.id)}")
    return runs, over


def _parked(st: State, cfg: Config, item: str, now: float) -> PK.Standing | None:
    row = next((r for r in PK.open_parks(st) if r["item"] == item), None)
    return PK.standing(st, cfg, row, now) if row is not None else None


def _quiet_enough(lane: Lane, cfg: Config, quiet_s: float) -> bool:
    """Whether the lane's turn is over as far as the log can tell: it stopped, or it has been
    silent for `[lanes].idle_s` or half its lease, whichever is shorter. A live `ddflow wait`
    renews the lease, so a lane whose wait was stopped is found while half its lease is left."""
    if lane.state in S.STOPPED:
        return True
    half = cfg.lease.ttl_s / 2
    return quiet_s >= (min(cfg.lanes.idle_s, half) if cfg.lanes.idle_s > 0 else half)


def _step(st: State, lane: Lane, wakers: Wakers, park: PK.Standing | None) -> str:
    """The command that resumes it. None when a waker could not be ruled out, and none for a run
    that left an end record: how it ended decides (`ended.move_for`), which the ledger says."""
    if wakers.unreadable or (lane.end_class and lane.state in S.UNFINISHED):
        return ""
    entry = wakers.spawned.get(lane.name)
    if entry is not None and _open_item(st, lane.item):
        # `spawn resume` refuses a run that was never settled (`services/spawn/resume`).
        return f"ddflow spawn {'resume' if REG.settled(entry) else 'status'} {safe(entry.lane)}"
    if park is not None and park.state in (PK.WAITING, PK.READY):
        return f"ddflow lanes resume {safe(lane.item)}"
    return f"ddflow lanes brief {safe(lane.name)}"


def _left(st: State, lane: Lane, now: float) -> str:
    it = st.items.get(lane.item)
    if lane.state not in S.ACTIVE or it is None or it.lease is None:
        return ""
    left = it.lease.renewed_at + it.lease.ttl_s - now
    return f"; its lease lapses in {fmt_age(left)}" if left > 0 else "; its lease is due to lapse"


def _listed(what: Sequence[str]) -> str:
    more = f" (+{len(what) - LISTED} more)" if len(what) > LISTED else ""
    return ", ".join(what[:LISTED]) + more


def _text(
    st: State,
    lane: Lane,
    open_: list[str],
    over: list[str],
    quiet: float,
    now: float,
    unreadable: tuple[str, ...],
) -> str:
    said = []
    if over:
        said.append(f"over, and it has not heard: {_listed(over)}")
    if open_:
        none = "no waker is registered" if not unreadable else "no waker was found"
        said.append(f"it waits for {_listed(open_)} and {none}")
    if unreadable:
        said.append(f"{' and '.join(unreadable)} could not be read, so it may still be woken")
    return f"{'; '.join(said)} (silent for {fmt_age(quiet)}{_left(st, lane, now)})"


def _told_when_answered(st: State, lane: Lane, cfg: Config, wakers: Wakers) -> bool:
    """An ended lane that ddflow started is resumed when its ask is answered: the conditions of
    `api/ask_wake`, which does it."""
    entry = wakers.spawned.get(lane.name)
    if entry is None or not REG.settled(entry):
        return False
    it = st.items.get(entry.item)
    return (
        cfg.wake.approval
        and cfg.wake.resume_ended
        and it is not None
        and it.is_work
        and not it.terminal
        and lane.end_class in (UNFINISHED, NO_RESULT)
    )


def _unsettled(lane: Lane, wakers: Wakers) -> str:
    entry = wakers.spawned.get(lane.name)
    if entry is None or REG.settled(entry):
        return ""
    stop = f"ddflow spawn stop {safe(entry.lane)}"
    return f"; its supervisor is gone and its run is not settled: once its agent is gone, {stop}"


@dataclass
class _Files:
    """One lane's waits for files, of items that can still be worked."""

    held: list[str] = field(default_factory=list)  #: another lane holds them
    free: list[str] = field(default_factory=list)  #: nobody does now


def _file_waits(st: State, cfg: Config, now: float) -> dict[str, _Files]:
    """Lane -> its waits. The record of a refused claim outlives the item it is about, so the
    waits of a finished item are left out here."""
    held = {r["item"]: r for r in WG.rows(st, cfg, now)}
    out: dict[str, _Files] = {}
    for item, wait in WG.standing(st, cfg, now).items():
        if not _open_item(st, item):
            continue
        mine = out.setdefault(wait["holder"], _Files())
        if item in held:
            mine.held.append(safe(WG.short(held[item])))
        else:
            mine.free.append(f"the files {safe(item)} waited for are free")
    return out


def _judge(
    lane: Lane,
    st: State,
    cfg: Config,
    now: float,
    wakers: Wakers,
    files: _Files,
    probe: Callable[[str], float] | None,
) -> Lane:
    """``lane``, silent and without a live waiter or supervisor, with what it waits for."""
    last = max(lane.last_event, lane.heartbeat)
    runs, over = _jobs(st, lane, last)
    # A gate run by hand wakes the lane when it ends. One inside a detached job does not.
    if probe is not None and lane.item and probe(lane.item):
        by_hand = wakers.gate_by_hand(lane.item, [j.pid for j in runs]) if runs else True
        if by_hand:
            return lane
        if by_hand is None:
            lost = (*wakers.unreadable, "the record of a gate run on its item")
            wakers = replace(wakers, unreadable=lost)
    # A message's first clause names the ask and its outcome (`approvals.wake`).
    over += [
        safe(text.partition(":")[0])
        for item, text in wakers.unread(lane.name)
        if _open_item(st, item or lane.item)
    ]
    over += files.free
    open_ = [*(f"job {safe(j.id)}" for j in runs), *files.held]
    if not _told_when_answered(st, lane, cfg, wakers):
        open_ += _asks(st, lane.name, now)
    park = _parked(st, cfg, lane.item, now)
    if park is not None and park.state == PK.WAITING:
        open_ = []  # its condition is watched: it is listed RESUME-READY when it is met
    if not (open_ or over):
        return lane
    text = _text(st, lane, open_, over, now - last, now, wakers.unreadable)
    return replace(
        lane,
        no_waker=text + _unsettled(lane, wakers),
        resume_step=_step(st, lane, wakers, park),
        waker_unknown=bool(wakers.unreadable),
    )


def flag(
    lanes: Sequence[Lane],
    st: State,
    cfg: Config,
    now: float,
    wakers: Wakers,
    probe: Callable[[str], float] | None = None,
) -> list[Lane]:
    """``lanes``, each one that waits with no waker saying so. ``probe`` is the ledger's: since
    when a live gate run of an item goes."""
    files = _file_waits(st, cfg, now)
    awake = wakers.waiting | wakers.supervised
    return [
        lane
        if lane.state == S.GONE
        or lane.name in awake
        or not _quiet_enough(lane, cfg, now - max(lane.last_event, lane.heartbeat))
        else _judge(lane, st, cfg, now, wakers, files.get(lane.name, _Files()), probe)
        for lane in lanes
    ]
