"""Events to lanes: the ledger, a pure function of (events, state, config, now, plan).

Nothing here reads a clock, a process table or a file: `now` and the schedule `plan` are
arguments, so the same log and the same `now` always give the same ledger.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field, replace
from typing import Any

import ddflow.services.lanes.activity as AC
import ddflow.services.lanes.exit_report as XR
import ddflow.services.lanes.foreign_ids as FI
import ddflow.services.lanes.states as S

from ...config import Config
from ...core.clock import epoch, fmt_age
from ...core.events import Event
from ...core.records import Item, State
from ...core.schedule import Plan
from .. import pause_note as PN
from .. import waiting as WG
from .. import why_not_running as WNR
from ..gates import pipeline_for, required_gates
from .chain_records import ADVANCED, ASSIGNED, Assignment, ChainLedger
from .chain_records import ENDED as CHAIN_ENDED
from .ended import CLASSES, UNCHECKED, ends_by_lane_item, move_for
from .safe import safe

#: The event kinds that make an agent a lane.
_LANE_KINDS = ("session.", "lease.")
#: Blocked reasons that mean "another lane's lease or globs hold it".
_CONFLICT = ("conflict", "contested")
#: The gate. namespace kinds that RECORD an outcome (so a later ``gate.started`` is not
#: one). ``gate.started`` is deliberately absent: it opens a run, it does not end one.
_GATE_OUTCOMES = ("gate.passed", "gate.failed", "gate.unavailable", "gate.partial", "gate.skipped")


@dataclass(frozen=True)
class Stall:
    """A ready-but-blocked item: who holds what it needs."""

    item: str
    holder: str  #: the lane holding the blocking lease ("" when none is live)
    held_item: str
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _shown(stalls: tuple[Stall, ...], most: int) -> Sequence[Stall]:
    """At most ``most`` of them (0: all): one of every holder first, for who blocks matters more
    than one more item that the same lane blocks."""
    if not most or len(stalls) <= most:
        return stalls
    first = list({s.holder: s for s in reversed(stalls)}.values())[::-1]
    taken = {id(s) for s in first}
    return [*first, *(s for s in stalls if id(s) not in taken)][:most]


@dataclass(frozen=True)
class Lane:
    name: str
    harness: str = ""
    model: str = ""
    item: str = ""  #: the item it holds, else the last one it held
    state: str = S.IDLE
    since: float = 0.0  #: epoch seconds the state began
    heartbeat: float = 0.0  #: epoch seconds of the last lease heartbeat (0: none)
    last_event: float = 0.0
    #: The kind of the lane's most recent event (`lease.renewed`, `gate.started`, ...): the
    #: anchor that names the step a stopped lane died on, once the stop is explained.
    last_event_kind: str = ""
    #: The gate that was mid-run on its item when it stopped (a ``gate.started`` with no
    #: later outcome), else "" -- the step a corpse names. See ``_mid_gates``.
    mid_gate: str = ""
    #: The current step the lane is on: the in-flight gate (``mid_gate``), else the next
    #: unsatisfied gate of the held item, else the last event kind. The STEP column of
    #: ``ddflow lanes`` state.
    step: str = ""
    #: How its run ended, from its newest ``lane.ended`` record (``ended.CLASSES``), else "": the
    #: class replaces "reason unknown" and `advise` maps it to the move. ``end_limit`` and
    #: ``end_reset`` are the limit that fired and its reset text.
    end_class: str = ""
    end_limit: str = ""
    end_reset: str = ""
    #: The per-cause remedy for a stopped lane: what to do, and which step killed it.
    remedy: str = ""
    #: Why the lane's last item is not running, derived (`services.why_not_running`), for a
    #: stopped lane that left no end record: it replaces "last recorded step is ...".
    why: str = ""
    #: The exit report of a stopped lane (`exit_report`): its own `lane.exit_reported` record, else
    #: the derived line (last step, last event, class, what its item owes).
    exit_report: str = ""
    worktree: str = ""
    session: str = ""
    detail: str = ""
    ready: tuple[str, ...] = ()
    stalls: tuple[Stall, ...] = field(default=())
    #: Its standing `lease.waiting` records: "<item> waits for <held item> (<holder>)".
    waits: tuple[str, ...] = ()
    #: "no claim made: ..." for a stopped lane whose last words say work is still running
    #: and for which no live pid is recorded (rule r-never-trust-reports); "" otherwise.
    claim: str = ""
    #: What it waits for with nothing to wake it, and the command that resumes it (`wakers.flag`).
    #: No command when ``end_class`` decides, or when a waker could not be ruled out.
    no_waker: str = ""
    resume_step: str = ""
    waker_unknown: bool = False
    assignment: Assignment | None = None
    #: "waiting on ...": why ddflow's records show this lane blocked (`lane_blocked`), else "".
    blocked: str = ""
    #: It also holds an item nothing blocks: it is shown "partly waiting".
    also_working: bool = False
    #: Epoch seconds of its newest work (lease renewals are not work; 0: none recorded).
    last_work: float = 0.0
    #: Seconds the live process of its item has run (0: none, or not asked).
    run_s: int = 0
    #: The step is a gate that started and has no outcome, and no live process is seen here.
    run_lost: bool = False
    #: A working lane that only renews its lease: what ddflow can say of it (else "").
    quiet: str = ""
    #: Handles other systems gave the lane (CP-foreign-ids): data, shown through `safe` only.
    foreign_ids: tuple[FI.ForeignId, ...] = ()

    def as_dict(self, now: float, stalls_max: int = 0) -> dict[str, Any]:
        """``stalls_max``: at most so many stalls (0: all); ``stalls_total`` counts them all."""
        d = asdict(self)
        d.pop("assignment")
        if not self.blocked:  # only a blocked lane carries the keys
            d.pop("blocked")
        if not self.also_working:
            d.pop("also_working")
        d["foreign_ids"] = [f.display() for f in self.foreign_ids]
        if self.assignment is not None:
            d.update(self.assignment.display())
        d["stalls"] = [s.as_dict() for s in _shown(self.stalls, stalls_max)]
        d["stalls_total"] = len(self.stalls)
        d["ready"] = list(self.ready)
        d["waits"] = list(self.waits)
        d["for_s"] = max(0, int(now - self.since)) if self.since else 0
        d["heartbeat_age_s"] = max(0, int(now - self.heartbeat)) if self.heartbeat else None
        d["last_work_age_s"] = max(0, int(now - self.last_work)) if self.last_work else None
        return d


@dataclass
class _Facts:
    """What the events say about one agent, before it is classified."""

    last_ts: str = ""
    last_kind: str = ""
    lane: bool = False
    session: str = ""
    session_ts: str = ""
    #: session id -> the harness and model its `session.started` named
    tools: dict[str, tuple[str, str]] = field(default_factory=dict)
    item: str = ""
    item_ts: str = ""
    claims: dict[str, int] = field(default_factory=dict)  #: acquisition count for each item
    activity_ts: str = ""  #: latest session/live-lane activity, excluding queue-end bookkeeping
    released_ts: str = ""
    beat_ts: str = ""
    work: AC.Work = field(default_factory=AC.Work)


def _note_lane_end(facts: dict[str, _Facts], e: Event) -> None:
    """Attribute a supervisor's end event to its lane without erasing the supervisor's own acts."""
    if e.kind != "lane.ended" or not isinstance(e.data, dict):
        return
    lane = e.data.get("lane")
    if e.data.get("class") not in CLASSES or not isinstance(lane, str) or not lane:
        return
    f = facts.setdefault(lane, _Facts())
    f.lane = True  # the supervisor writes for data.lane, not under its own identity
    if e.ts >= f.last_ts:
        f.last_ts, f.last_kind = e.ts, e.kind


def _note_activity(f: _Facts, e: Event) -> None:
    """Use live operations as the boundary for stale end records. Queue and chain bookkeeping
    keep the existing ownership epoch, including a supervisor's recorded end."""
    if e.kind in ("session.ended", "lane.ended", ASSIGNED, ADVANCED, CHAIN_ENDED, FI.KIND):
        return
    if e.kind.startswith(("session.", "lane.")):
        f.activity_ts = max(f.activity_ts, e.ts)


