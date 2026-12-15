"""``spawn stop`` on a lane whose processes are gone: settle its end. Either its supervisor AND
agent died (B9026090c5d), or no supervisor was ever recorded: the start crashed (Bd32f14f505)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace as NS

from ..adapters.clock import DEFAULT as CLOCK
from ..core import outcome as O
from ..services import jobs as J
from ..services.lanes import ended as EN
from ..services.lanes import registry as REG
from ._base import _load
from .lifecycle.heartbeat import release


def agent_alive(e: REG.Entry | None) -> bool:
    """The lane's own pid still runs (unknown pid counts as alive: nothing is settled blindly)."""
    return e is None or not e.lane_pid or J.alive(e.lane_pid)


def agent_dead(e: REG.Entry) -> bool:
    """The lane's agent pid is recorded and no longer running (an unknown pid is not dead)."""
    return bool(e.lane_pid) and not J.alive(e.lane_pid)


def never_ran(e: REG.Entry) -> bool:
    """No supervisor was ever recorded, so no agent was started."""
    return e.state == REG.STARTING and not e.supervisor_pid and not e.lane_pid


def launcher_alive(repo: Path, e: REG.Entry | None, agent: str) -> bool:
    """The job that was to run a never-recorded supervisor still runs (it may register late)."""
    if e is None or not never_ran(e) or not e.log:
        return False
    _log, _cfg, st = _load(repo, agent)
    return any(
        j.log == e.log and _at(j.started_at) >= e.started_at and J.status(j).state == "running"
        for j in st.jobs.values()  # an earlier run's job shares the log: it is not this run's
    )


def _at(ts: str) -> float:
    """The epoch seconds of an event's timestamp (0 when it has none)."""
    return datetime.fromisoformat(ts).timestamp() if ts else 0.0


def free(repo: Path, item: str, holder: str, lane: str, agent: str) -> str:
    """Release the claim of a lane that did not start. "" when ``holder`` no longer holds it,
    else why it still does and the call that looks at it."""
    try:
        got = release(repo, item, note=f"spawn {lane} did not start", agent=holder)
        reason = "" if got.ok else got.reason
    except TimeoutError as exc:
        reason = str(exc)
    if not reason:
        return ""
    it = _load(repo, agent)[2].items.get(item)
    if it is None or it.lease is None or it.lease.holder != holder:
        return ""
    return (
        f"the lease of {holder} on {item} was not released ({reason}): it expires by itself, "
        f"or look with ddflow recover --item {item} --plan"
    )


def _changed(repo: Path, now: REG.Entry, judged: REG.Entry, agent: str) -> bool:
    """The lane is not the dead run that was judged: another identity, or something alive."""
    key = lambda x: (x.supervisor_pid, x.supervisor_start, x.lane_pid, x.started_at)  # noqa: E731
    if key(now) != key(judged) or REG.supervisor_alive(now):
        return True
    return launcher_alive(repo, now, agent) if never_ran(judged) else not agent_dead(now)


def _ended_since(events: list, lane: str, since: float) -> bool:
    """This run already has its end record (never a second end for one run)."""
    got = EN.ended_by_lane(events).get(lane)
    return got is not None and _at(got[0]) >= since


def _run_status(repo: Path, e: REG.Entry) -> tuple[NS, list, str]:
    """(the run's end status, its canonical events, the sentence why), from what was kept."""
    if never_ran(e):
        why = "settled by spawn stop: no supervisor was ever recorded, so no agent ran"
        status = NS(state="failed", exit_code=None, session=e.session, events=0, detail=why)
        return status, [], why
    rows, whole = REG.read_events_checked(repo, e.lane, e.events_offset)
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
    return status, events, why


def settle(repo: Path, e: REG.Entry, agent: str) -> O.Outcome:
    """Settle a lane whose processes are gone: write its run's one ``lane.ended`` (from the stream
    the supervisor kept: session, usage, whether the agent settled; the exit code died with the
    supervisor, so the class is read as unchecked; a run that never started is `launch_failed`),
    record the session for a resume and mark the registry entry ended or failed. A resume that
    never started is not counted. Nothing is signalled."""
    lane = e.lane
    never = never_ran(e)
    log, cfg, _st = _load(repo, agent)
    status, events, why = _run_status(repo, e)
    data = None
    try:
        # one settler at a time: the check and the append are one step under the lane's own lock
        with REG.locked(repo, lane):
            now = REG.read(repo, lane)
            if now is None or now.state not in REG.LIVE_STATES:
                why = f"ended: lane {lane} was settled by another stop"
                return O.refused("spawn.stop", why, lane={}, text=why)
            if _changed(repo, now, e, agent):
                why = (
                    f"changed: lane {lane} is running again (a resume started a new run since "
                    f"this stop judged it) -- next: ddflow spawn status {lane}"
                )
                return O.refused("spawn.stop", why, lane={}, text=why)
            if not _ended_since(log.read_all(), lane, e.started_at):
                data = EN.record(
                    log.append, cfg, lane=lane, item=e.item, status=status, harness=e.harness,
                    route=e.route, usage=EN.usage_of(events, cfg.lanes.end_model_patterns),
                    signals=("launch_failed",) if never else (), detail=why,
                )  # fmt: skip
            REG.clear_stop(repo, lane)
            # as a failed start does, the item is freed (a resume re-claims) BEFORE the entry
            # stops reading live: once it does, a resume's new claim has the same holder
            kept = free(repo, e.item, e.holder or lane, lane, agent) if never and e.item else ""
            REG.update(
                repo, lane, state=REG.FAILED if never else REG.ENDED, ended_at=CLOCK.wall(),
                session=status.session, detail=why,
                resumes=max(0, now.resumes - 1) if never else now.resumes,
            )  # fmt: skip
    except (TimeoutError, REG.LockTimeout) as exc:  # busy through every retry: nothing half-done
        msg = (
            f"lane {lane} stays unsettled: the end could not be written ({exc}) "
            f"-- next: ddflow spawn stop {lane}"
        )
        return O.failed("spawn.stop", msg)
    text = f"settled lane {lane}: {why}"
    if kept:
        text += f"\n  {kept}"
    if never and not status.session:  # no session to resume: a fresh run
        text += f"\n  next: ddflow spawn --run --template {e.template} --item {e.item}"
    else:
        text += f"\n  next: ddflow spawn resume {lane}"
    return O.ok(
        "spawn.stop", text=text,
        lane={"id": lane, "settled": True, "class": (data or {}).get("class", "")},
    )  # fmt: skip
