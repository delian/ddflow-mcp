"""`ddflow schedule tick` and the lazy call sites of the schedule tick (SJ-tick).

`schedule_tick` is the explicit verb (an external cron or systemd timer, a person, a test): one
bounded tick that ignores the per-machine throttle. `lazy` is what brief, session start, merge and
complete call: it never raises, costs nothing on a repository with no job that has an action and no
trigger, and otherwise runs the tick through `services.ticks` (throttled by
`[scheduler] tick_min_interval_s`, budgeted by `tick_budget_s`, one at a time per machine).

The stages of a tick -- the jobs (`services.schedule_tick`), the event triggers (here) -- share ONE
dispatch (`STAGES`); wake-up delivery and bound moments register theirs the same way."""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path

from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.registry import Registry
from ..config import Config
from ..core import clock
from ..core import outcome as O
from ..core.model import State
from ..infra.log import EventLog
from ..services import schedule_doctor as SDOC  # noqa: F401 -- registers the alerts stage
from ..services import schedule_tick as ST
from ..services import ticks as TK
from ..services import triggers as TR
from ..services import watches as _watch  # registers the watch stage
from ..services.ci import deferred_run as DR
from ..services.logview import log_view
from ._base import _load, events_of
from .schedule import trigger_evaluate, triggers_idle

#: What else the automatic call starts, `(repo, cfg, state, log)`: registered by modules that
#: import this one (the periodic status report), so none is imported from here.
AUTOMATIC: Registry[Callable[[Path, Config, State, EventLog], None]] = Registry(
    "automatic call", order="registered"
)


def _has_triggers(repo: Path) -> bool:
    d = Path(repo) / TR.TRIGGERS_DIR
    return d.is_dir() and any(d.glob("*.toml"))


def triggers_stage(env: ST.TickEnv, rep: ST.TickReport) -> None:
    """Evaluate the event triggers (`trigger.fired` files their items). Quiet when nothing is met."""
    if not _has_triggers(env.repo):
        return
    held = ST.judged(env)
    if held is not None and triggers_idle(env.repo, env.cfg, *held, clock.iso_at(rep.now)):
        return
    out = trigger_evaluate(
        env.repo,
        now=clock.iso_at(rep.now),
        dry_run=env.dry_run,
        quiet_idle=True,
        agent=env.log.agent_id,
    )
    if out.exit == O.FAIL:
        rep.notes.append(f"triggers: {out.reason}")
        return
    rep.stages["triggers"] = (
        f"{out.data.get('fired', 0)} fired" if out.data.get("decisions") else ""
    )


ST.STAGES.register(triggers_stage, "triggers")


def _notice(repo: Path, what: str) -> str:
    """What to tell the caller of a command about ``what`` `DR.start_if_due` did: "" unless it started a
    run, which the command did not ask for."""
    if not what.startswith("started"):
        return ""
    log = Path(repo) / ".ddflow" / "local" / DR.RUN_LOG
    return (
        f"the scheduled whole-suite run was due and this command {what}. It runs in the "
        f"background, output in {log}. DDFLOW_SCHEDULER_TICK=off keeps "
        "the scheduler's tick from starting it."
    )


def started(repo: Path, *did: str) -> dict[str, str]:
    """``deferred_run`` for the outcome of a command one of whose starts (``did``) began a run."""
    told = next(filter(None, (_notice(repo, d) for d in did)), "")
    return {"deferred_run": told} if told else {}


#: The automatic calls that may start the whole-suite run: what changed main, never a read
#: (operator, Q57a9ffb8ff: "Only merges, completions, commands").
STARTERS = ("merge", "complete")


def _may_start(repo: Path, via: str) -> bool:
    return via in STARTERS and DR.own_checkout(repo)


def _tell(repo: Path, what: str) -> None:
    if told := _notice(repo, what):
        sys.stderr.write(f"ddflow: {told}\n")


def deferred_stage(env: ST.TickEnv, rep: ST.TickReport) -> None:
    """Start the deferred whole-suite run when one is due and the suite slot is idle: the tick of
    merge and complete, or the one asked for (CI-main-deferred-full). Quiet when nothing awaits, when
    the tick is a read's (brief, session start), and when the automatic tick is of a checkout no merge
    of which awaits it (a scratch copy, a clone)."""
    if env.dry_run or not (env.force or _may_start(env.repo, env.via)):
        return
    try:
        if not DR.store_for(env.repo).requests():
            return
        idle = DR.suite_idle(env.cfg)
        rep.stages["deferred"] = DR.start_if_due(env.repo, env.cfg, now=rep.now, idle=idle)
        _tell(env.repo, rep.stages["deferred"])  # here: the command may not wait for the tick's end
    except ST.NONFATAL as exc:  # a tick never raises
        ST.SF.raise_if_fatal(exc)
        rep.notes.append(f"deferred run: {exc}")