def _scan(events: Iterable[Event]) -> dict[str, _Facts]:
    facts: dict[str, _Facts] = {}
    for e in events:
        _note_lane_end(facts, e)
        who = e.agent
        f = facts.setdefault(who, _Facts())
        if e.ts >= f.last_ts:  # the newest event by timestamp names the step a stop left off
            f.last_ts, f.last_kind = e.ts, e.kind
        _note_activity(f, e)
        AC.note(f.work, e, _GATE_OUTCOMES)
        if not e.kind.startswith(_LANE_KINDS):
            continue
        f.lane = True
        if e.kind.startswith("session."):
            _note_session(f, e)
        elif e.kind == "lease.acquired":
            holder = str(e.data.get("holder") or who)
            h = facts.setdefault(holder, _Facts())
            h.lane = True
            h.claims[e.subject] = h.claims.get(e.subject, 0) + 1  # also reordered shards
            AC.touch(h.work, e)
            if e.ts >= h.last_ts:
                h.last_ts, h.last_kind = e.ts, e.kind
            if e.ts >= h.item_ts:
                h.item, h.item_ts = e.subject, e.ts
        elif e.kind == "lease.renewed":
            h = facts.setdefault(str(e.data.get("holder") or who), _Facts())
            h.lane, h.beat_ts = True, max(h.beat_ts, e.ts)
            AC.touch(h.work, e)
            if e.ts >= h.last_ts:
                h.last_ts, h.last_kind = e.ts, e.kind
        elif e.kind in ("lease.released", "lease.expired"):
            holder = str(e.data.get("holder") or who)
            h = facts.setdefault(holder, _Facts())
            h.lane = True
            h.released_ts = max(h.released_ts, e.ts)
            AC.touch(h.work, e)
            if e.ts >= h.last_ts:
                h.last_ts, h.last_kind = e.ts, e.kind
    return facts


