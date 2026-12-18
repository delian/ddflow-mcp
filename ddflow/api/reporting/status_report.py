"""`ddflow status-report`: the periodic report, built from the delta sections without a model.

It templates the sections of `ddflow delta` by id (`[status_report].sections`), adds the user's
own checklist, moves what waits on a person to the front, and covers the time since the last
report, so missed ones merge (D-periodic-status-report). The schedule tick delivers it: inline
for `ddflow schedule tick` (a harness timer, cron or systemd), detached from the automatic
calls, through `[wake].sink` when one is set and else in the next brief.

Ports and adapters: no new port. Reused: `adapters.clock` (due times), `services.jobs.launch`
(the detached process), `services.wake.sinks` (the outward delivery, the operator's `[wake]`),
`services.recovery_trigger` and, for the state file and its flock, `services.status_report`
over `infra.fsio`. New: that service (when it is due), this use case, the declared
`surfaces/declared/status_report.py` and the `[status_report]` knobs.
"""

from __future__ import annotations

import shlex
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...adapters.clock import DEFAULT as CLOCK
from ...config import Config
from ...core import clock
from ...core import outcome as O
from ...core import schedule_fire as SF
from ...core.measuring import is_measuring
from ...core.model import State
from ...infra.log import EventLog
from ...services import jobs as JOBS
from ...services import recovery as SR
from ...services import recovery_trigger as RTR
from ...services import schedule_tick as ST
from ...services import status_report as SS
from ...services.wake import sinks as WAKE
from .. import schedule_tick as TICK
from .._base import _load
from .delta import delta_report
from .delta_sections import SECTIONS, DeltaContext, left_to_users

VERB = "status-report"
#: The log of the detached pass, beside its state.
LOG = "status-report.log"
CHECKLIST = SS.CHECKLIST
HEADING = "# status report"


@dataclass(frozen=True)
class Snapshot:
    """What `decide` reads."""

    working: bool
    waiting: list[str]
    state: dict[str, Any]
    due: SS.Due


def _look(repo: Path, cfg: Config, log: EventLog, st: State, now: float) -> Snapshot:
    leave = left_to_users(cfg, log, st, now)
    busy, waiting = SS.working(st, cfg, now), SS.waiting_ids(st, cfg, now, leave)
    state = SS.load(repo)
    due = SS.decide(cfg, state, now, working=busy, waiting=waiting)
    return Snapshot(busy, waiting, state, due)


def snapshot(repo: Path, *, agent: str = "") -> Snapshot:
    log, cfg, st = _load(repo, agent)
    return _look(repo, cfg, log, st, CLOCK.wall())


def _template(cfg: Config) -> tuple[list[str], list[str]]:
    """The section ids in order, and the ones `delta` builds."""
    knobs = cfg.status_report
    ids = [s.strip() for s in knobs.sections if s.strip()] or list(SECTIONS)
    if knobs.checklist and CHECKLIST not in ids:
        ids.append(CHECKLIST)
    ids = list(dict.fromkeys(ids))
    return ids, [i for i in ids if i != CHECKLIST]


def _checklist(items: list[str]) -> dict[str, Any]:
    lines = [f"{len(items)} to check", *(f"[ ] {' '.join(i.split())}" for i in items)]
    return {
        "id": CHECKLIST,
        "title": "Your checklist",
        "status": "ok",
        "reason": "",
        "needs_person": False,
        "data": {"items": list(items)},
        "lines": lines,
        "whole": True,  # the user's own list is never cut
    }


def _build(
    repo: Path, cfg: Config, since: float, agent: str, waiting: list[str], relayed: bool
) -> O.Outcome:
    """The report; ``waiting`` gets the ids that wait for a person in the snapshot it was built
    from, so one that arrives during the build is neither missed nor sent twice."""
    ids, built_ids = _template(cfg)

    def arrange(sections: list[dict], ctx: DeltaContext) -> list[dict]:
        waiting[:] = SS.waiting_ids(ctx.st, cfg, ctx.now, ctx.leave)
        by = {s["id"]: s for s in sections if s["id"] in built_ids}
        if CHECKLIST in ids:
            by[CHECKLIST] = _checklist(cfg.status_report.checklist)
        # stable: what waits on a person leads, the rest keep the template's order
        return sorted((by[i] for i in ids), key=lambda s: not s["needs_person"])

    return delta_report(
        repo,
        since=clock.iso_at(since, timespec="seconds"),
        # a template of the checklist alone still needs one section to ask for
        sections=",".join(built_ids) or "progress",
        agent=agent,
        arrange=arrange,
        heading=HEADING,
        relayed=relayed,
    )


