"""Events to lanes: the ledger, a pure function of (events, state, config, now, plan).

Nothing here reads a clock, a process table or a file: `now` and the schedule `plan` are
arguments, so the same log and the same `now` always give the same ledger.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field, replace
from typing import Any

import ddflow.services.lanes.states as S

from ...config import Config
from ...core.clock import epoch
from ...core.events import Event
from ...core.records import Item, State
from ...core.schedule import Plan
from .. import waiting as WG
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
    #: The per-cause remedy for a stopped lane: what to do, and which step killed it.
    remedy: str = ""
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

    def as_dict(self, now: float) -> dict[str, Any]:
        d = asdict(self)
        d["stalls"] = [s.as_dict() for s in self.stalls]
        d["ready"] = list(self.ready)
        d["waits"] = list(self.waits)
        d["for_s"] = max(0, int(now - self.since)) if self.since else 0
        d["heartbeat_age_s"] = max(0, int(now - self.heartbeat)) if self.heartbeat else None
        return d


@dataclass
class _Facts:
    """What the events say about one agent, before it is classified."""

    last_ts: str = ""
    last_kind: str = ""
    lane: bool = False
    session: str = ""
    session_ts: str = ""
    harness: str = ""
    model: str = ""
    item: str = ""
    item_ts: str = ""
    released_ts: str = ""
    beat_ts: str = ""


def _scan(events: Iterable[Event]) -> dict[str, _Facts]:
    facts: dict[str, _Facts] = {}
    for e in events:
        who = e.agent
        f = facts.setdefault(who, _Facts())
        if e.ts >= f.last_ts:  # the newest event by timestamp names the step a stop left off
            f.last_ts, f.last_kind = e.ts, e.kind
        if not e.kind.startswith(_LANE_KINDS):
            continue
        f.lane = True
        if e.kind == "session.started" and e.ts >= f.session_ts:
            f.session, f.session_ts = e.subject, e.ts
            f.harness = str(e.data.get("tool", "") or f.harness)
            f.model = str(e.data.get("model", "") or f.model)
        elif e.kind == "lease.acquired":
            holder = str(e.data.get("holder") or who)
            h = facts.setdefault(holder, _Facts())
            h.lane = True
            if e.ts >= h.last_ts:
                h.last_ts, h.last_kind = e.ts, e.kind
            if e.ts >= h.item_ts:
                h.item, h.item_ts = e.subject, e.ts
        elif e.kind == "lease.renewed":
            h = facts.setdefault(str(e.data.get("holder") or who), _Facts())
            h.lane, h.beat_ts = True, max(h.beat_ts, e.ts)
            if e.ts >= h.last_ts:
                h.last_ts, h.last_kind = e.ts, e.kind
        elif e.kind in ("lease.released", "lease.expired"):
            holder = str(e.data.get("holder") or who)
            h = facts.setdefault(holder, _Facts())
            h.lane = True
            h.released_ts = max(h.released_ts, e.ts)
            if e.ts >= h.last_ts:
                h.last_ts, h.last_kind = e.ts, e.kind
    return facts


def _mid_gates(events: Iterable[Event]) -> dict[str, str]:
    """agent -> the gate that was mid-run at its last ``gate.started`` (no later outcome for
    that gate), else "". The one step a stopped lane names as the thing that killed it.

    Keyed by the agent (the lane), not the item: a corpse lane A that started gate G1 on
    item I, whose item recover_auto then re-leases to lane B (which starts G2), must each
    keep the gate THEY started -- an item key would map I->G2 and attribute B's gate to
    A's corpse."""
    started: dict[str, tuple[str, str]] = {}
    ended: dict[tuple[str, str], str] = {}
    for e in events:
        gate = str(e.data.get("gate") or "")
        if e.kind == "gate.started":
            if e.ts >= started.get(e.agent, ("", ""))[0]:
                started[e.agent] = (e.ts, gate)
        elif e.kind in _GATE_OUTCOMES:
            key = (e.agent, gate)
            ended[key] = max(ended.get(key, ""), e.ts)
    return {
        agent: gate
        for agent, (ts, gate) in started.items()
        if gate and ts > ended.get((agent, gate), "")
    }


def remedy_for(lane: Lane) -> str:
    """The per-cause remedy for a stopped lane: which step killed it and what to do.

    A done lane is owed nothing; a live one has no death to explain -- both give "".
    The remedy names the arrested step (the mid-run gate, the last event kind), so the
    advice no longer falls back to "reason unknown" when the log recorded a step.
    """
    item, name = safe(lane.item), safe(lane.name)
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
    if lane.last_event_kind == "lease.renewed":
        return (
            "heartbeats only since its last work (last event lease.renewed); resume from its "
            f"brief: ddflow lanes brief {name}, then ddflow claim {item}"
        )
    return (
        f"its last recorded step is {safe(lane.last_event_kind) or 'unreadable'}; resume with: "
        f"ddflow claim {item}, after checking its worktree"
    )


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