def _note_session(f: _Facts, e: Event) -> None:
    """The lane's session is the one that wrote last, not the one started last: an identity
    shared by several harnesses keeps the harness and model of whoever writes now."""
    if e.kind == "session.started":
        tool, model = f.tools.get(e.subject, ("", ""))
        f.tools[e.subject] = (
            str(e.data.get("tool") or tool),
            str(e.data.get("model") or model),
        )
    if e.ts >= f.session_ts:
        f.session, f.session_ts = e.subject, e.ts


def _mid_gates(events: Iterable[Event]) -> dict[tuple[str, str], str]:
    """(agent, item) -> the gate that was mid-run at the last ``gate.started`` (no later outcome
    for that gate), else "". The one step a stopped lane names as the thing that killed it.

    Keyed by the agent (the lane), not the item: a corpse lane A that started gate G1 on
    item I, whose item recover_auto then re-leases to lane B (which starts G2), must each
    keep the gate THEY started -- an item key would map I->G2 and attribute B's gate to
    A's corpse."""
    started: dict[tuple[str, str], tuple[str, str]] = {}
    ended: dict[tuple[str, str, str], str] = {}
    for e in events:
        gate = str(e.data.get("gate") or "")
        key = (e.agent, e.subject)
        if e.kind == "gate.started":
            if e.ts >= started.get(key, ("", ""))[0]:
                started[key] = (e.ts, gate)
        elif e.kind in _GATE_OUTCOMES:
            done = (*key, gate)
            ended[done] = max(ended.get(done, ""), e.ts)
    return {
        key: gate
        for key, (ts, gate) in started.items()
        if gate and ts > ended.get((*key, gate), "")
    }


def _next_gate(it: Item, cfg: Config) -> str:
    """The first gate of ``it`` in pipeline order that is not yet satisfied: the step a held
    lane is on once its in-flight gate closes, and "" when the pipeline is done. Reuses the
    same ``pipeline_for`` + ``gate_satisfied`` truth the brief's "next gate" states, so the
    STEP column cannot disagree with what a fresh agent is told to do."""
    required = set(required_gates(cfg))
    for gate in pipeline_for(it, cfg):
        if not it.gate_satisfied(gate, gate in required):
            return gate
    return ""


def _step(held: Item | None, f: _Facts, cfg: Config, mid_gate: str) -> str:
    """The lane's current step: the in-flight gate, else the next unsatisfied gate of the
    item it HOLDS, else the last event kind (the anchor that still names a free lane's
    last recorded work). A finished or released item is not held, so it names none."""
    if mid_gate:
        return mid_gate
    if held is not None:
        next_up = _next_gate(held, cfg)
        if next_up:
            return next_up
    return f.last_kind