def _make(
    repo: Path,
    cfg: Config,
    now: float,
    seen: Snapshot,
    agent: str,
    waiting: list[str],
    relayed: bool,
) -> O.Outcome:
    """Build the report that is due or asked for."""
    starts = [t for t in (SS.base_time(seen.state), SS.unread_since(seen.state)) if t is not None]
    since = min(*starts, now) if starts else now - cfg.status_report.interval_s
    out = _build(repo, cfg, since, agent, waiting, relayed)
    if out.exit == O.FAIL:
        return out
    data = {k: out.data[k] for k in ("since", "now", "sections", "needs_person", "text")}
    if out.exit != O.OK:  # no section could be read: never a report that was made
        return O.nothing(VERB, out.reason, due=seen.due.due, **data)
    return O.ok(VERB, due=seen.due.due, **data)


def periodic_report(
    repo: Path,
    *,
    if_due: bool = False,
    agent: str = "",
    deliver: bool = False,
    detached: bool = False,
) -> O.Outcome:
    """The status report now. ``if_due``: only when the interval passed or something new waits
    on a person (exit 2 otherwise). ``deliver``: send it through `[wake].sink`, or keep it for
    the next brief (``detached``: nobody reads this process's stdout, so a sink that only
    prints there is not used). Either one is a PERIODIC report: it moves the clock and starts the recovery
    pass for crashed work. Without them it is only read, and changes nothing."""
    log, cfg, st = _load(repo, agent)
    with SS.locked(repo) as held:
        if not held:
            return O.nothing(VERB, "another report is being made")
        now = CLOCK.wall()
        seen = _look(repo, cfg, log, st, now)
        if if_due and not seen.due.due:
            if seen.due.arm:
                SS.save(repo, {**seen.state, "armed_at": now})
            why = "disabled" if not cfg.status_report.enabled else "not due"
            return O.nothing(VERB, why)
        waiting: list[str] = []
        out = _make(repo, cfg, now, seen, agent, waiting, if_due or deliver)
        if out.exit == O.FAIL or not (if_due or deliver):
            return out
        # `start` looks for crashed work itself and keeps every [recover] rule
        out.data["recovery_started"] = bool(
            cfg.status_report.recover and RTR.start(repo, st=st, cfg=cfg, agent=log.agent_id)
        )
        if out.exit != O.OK:  # the clock and the unread report wait for a readable one
            return out
        state = SS.sent(seen.state, now, waiting)
        state.pop("unread", None)  # this one covers it
        if deliver:
            sink = _wake(repo, cfg, log, out.data["text"], detached)
            out.data["delivered"] = sink or "kept for the next brief"
            if not sink:
                since = clock.parse_ts(out.data["since"]).timestamp()
                state["unread"] = {"text": out.data["text"], "since": since, "seen": []}
        SS.save(repo, state)
    return out


def _wake(repo: Path, cfg: Config, log: EventLog, text: str, detached: bool) -> str:
    """The sink that took the report, "" when none is set, none can be reached from here or it
    failed (recorded by `wake`)."""
    if not cfg.wake.sink or (detached and cfg.wake.sink in WAKE.STDOUT_SINKS):
        return ""
    out = WAKE.wake(log, cfg, repo, VERB, VERB, text)
    return cfg.wake.sink if out.exit == 0 else ""


def spawn(repo: Path, agent: str) -> bool:
    """Start the report detached, running THIS code, its output in ``LOG``."""
    root = shlex.quote(str(Path(__file__).resolve().parents[3]))
    code = "import sys; from ddflow.api.reporting.status_report import main; sys.exit(main())"
    command = (
        f'PYTHONPATH={root}"${{PYTHONPATH:+:$PYTHONPATH}}" '
        f"{shlex.join([sys.executable, '-P', '-c', code, str(repo), agent])}"
    )
    JOBS.launch(command, Path(repo), SR.local_dir(repo) / LOG)
    return True


