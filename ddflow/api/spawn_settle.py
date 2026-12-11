"""``spawn stop`` on a lane whose supervisor AND agent are both gone: settle its end (B9026090c5d)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace as NS

from ..adapters.clock import DEFAULT as CLOCK
from ..core import outcome as O
from ..services import jobs as J
from ..services.lanes import ended as EN
from ..services.lanes import registry as REG
from ._base import _load


def agent_alive(e: REG.Entry | None) -> bool:
    """The lane's own pid still runs (unknown pid counts as alive: nothing is settled blindly)."""
    return e is None or not e.lane_pid or J.alive(e.lane_pid)


def agent_dead(e: REG.Entry) -> bool:
    """The lane's agent pid is recorded and no longer running (an unknown pid is not dead)."""
    return bool(e.lane_pid) and not J.alive(e.lane_pid)


def _changed(now: REG.Entry, judged: REG.Entry) -> bool:
    """The lane is not the dead run that was judged: another identity, or something alive."""
    key = lambda x: (x.supervisor_pid, x.supervisor_start, x.lane_pid, x.started_at)  # noqa: E731
    return key(now) != key(judged) or REG.supervisor_alive(now) or not agent_dead(now)


def settle(repo: Path, e: REG.Entry, agent: str) -> O.Outcome:
    """Settle a lane whose supervisor AND agent are both gone (B9026090c5d): write its one
    ``lane.ended`` from the stream the supervisor kept (its session, usage and whether the agent
    settled; the exit code died with the supervisor, so the class is read as unchecked), record the
    session for a resume and mark the registry entry ended. Nothing is signalled."""
    lane = e.lane
    log, cfg, _st = _load(repo, agent)
    rows, whole = REG.read_events_checked(repo, lane)
    events = [
        NS(event=str(r.get("event", "")), fields=r.get("fields") or {}, seq=r.get("seq", 0))
        for r in rows
    ]
    session = e.session
    for ev in events:
        sid = ev.fields.get("session") if ev.event == "started" else None
        if isinstance(sid, str) and sid:
            session = sid
    settled = any(ev.event == "settled" for ev in events)
    why = (
        f"settled by spawn stop: supervisor and agent are gone; the stream "
        f"{'settled' if settled else 'did not settle'} ({len(events)} event(s)); exit code unread"
        + ("" if whole else "; the stream file was only partly readable")
    )
    status = NS(state="exited", exit_code=None, session=session, events=len(events), detail=why)
    data = None
    try:
        # one settler at a time: the check and the append are one step under the lane's own lock
        with REG.locked(repo, lane):
            now = REG.read(repo, lane)
            if now is None or now.state not in REG.LIVE_STATES:
                why = f"ended: lane {lane} was settled by another stop"
                return O.refused("spawn.stop", why, lane={}, text=why)
            if _changed(now, e):
                why = (
                    f"changed: lane {lane} is running again (a resume started a new run since "
                    f"this stop judged it) -- next: ddflow spawn status {lane}"
                )
                return O.refused("spawn.stop", why, lane={}, text=why)
            if lane not in EN.ended_by_lane(log.read_all()):  # never a second end for one lane
                data = EN.record(
                    log.append, cfg, lane=lane, item=e.item, status=status, harness=e.harness,
                    route=e.route, usage=EN.usage_of(events, cfg.lanes.end_model_patterns),
                    detail=why,
                )  # fmt: skip
            REG.clear_stop(repo, lane)
            REG.update(
                repo, lane, state=REG.ENDED, ended_at=CLOCK.wall(), session=session, detail=why
            )
    except (TimeoutError, REG.LockTimeout) as exc:  # busy through every retry: nothing half-done
        msg = (
            f"lane {lane} stays unsettled: the end could not be written ({exc}) "
            f"-- next: ddflow spawn stop {lane}"
        )
        return O.failed("spawn.stop", msg)
    text = f"settled lane {lane}: {why}\n  next: ddflow spawn resume {lane}"
    return O.ok(
        "spawn.stop", text=text,
        lane={"id": lane, "settled": True, "class": (data or {}).get("class", "")},
    )  # fmt: skip