def remedy_for(lane: Lane) -> str:
    """The per-cause remedy for a stopped lane: which step killed it and what to do.

    A done lane is owed nothing; a live one has no death to explain -- both give "".
    The remedy names the arrested step (the mid-run gate, the last event kind), so the
    advice no longer falls back to "reason unknown" when the log recorded a step.
    """
    item, name = safe(lane.item), safe(lane.name)
    if lane.end_class and lane.state in S.UNFINISHED:
        sentence, _ = move_for(lane.end_class, name, lane.end_reset)
        return f"{lane.end_class}: {sentence}; resume with: ddflow claim {item}"
    if lane.state == S.STOPPED_ENDED:
        mid = f" (mid-{safe(lane.mid_gate)})" if lane.mid_gate else ""
        return f"its session ended with {item} unfinished{mid}; resume with: ddflow claim {item}"
    if lane.state != S.STOPPED_UNKNOWN:
        return ""
    if lane.mid_gate:
        return (
            f"it died inside the {safe(lane.mid_gate)} gate (last event "
            f"{safe(lane.last_event_kind)}); resume with: ddflow claim {item}, then re-run "
            f"{safe(lane.mid_gate)}"
        )
    if lane.why:
        return f"{lane.why}; resume with: ddflow claim {item}"
    if lane.last_event_kind == "lease.renewed":
        return (
            "heartbeats only since its last work (last event lease.renewed); resume from its "
            f"brief: ddflow lanes brief {name}, then ddflow claim {item}"
        )
    return (
        f"its last recorded step is {safe(lane.last_event_kind) or 'unreadable'}; resume with: "
        f"ddflow claim {item}, after checking its worktree"
    )


def _item_why(st: State, cfg: Config, item: str, now: float) -> str:
    """The derived reason line of ``item`` when an agent paused it ("" otherwise): the one
    state that explains a stopped lane whose remedy is to claim the item again (a landed item
    needs `complete`, a blocked one its dependency, a lapsed lease keeps its mid-gate and
    heartbeat remedies). No events are read here."""
    found = WNR.derive(st, cfg, (), item, now=now)
    return found["line"] if found and found["kind"] == "paused" else ""


def _with_exit(lane: Lane, written, st: State, cfg: Config, now: float) -> Lane:
    """A stopped lane with its exit report: written if it left one after its last beat, else derived."""
    if lane.state not in S.STOPPED:
        return lane
    listed = cfg.lease.pause_listed_files
    if written is not None and epoch(written[0]) >= lane.heartbeat:
        return replace(lane, exit_report=XR.line(written[1], listed=listed))
    owed = PN.owed(st, cfg, lane.item, now) if lane.item in st.items else []
    return replace(lane, exit_report=XR.derived(lane, owed, listed=listed))


def _held(st: State, name: str) -> Item | None:
    """The unfinished item ``name`` holds a lease on (the freshest heartbeat wins)."""
    mine = [i for i in st.items.values() if i.lease and i.lease.holder == name and not i.terminal]
    return max(mine, key=lambda i: (i.lease.renewed_at, i.id)) if mine else None  # type: ignore[union-attr]


def _stalls(st: State, plan: Plan) -> tuple[Stall, ...]:
    out = []
    for b in plan.blocked:
        if b.reason not in _CONFLICT:
            continue
        for held in b.waiting_on or [""]:
            it = st.items.get(held)
            holder = it.lease.holder if it and it.lease else ""
            out.append(Stall(b.item, holder, held, b.detail))
    return tuple(out)


def _is_ghost(cfg: Config, silent_s: float) -> bool:
    """A free lane with no event or heartbeat for `[lanes].ghost_after_s` (0: never) is history."""
    limit = int(cfg.lanes.ghost_after_s)
    return limit > 0 and silent_s >= limit


def _heard_from(cfg: Config, quiet_s: float) -> bool:
    """ "Idle with ready work" is a claim about NOW: the lane must have written an event or a
    heartbeat inside `[lanes].idle_s`, else it is only idle (idle_s 0: no age limit)."""
    limit = int(cfg.lanes.idle_s)
    return limit <= 0 or quiet_s < limit


def _kept_beat(held: Any) -> float:
    """The newest heartbeat the localized lease took from this clone's liveness file (0 when none)."""
    lease = getattr(held, "lease", None)
    return float(lease.renewed_at) if lease is not None and hasattr(lease, "_written_at") else 0.0