def main(argv: list[str] | None = None) -> int:
    """The detached pass: ``<repo> <agent>``."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != len(("repo", "agent")):
        sys.stderr.write("usage: <repo> <agent>\n")
        return 2
    repo, agent = args
    out = periodic_report(Path(repo), if_due=True, agent=agent, deliver=True, detached=True)
    sys.stdout.write(f"{out.exit} {out.data.get('delivered', out.reason)}\n")
    # "not due" and "another is at it" are quiet; a report nobody could read is not a success
    unread = out.exit == O.NOTHING and "sections" in out.data
    return out.exit if out.exit == O.FAIL or unread else 0


def _take_look(repo: Path, cfg: Config, st: State) -> bool:
    """Is it this automatic call's turn to see what is due? Looking costs the operator queue,
    so it happens at most once per `[scheduler].tick_min_interval_s` among all callers, decided
    on the state read under the lock. Also starts the hour of a project that has none, at the
    first call that sees work."""
    with SS.locked(repo) as held:
        if not held:
            return False
        now = CLOCK.wall()  # under the lock: a wait for it must not leave a stale time
        state = SS.load(repo)
        base = SS.base_time(state)
        arm = base is None and (cfg.status_report.while_idle or SS.working(st, cfg, now))
        if arm:
            state = {**state, "armed_at": now}
        looked = state.get("looked_at")
        gap = cfg.scheduler.tick_min_interval_s
        early = base is None or now - base < cfg.status_report.interval_s
        # abs: a clock stepped back must not stop the looking for good
        due_look = not (isinstance(looked, int | float) and abs(now - looked) < gap) and (
            cfg.status_report.urgent or not early  # before the interval only a new wait can be due
        )
        if due_look:
            state = {**state, "looked_at": now}
        if due_look or arm:
            SS.save(repo, state)
    return due_look


def lazy(repo: Path, cfg: Config, st: State, log: EventLog) -> None:
    """The automatic call: start a detached pass when a report is due. Never builds it here (it
    takes seconds) and never raises. A new wait is sent before the interval, through the sink
    or to a later brief."""
    try:
        if not cfg.status_report.enabled or is_measuring():
            return
        if not _take_look(repo, cfg, st):
            return
        now = CLOCK.wall()
        seen = _look(repo, cfg, log, st, now)
        if not seen.due.due:
            return
        with SS.locked(repo) as held:
            if not held:
                return
            state = SS.load(repo)
            tried = state.get("tried_at")
            if isinstance(tried, int | float) and 0 <= now - tried < cfg.status_report.retry_s:
                return
            SS.save(repo, {**state, "tried_at": now})
        spawn(repo, log.agent_id)
    except SF.NONFATAL as exc:
        SF.raise_if_fatal(exc)
        sys.stderr.write(f"ddflow: status report not started ({exc})\n")


def stage(env: ST.TickEnv, rep: ST.TickReport) -> None:
    """The tick's stage: build and deliver a due report, for the explicit verb only (a harness
    timer, cron or systemd), since it takes seconds; the automatic calls start it detached
    (`lazy`). Quiet when nothing is due."""
    # a `--now` question is about another instant: the report only speaks of this one
    if env.dry_run or not env.force or isinstance(env.clock, ST.AtClock):
        return
    try:
        out = periodic_report(env.repo, if_due=True, agent=env.log.agent_id, deliver=True)
        if out.exit == O.OK:
            rep.stages["status_report"] = f"sent ({out.data['due']}): {out.data['delivered']}"
        elif out.exit == O.FAIL or "sections" in out.data:  # not the quiet "not due"
            rep.notes.append(f"status report: {out.reason}")
    except ST.NONFATAL as exc:  # a tick never raises
        ST.SF.raise_if_fatal(exc)
        rep.notes.append(f"status report: {exc}")


ST.STAGES.register(stage, "status_report")
TICK.AUTOMATIC.register(lazy, "status_report")