ST.STAGES.register(deferred_stage, "deferred")


def schedule_tick(
    repo: Path,
    *,
    now: float | None = None,
    dry_run: bool = False,
    via: str = "cli",
    agent: str = "",
) -> O.Outcome:
    """One tick, now: claim and run what is due, record what was skipped or interrupted, evaluate
    the event triggers. `dry_run` decides and writes nothing; `now` is the instant to judge at (the
    Clock port's reading by default). Exit 2 when there was nothing to do."""
    log, cfg, _st = _load(repo, agent)
    base = CLOCK if now is None else ST.AtClock(CLOCK, now)
    env = ST.TickEnv(Path(repo), cfg, log, base, via=via, dry_run=dry_run, force=True)
    with log_view():  # one read, for every stage
        rep = ST.run(env)
    data = rep.data()
    if rep.rows or any(rep.stages.values()) or rep.stopped or rep.notes:
        return O.ok("schedule.tick", **data)
    return O.nothing("schedule.tick", "nothing is due", **data)


def _worth_ticking(repo: Path, cfg: Config, st: State, via: str) -> bool:
    return (
        _has_triggers(repo)
        or (Path(repo) / _watch.WATCHES_DIR).is_dir()
        or ST.pending(repo, cfg, st, CLOCK.wall())
        or (via in STARTERS and bool(DR.store_for(repo).requests()))
    )


def lazy(
    repo: Path,
    *,
    via: str,
    agent: str = "",
    loaded: tuple[EventLog, Config, State] | None = None,
    dry_run: bool = False,
) -> dict[str, str]:
    """The automatic call: tick if `[scheduler].tick = lazy`, a tick could do something and this
    machine's throttle allows it (never on a ``dry_run``). Never raises; a caller that holds its (log, config, state) passes
    them so nothing is folded again: the tick then judges from that load whether anything is due,
    without changing it, and reads the log only to act. What the caller's outcome has to say of it:
    ``deferred_run`` when it started the whole-suite run (also on stderr, which an MCP client never
    sees)."""
    did: list[str] = []
    try:
        if dry_run or not (Path(repo) / ".ddflow").is_dir():
            return {}
        log, cfg, st = loaded or _load(repo, agent)
        DR.rebuild_if_on(cfg, DR.store_for(repo), st.items, now=CLOCK.wall())  # a lost store
        if cfg.scheduler.tick != "lazy":
            return {}
        for name in AUTOMATIC:  # each starts its own work detached and never raises
            AUTOMATIC[name](Path(repo), cfg, st, log)
        if not _worth_ticking(Path(repo), cfg, st, via):
            return {}
        events = events_of(st)
        held = None if events is None else ST.Loaded(log, st, events)
        env = ST.TickEnv(Path(repo), cfg, log, CLOCK, via=via, loaded=held)

        def target(ctx: TK.TickCtx) -> str | None:
            # When the command stops waiting: that may be before `tick_budget_s` is over.
            env.deadline = ctx.deadline
            with log_view():  # its own, in the tick's thread: opened by the first stage that acts
                rep = ST.run(env)
            did.append(rep.stages.get("deferred", ""))
            if rep.stopped == ST.SPENT:
                ctx.told_to_stop = True
            return f"{len(rep.rows)} row(s)" + (f"; stopped: {rep.stopped}" if rep.stopped else "")

        TK.run_due(
            TK.TickCtx(Path(repo), cfg, st, log.read_all),
            ticks=[ST.lazy_tick(cfg, target)],
            clock=CLOCK.wall,
            mono=CLOCK.monotonic,
        )
        if _may_start(repo, via):  # not held back by the tick's budget
            did.append(DR.retry_overdue(Path(repo), cfg, now=CLOCK.wall()))
            _tell(repo, did[-1])
    except ST.NONFATAL as exc:
        ST.SF.raise_if_fatal(exc)  # an out-of-memory group still ends the process
    return started(repo, *did)