def _proven_run_end(
    f: _Facts,
    end: tuple[str, dict[str, Any]] | None,
    item: str,
    *,
    include_unchecked: bool = False,
    kept_beat: float = 0.0,
) -> bool:
    """Whether ``end`` proves THIS ownership epoch ended. ``unchecked`` is not an end, and a
    later acquisition, heartbeat, live lane/session activity or work an agent starts begins a newer
    epoch. A release,
    completion or merge may legally follow the supervisor's end record and is not live activity.
    ``include_unchecked`` is only for annotating an already stopped lane, never for stopping one.
    ``kept_beat`` is a heartbeat this clone kept in its liveness file instead of the log (`leaseclock`):
    as much a newer epoch as a written one (B7db9dbf0f6)."""
    if end is None or (end[1].get("class") == UNCHECKED and not include_unchecked):
        return False
    if not isinstance(end[1].get("item"), str) or end[1]["item"] != item:
        return False  # a delayed end belongs to its recorded item, never to a replacement claim
    if f.claims.get(item, 0) != 1:
        return False  # a repeated same-item claim has no attempt id linking it to this end
    ownership = max(
        (epoch(ts) for ts in (f.item_ts, f.beat_ts, f.activity_ts) if ts),
        default=0.0,
    )
    return epoch(end[0]) >= max(ownership, kept_beat, f.work.begun_at())


def _runs_again(f: _Facts, end: tuple[str, dict[str, Any]] | None) -> bool:
    """Whether the lane started something after a recorded run end (one that could be read)."""
    return (
        end is not None and end[1].get("class") != UNCHECKED and f.work.begun_at() > epoch(end[0])
    )


def _finished(st: State, item: str) -> bool:
    it = st.items.get(item)
    return it is None or it.terminal


def _left_alone(st: State, item: str) -> bool:
    """Unfinished, and no lane holds it: who goes on with it needs no other name."""
    it = st.items.get(item)
    return it is not None and not it.terminal and it.lease is None


def _free(
    name: str,
    f: _Facts,
    st: State,
    plan: Plan,
    ended: bool,
    last: float,
    cfg: Config,
    now: float,
    detail: str = "its last session ended",
) -> Lane:
    finished = _finished(st, f.item)
    since = max(epoch(f.released_ts), last) if f.released_ts else last
    base: dict[str, Any] = {
        "name": name,
        "item": f.item,
        "since": since,
        "last_event": last,
        "heartbeat": epoch(f.beat_ts) if f.beat_ts else 0.0,
    }
    quiet = now - max(last, base["heartbeat"])
    ghost = _is_ghost(cfg, quiet)  # a heartbeat is an event too: the quiet span counts both
    if ended:
        if ghost:
            # A stop past the ghost TTL is history, done or unfinished: its resume signal is stale.
            return Lane(state=S.GONE, detail=detail, **base)
        state = S.STOPPED_DONE if finished else S.STOPPED_ENDED
        return Lane(state=state, detail=detail, **base)
    if ghost:
        return Lane(state=S.GONE, **base)
    ready = tuple(i.id for i in plan.ready)
    if ready and _heard_from(cfg, quiet):
        return Lane(state=S.IDLE_READY, ready=ready, **base)
    return _blocked_free(f.item, st, plan, base)


def _blocked_free(item: str, st: State, plan: Plan, base: dict[str, Any]) -> Lane:
    """A free lane with nothing offered: what of the queue's blocked items is ITS wait."""
    stalls = _stalls(st, plan)
    # A lane that never held an item looks for work, so the queue's blocked items are why it
    # has none; one that did waits only for its own, never for somebody else's.
    own = tuple(s for s in stalls if not item or s.item == item)
    if own:
        who = ", ".join(sorted({s.holder for s in own if s.holder}))
        return Lane(state=S.WAIT_GLOB, stalls=own, detail=f"blocked by {who}", **base)
    deps = [b for b in plan.blocked if b.reason == "deps" and (not item or b.item == item)]
    if deps:
        d = deps[0]
        return Lane(state=S.WAIT_DEP, detail=f"{d.item}: {d.detail}", **base)
    # `stalls` stays as a queue fact for the advisor; the state and detail claim nothing
    return Lane(state=S.IDLE, stalls=stalls, **base)


def _free_lane(
    name: str,
    f: _Facts,
    st: State,
    plan: Plan,
    cfg: Config,
    now: float,
    last: float,
    session_ended_at: float,
    proven_end: bool,
    resumed: bool,
) -> Lane:
    """A lane without a lease. One ``resumed`` after an end (of its session, or of a recorded run)
    works on what it had, or, when another lane holds that now or it had nothing to do with it for
    longer than the lanes window, is there and free: not stopped, nothing to resume. Without such
    an end it gave the item back itself."""
    detail = "its last session ended" if session_ended_at else "its recorded run ended"
    ended = proven_end or (bool(session_ended_at) and not resumed)
    lane = _free(name, f, st, plan, ended, last, cfg, now, detail=detail)
    touched = max(epoch(f.work.touched.get(f.item, "")), f.work.running_since)
    recent = now - touched <= cfg.lanes.window_s
    if resumed and recent and _left_alone(st, f.item):
        why = f"it works on {f.item} with no lease: ddflow claim {f.item}"
        return replace(lane, state=S.WORKING, detail=why, ready=(), stalls=())
    return lane