def _free(name: str, f: _Facts, st: State, plan: Plan, ended: bool, last: float) -> Lane:
    it = st.items.get(f.item)
    finished = it is None or it.terminal
    since = max(epoch(f.released_ts), last) if f.released_ts else last
    base: dict[str, Any] = {
        "name": name,
        "item": f.item,
        "since": since,
        "last_event": last,
        "heartbeat": epoch(f.beat_ts) if f.beat_ts else 0.0,
    }
    if ended:
        state = S.STOPPED_DONE if finished else S.STOPPED_ENDED
        return Lane(state=state, detail="its last session ended", **base)
    ready = tuple(i.id for i in plan.ready)
    if ready:
        return Lane(state=S.IDLE_READY, ready=ready, **base)
    stalls = _stalls(st, plan)
    if stalls:
        who = ", ".join(sorted({s.holder for s in stalls if s.holder}))
        return Lane(state=S.WAIT_GLOB, stalls=stalls, detail=f"blocked by {who}", **base)
    deps = [b for b in plan.blocked if b.reason == "deps"]
    if deps:
        d = deps[0]
        return Lane(state=S.WAIT_DEP, detail=f"{d.item}: {d.detail}", **base)
    return Lane(state=S.IDLE, **base)


def _lane(
    name: str, f: _Facts, st: State, cfg: Config, now: float, plan: Plan, mid_gates: dict[str, str]
) -> Lane:
    sess = st.sessions.get(f.session)
    ended = bool(sess and sess.ended_at)
    last = epoch(f.last_ts)
    held = _held(st, name)
    if held is None or held.lease is None:
        lane = _free(name, f, st, plan, ended, last)
    else:
        ls = held.lease
        stale_after = cfg.lanes.stale_after_s or cfg.lease.ttl_s
        # A session that ended BEFORE the last heartbeat did not end this work.
        ended_at = epoch(sess.ended_at) if ended and sess else 0.0
        state = S.held_state(
            age_s=now - ls.renewed_at,
            stale_after_s=stale_after,
            lapsed=not ls.live(now, cfg.lease.grace_s),
            session_ended=ended and ended_at >= ls.renewed_at,
        )
        began = {
            S.WORKING: ls.acquired_at,
            S.STALE: ls.renewed_at + stale_after,
            S.STOPPED_ENDED: ended_at,
        }
        lane = Lane(
            name=name,
            item=held.id,
            state=state,
            since=began.get(state, ls.renewed_at + ls.ttl_s),
            heartbeat=ls.renewed_at,
            last_event=last,
            worktree=ls.worktree or held.worktree,
            detail=ls.note if state == S.WORKING else "",
        )
    return _with_session(lane, f, st, mid_gates.get(lane.name, ""))


def _with_session(lane: Lane, f: _Facts, st: State, mid_gate: str) -> Lane:
    worktree = lane.worktree or (st.items[f.item].worktree if f.item in st.items else "")
    lane = Lane(
        **{
            **lane.__dict__,
            "harness": f.harness,
            "model": f.model,
            "session": f.session,
            "worktree": worktree,
            "last_event_kind": f.last_kind,
            "mid_gate": mid_gate,
        }
    )
    return replace(lane, remedy=remedy_for(lane))


def _with_waits(lane: Lane, wait_rows: list[dict[str, Any]]) -> Lane:
    """``lane`` with the files it waits for (`services.waiting`), if it does.

    ``wait_rows`` is the ledger-wide `WG.rows` result, computed once in ``build`` and
    shared by every lane: the scan is O(waits), not O(lanes x waits)."""
    mine = tuple(
        f"{w['item']} waits for "
        + ", ".join(f"{o['item']} ({o['holder']})" for o in w["waiting_on"])
        for w in wait_rows
        if w["agent"] == lane.name
    )
    return replace(lane, waits=mine) if mine else lane


def _claims_background(st: State, lane: Lane, phrases: Sequence[str]) -> str:
    """The phrase of a stopped lane's last summary or note that says work is still running."""
    sess = st.sessions.get(lane.session)
    if sess is None or not phrases:
        return ""
    texts = [sess.summary or "", *(str(n.get("text", "")) for n in sess.notes[-3:])]
    blob = " ".join(texts).lower()
    return next((p for p in phrases if p and p.lower() in blob), "")


def with_no_claim(
    lanes: Sequence[Lane], st: State, cfg: Config, probe: Callable[[str], bool] | None = None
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
    probe: Callable[[str], bool] | None = None,
) -> list[Lane]:
    """Every lane active inside ``cfg.lanes.window_s`` (or holding a live lease), by name.
    ``probe`` is the liveness probe `with_no_claim` asks (none: no process is known)."""
    horizon = now - cfg.lanes.window_s
    mid_gates = _mid_gates(events)
    lanes = []
    wait_rows: list[dict[str, Any]] | None = None
    for name, f in _scan(events).items():
        if not f.lane:
            continue
        held = _held(st, name)
        live = bool(held and held.lease and held.lease.live(now, cfg.lease.grace_s))
        if live or epoch(f.last_ts) >= horizon:
            if wait_rows is None:  # one scan for the whole ledger, and none for an empty one
                wait_rows = WG.rows(st, cfg, now)
            lanes.append(_with_waits(_lane(name, f, st, cfg, now, plan, mid_gates), wait_rows))
    return with_no_claim(sorted(lanes, key=lambda ln: ln.name), st, cfg, probe)


def find(lanes: Sequence[Lane], name: str) -> Lane | None:
    """The lane called ``name``: exactly, else the one lane whose name contains it."""
    exact = [ln for ln in lanes if ln.name == name]
    if exact:
        return exact[0]
    near = [ln for ln in lanes if name and name in ln.name]
    return near[0] if len(near) == 1 else None
