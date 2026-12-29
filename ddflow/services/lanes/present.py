"""What a ledger row says of a lane NOW (LR-lane-reporting): its session and gate, whether it
said it stopped, what is too old to show, its work, its live run and what only heartbeats say.

Pure, like `ledger`, which calls these: events, facts, the clock and the run probe are arguments.
The ledger's `Lane` and facts are typed `Any` so this module never imports the ledger back.
Ports and adapters: none.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import replace
from typing import Any

import ddflow.services.lanes.states as S

from ...config import Config
from ...core.clock import epoch, fmt_age
from ...core.events import Event
from ...core.records import State
from .. import why_not_running as WNR

#: The gate. namespace kinds that RECORD an outcome (so a later ``gate.started`` is not
#: one). ``gate.started`` is deliberately absent: it opens a run, it does not end one.
GATE_OUTCOMES = ("gate.passed", "gate.failed", "gate.unavailable", "gate.partial", "gate.skipped")

#: Seconds: below an hour a span reads in minutes, below two days in hours.
HOUR_S, TWO_DAYS_S = 3600, 172800


def _span(seconds: float) -> str:
    if seconds < HOUR_S:
        return fmt_age(seconds, "m")
    if seconds < TWO_DAYS_S:
        return fmt_age(seconds, "h")
    return fmt_age(seconds, "days")


def note_session(f: Any, e: Event) -> None:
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


def mid_gates(events: Iterable[Event]) -> dict[tuple[str, str], str]:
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
        elif e.kind in GATE_OUTCOMES:
            done = (*key, gate)
            ended[done] = max(ended.get(done, ""), e.ts)
    return {
        key: gate
        for key, (ts, gate) in started.items()
        if gate and ts > ended.get((*key, gate), "")
    }


def _ended_by_report(f: Any, report: tuple[str, dict[str, Any]] | None) -> bool:
    """Whether the lane said it stopped (`ddflow stop`, not an automatic one) and has started
    nothing since: a prompt, a gate or a claim is another run. A renewal is not: a lane that
    holds nothing has no lease to renew, and one that claims again writes the claim."""
    if report is None or report[1].get("auto"):
        return False
    since = max((ts for ts in (f.item_ts, f.work.begun_ts, f.session_ts) if ts), default="")
    return report[0] >= since


def with_stop(lane: Any, f: Any, st: State, report: tuple[str, dict[str, Any]] | None) -> Any:
    """A free lane that said it stopped is stopped: done, or with its item unfinished."""
    if lane.state not in S.FREE or lane.state == S.GONE or not _ended_by_report(f, report):
        return lane
    state = S.STOPPED_DONE if _finished(st, f.item) else S.STOPPED_ENDED
    return replace(lane, state=state, ready=(), stalls=(), detail="it ran `ddflow stop`")


def current(lane: Any, f: Any, cfg: Config, now: float) -> Any:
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
    """What a lane with only heartbeats is said to be doing."""
    if beat_age < limit:
        said = f"heartbeats only for {_span(silent)}"
    else:
        said = f"no work or live gate run for {_span(silent)}, last heartbeat {_span(beat_age)} ago"
    return f"{said}; stuck or busy cannot be told"


def with_activity(
    lane: Any, f: Any, cfg: Config, now: float, probe: Callable[[str], float] | None
) -> Any:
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


def item_why(st: State, cfg: Config, item: str, now: float) -> str:
    """The derived reason line of ``item`` when an agent paused it ("" otherwise): the one
    state that explains a stopped lane whose remedy is to claim the item again (a landed item
    needs `complete`, a blocked one its dependency, a lapsed lease keeps its mid-gate and
    heartbeat remedies). No events are read here."""
    found = WNR.derive(st, cfg, (), item, now=now)
    return found["line"] if found and found["kind"] == "paused" else ""


def _finished(st: State, item: str) -> bool:
    it = st.items.get(item)
    return it is None or it.terminal