def _held_lane(
    name: str,
    held: Item,
    cfg: Config,
    now: float,
    last: float,
    session_ended_at: float,
    run_ended_at: float,
    proven_end: bool,
    works: bool,
) -> Lane:
    """A lane with a lease, live or lapsed, on an unfinished item."""
    ls = held.lease
    assert ls is not None  # `_lane` asked
    stale_after = cfg.lanes.stale_after_s or cfg.lease.ttl_s
    ended_at = max(session_ended_at, run_ended_at)
    live = ls.live(now, cfg.lease.grace_s)
    state = S.held_state(
        age_s=now - ls.renewed_at,
        stale_after_s=stale_after,
        lapsed=not live,
        session_ended=bool(session_ended_at) and ended_at >= ls.renewed_at,
    )
    if proven_end and live:
        state = S.STOPPED_ENDED
    detail = ls.note if state == S.WORKING else ""
    if works and state in S.UNFINISHED:
        state = S.WORKING
        detail = ls.note if live else f"its lease ran out: ddflow heartbeat {held.id}"
    began = {
        S.WORKING: ls.acquired_at,
        S.STALE: ls.renewed_at + stale_after,
        S.STOPPED_ENDED: ended_at,
    }
    return Lane(
        name=name,
        item=held.id,
        state=state,
        since=began.get(state, ls.renewed_at + ls.ttl_s),
        heartbeat=ls.renewed_at,
        last_event=last,
        worktree=ls.worktree or held.worktree,
        detail=detail,
    )


def _lane(
    name: str,
    f: _Facts,
    st: State,
    cfg: Config,
    now: float,
    plan: Plan,
    mid_gates: dict[tuple[str, str], str],
    run_end: tuple[str, dict[str, Any]] | None,
) -> Lane:
    sess = st.sessions.get(f.session)
    session_ended = bool(sess and sess.ended_at)
    last = epoch(f.last_ts)
    held = _held(st, name)
    held_live = held if (held is not None and held.lease is not None) else None
    displayed_item = held.id if held is not None and held.lease is not None else f.item
    proven_end = _proven_run_end(f, run_end, displayed_item, kept_beat=_kept_beat(held_live))
    ended_at = epoch(sess.ended_at) if session_ended and sess else 0.0
    works = not proven_end and AC.still_works(
        f.work,
        session_ended_at=ended_at,
        lease_ended_at=epoch(f.released_ts) if f.released_ts else 0.0,
        now=now,
        stale_after_s=cfg.lanes.stale_after_s or cfg.lease.ttl_s,
    )
    if held is None or held.lease is None:
        resumed = works and (bool(ended_at) or _runs_again(f, run_end))
        lane = _free_lane(name, f, st, plan, cfg, now, last, ended_at, proven_end, resumed)
    else:
        # Only a unique current item claim can bind a run end to a still-held lease. A
        # delayed predecessor end remains ambiguous after a repeated claim of the same item.
        run_ended = epoch(run_end[0]) if proven_end and run_end else 0.0
        lane = _held_lane(name, held, cfg, now, last, ended_at, run_ended, proven_end, works)
    mid = mid_gates.get((lane.name, lane.item), "")
    return _with_session(lane, f, st, cfg, held_live, mid, now)


def _with_end(lane: Lane, end: tuple[str, dict[str, Any]] | None, proven_end: bool) -> Lane:
    """``lane`` with end metadata only from the same item's unique current ownership attempt."""
    if end is None or not proven_end or lane.state not in S.STOPPED:
        return lane
    ts, data = end
    if lane.heartbeat and epoch(ts) < lane.heartbeat:
        return lane
    klass = str(data.get("class") or "")
    if klass not in CLASSES:
        return lane
    lane = replace(
        lane,
        end_class=klass,
        end_limit=str(data.get("limit") or ""),
        end_reset=str(data.get("reset") or ""),
    )
    return replace(lane, remedy=remedy_for(lane))


def _with_session(
    lane: Lane, f: _Facts, st: State, cfg: Config, held: Item | None, mid_gate: str, now: float
) -> Lane:
    worktree = lane.worktree or (st.items[f.item].worktree if f.item in st.items else "")
    lane = Lane(
        **{
            **lane.__dict__,
            "harness": f.tools.get(f.session, ("", ""))[0],
            "model": f.tools.get(f.session, ("", ""))[1],
            "session": f.session,
            "worktree": worktree,
            "last_event_kind": f.last_kind,
            "mid_gate": mid_gate,
            "step": _step(held, f, cfg, mid_gate),
            "why": _item_why(st, cfg, f.item, now) if lane.state == S.STOPPED_UNKNOWN else "",
        }
    )
    return replace(lane, remedy=remedy_for(lane))


def _with_waits(lane: Lane, wait_rows: list[dict[str, Any]]) -> Lane:
    """``lane`` with the files it waits for (`services.waiting`), if it does.

    ``wait_rows`` is the ledger-wide `WG.rows` result, computed once in ``build`` and
    shared by every lane: the scan is O(waits), not O(lanes x waits)."""
    mine = tuple(WG.short(w) for w in wait_rows if w["agent"] == lane.name)
    if not mine:
        return lane
    if lane.state in (S.IDLE, S.IDLE_READY):
        return replace(lane, waits=mine, state=S.WAIT_GLOB, ready=(), detail="; ".join(mine))
    return replace(lane, waits=mine)


def _ended_by_report(f: _Facts, report: tuple[str, dict[str, Any]] | None) -> bool:
    """Whether the lane said it stopped (`ddflow stop`, not an automatic one) and has started
    nothing since: a prompt, a gate or a claim is another run. A renewal is not: a lane that
    holds nothing has no lease to renew, and one that claims again writes the claim."""
    if report is None or report[1].get("auto"):
        return False
    since = max((ts for ts in (f.item_ts, f.work.begun_ts, f.session_ts) if ts), default="")
    return report[0] >= since


def _with_stop(lane: Lane, f: _Facts, st: State, report: tuple[str, dict[str, Any]] | None) -> Lane:
    """A free lane that said it stopped is stopped: done, or with its item unfinished."""
    if lane.state not in S.FREE or lane.state == S.GONE or not _ended_by_report(f, report):
        return lane
    state = S.STOPPED_DONE if _finished(st, f.item) else S.STOPPED_ENDED
    return replace(lane, state=state, ready=(), stalls=(), detail="it ran `ddflow stop`")


def _current(lane: Lane, f: _Facts, cfg: Config, now: float) -> Lane:
    """A free lane without what it last had to do with longer ago than the lanes window:
    history is not shown as its present item or heartbeat."""
    if lane.state not in S.FREE:
        return lane
    horizon = now - cfg.lanes.window_s
    seen = max(epoch(f.item_ts), epoch(f.work.touched.get(f.item, "")))
    if f.item and seen < horizon:
        lane = replace(lane, item="", worktree="", why="", mid_gate="", step=f.last_kind)
    if lane.heartbeat and lane.heartbeat < horizon:
        lane = replace(lane, heartbeat=0.0)
    return lane


def _quiet(silent: float, beat_age: float, limit: int) -> str:
    """What a lane that only renews, or renewed, its lease is said to be doing."""
    if beat_age < limit:
        said = f"heartbeats only for {fmt_age(silent, 'h')}"
    else:
        said = (
            f"no work or live gate run for {fmt_age(silent, 'h')}, "
            f"last heartbeat {fmt_age(beat_age, 'h')} ago"
        )
    return f"{said}; stuck or busy cannot be told"


def _with_activity(
    lane: Lane, f: _Facts, cfg: Config, now: float, probe: Callable[[str], float] | None
) -> Lane:
    """``lane`` with its last work, its item's live run, and what only heartbeats say."""
    lane = replace(lane, last_work=epoch(f.work.any_ts) if f.work.any_ts else 0.0)
    if lane.state not in S.ACTIVE or not lane.item:
        return lane
    since = float(probe(lane.item)) if probe is not None else 0.0
    if since:
        return replace(lane, run_s=max(0, int(now - since)))
    lane = replace(lane, run_lost=probe is not None and bool(lane.mid_gate))
    limit = cfg.lanes.idle_s
    since = lane.last_work or epoch(f.item_ts)  # no work of its own: since it took the item
    silent = now - since
    if limit and since and silent >= limit and lane.heartbeat > since:
        return replace(lane, quiet=_quiet(silent, now - lane.heartbeat, limit))
    return lane


def _claims_background(st: State, lane: Lane, phrases: Sequence[str]) -> str:
    """The phrase of a stopped lane's last summary or note that says work is still running."""
    sess = st.sessions.get(lane.session)
    if sess is None or not phrases:
        return ""
    # The lane's LAST words: its closing summary, else its newest note; an earlier note that
    # said "background job started" is not a claim once a later one says it finished.
    last = sess.summary or (str(sess.notes[-1].get("text", "")) if sess.notes else "")
    blob = last.lower()
    return next((p for p in phrases if p and p.lower() in blob), "")


def with_no_claim(
    lanes: Sequence[Lane], st: State, cfg: Config, probe: Callable[[str], float] | None = None
) -> list[Lane]:
    """A stopped lane that ended its turn saying work is still running is shown as having
    made NO CLAIM, unless ``probe(item)`` finds a live pid recorded for its item (the live-run
    registry, `services/gates/running.live_runs`, the probe of DX-health-orphan-wait). A
    growing output file is not recorded anywhere, so it is not probed: no pid, no claim."""
    out = []
    for lane in lanes:
        lane = replace(lane, claim="")  # noqa: PLW2901 -- recomputed, never carried over
        hit = (
            _claims_background(st, lane, cfg.verify.no_claim_phrases)
            if lane.state in S.STOPPED
            else ""
        )
        if hit and (probe is None or not probe(lane.item)):
            lane = replace(  # noqa: PLW2901 -- the lane, with its claim stated
                lane,
                claim=f"no claim made: it said {hit!r}, but no live process is recorded "
                f"for {lane.item or 'its item'}; confirm the work exists before saying it runs",
            )
        out.append(lane)
    return out


def build(
    events: Sequence[Event],
    st: State,
    cfg: Config,
    now: float,
    plan: Plan,
    probe: Callable[[str], float] | None = None,
) -> list[Lane]:
    """Every lane active inside ``cfg.lanes.window_s`` (or holding a live lease), by name.
    ``probe`` says since when the newest live process recorded for an item runs (0: none runs)."""
    horizon = now - cfg.lanes.window_s
    mid_gates = _mid_gates(events)
    ends = ends_by_lane_item(events)
    exits = XR.reports(events)
    lanes = []
    wait_rows: list[dict[str, Any]] | None = None
    facts = _scan(events)
    assignments = ChainLedger.from_events(events).by_lane if cfg.lanes.chain_ledger else {}
    for name, assignment in assignments.items():
        fact = facts.setdefault(name, _Facts())
        fact.lane = True
        if assignment.assigned_at > fact.last_ts:
            fact.last_ts, fact.last_kind = assignment.assigned_at, ASSIGNED
    foreign = FI.ledger(events, cfg.lanes.foreign_ids_max)
    for name, ids in foreign.items():
        fact = facts.setdefault(name, _Facts())
        fact.lane = True
        if ids[-1].at > fact.last_ts:
            fact.last_ts, fact.last_kind = ids[-1].at, FI.KIND
    for name, f in facts.items():
        if not f.lane:
            continue
        held = _held(st, name)
        live = bool(held and held.lease and held.lease.live(now, cfg.lease.grace_s))
        if live or epoch(f.last_ts) >= horizon:
            if wait_rows is None:  # one scan for the whole ledger, and none for an empty one
                wait_rows = WG.rows(st, cfg, now)
            leased = held is not None and held.lease is not None
            displayed_item = held.id if held is not None and leased else f.item
            end = ends.get(name, {}).get(displayed_item)
            if probe is not None and (leased or _left_alone(st, displayed_item)):
                f.work.running_since = float(probe(displayed_item))
            lane = _lane(name, f, st, cfg, now, plan, mid_gates, end)
            matches = _proven_run_end(f, end, lane.item, include_unchecked=True)
            lane = replace(
                lane, assignment=assignments.get(name), foreign_ids=foreign.get(name, ())
            )
            lane = _with_waits(_with_end(lane, end, matches), wait_rows)
            lane = _with_stop(lane, f, st, exits.get(name))
            lane = _with_activity(_current(lane, f, cfg, now), f, cfg, now, probe)
            lanes.append(_with_exit(lane, exits.get(name), st, cfg, now))
    return with_no_claim(sorted(lanes, key=lambda ln: ln.name), st, cfg, probe)


def find(lanes: Sequence[Lane], name: str) -> Lane | None:
    """The lane called ``name``: exactly, else the one lane whose name contains it."""
    exact = [ln for ln in lanes if ln.name == name]
    if exact:
        return exact[0]
    near = [ln for ln in lanes if name and name in ln.name]
    return near[0] if len(near) == 1 else None
