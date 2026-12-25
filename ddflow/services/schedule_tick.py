"""The schedule tick: lazy, bounded, idempotent evaluation of due jobs (SJ-tick).

ddflow has no daemon (D-sched-no-daemon-r2), so "a job is due" is acted on by whatever ddflow call
comes next -- brief, session start, merge, complete -- through ONE entry, `run`, or from an external
timer through `ddflow schedule tick`. The semantics are the operator's (D-schedule-semantics-2026-11-23)
and `core.jobdue` does the due arithmetic (kinds, run key, jitter, missed policy, needs); this module
decides what to DO with a due occurrence:

* **claim before fire** -- `schedule.fire.claimed`, keyed on the run key (job + SCHEDULED instant) and
  written under the log's append lock BEFORE anything runs: two control sessions that both saw an
  occurrence due claim it once, the second finds the key taken and does not run (`decide_then_append`
  is the compare-and-swap, the idea of `lane.owned`'s epoch). The per-machine `schedule.tick` row of
  `services.ticks` is the cheap first gate: one tick at a time, throttled to `[scheduler]
  tick_min_interval_s`.
* **at-most-once start** -- an occurrence with any record (claimed, finished, skipped) is never fired
  again. A claim that never records an outcome is `interrupted` after `[scheduler] claim_ttl_s` and
  stays done: the crash is shown, not retried.
* **misfire / coalesce / jitter** -- `core.jobdue`: several missed occurrences are ONE run (the
  newest); a job whose policy is `skip` records `skipped(misfire)` for a late one, once.
* **decide before claim** -- a job's `when` condition (`services.jobwhen_grammar`) is decided before its
  occurrence is claimed: `fire` goes on; `skip` (false) records NOTHING and the occurrence stays due, so a
  later tick fires it once the condition holds (within the job's grace and misfire policy); `unavailable`
  (a fact it could not read, a stored condition that no longer compiles) records `skipped` once per key
  and NEVER fires. A job without a condition reads no fact.
* **overlap** -- `skip`: an occurrence is not started while the job, or a job it conflicts with (a shared
  concurrency group or overlapping scope), has a live claim; recorded `skipped(overlap)`, once.
  `queue_one` leaves the occurrence due for a later tick; `replace` needs a runner that can cancel
  (SJ-actions) and skips; `allow` ignores it.
* **bounded** -- a tick time budget, `[scheduler] max_fires_per_tick`, and the hourly cap
  `[triggers].max_fires_per_hour` that every job claim and trigger fire counts against; each stop is
  named in the report (`stopped`), never silent.
* **wall clock** -- a clock that reads behind the newest recorded fire fires nothing until it catches up;
  a jump forward is one coalesced run per job, never a storm. Every reading goes through the Clock port.
* **read verbs append nothing** -- `dry_run` decides and writes nothing; a tick with nothing due writes
  nothing and, on a repository with no job that has an action, reads nothing but the definitions.

What a due job DOES is a runner registered by action kind in `RUNNERS` (SJ-actions registers them). With
no runner for a job's action the tick does not claim it -- the report says `no-runner` -- so an occurrence
is never consumed by a tick that could not run it. The other stages of the same tick (event triggers, and
later wake-up delivery and bound moments) register in `STAGES`: ONE dispatch, not a second one per source.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..adapters.clock import Clock
from ..adapters.registry import Registry
from ..config import Config
from ..core import clock
from ..core import jobdue as JD
from ..core import jobwhen as JW
from ..core import schedule_fire as SF
from ..core.model import Schedule, State, fold, strict_refuses
from ..infra.log import EventLog
from . import jobdue as JDS
from . import jobfacts as JF
from . import jobwhen_grammar as JG
from . import mainwatch as MW
from . import schedule as SV
from . import schedule_spec as SP
from . import ticks as TK
from .logview import in_log_view, log_view, strict_view
from .schedule_clock import AtClock  # noqa: F401  (callers read it here)

TICK_NAME = "schedule.tick"

#: What a runner or a stage may raise without taking the call that asked down with it
#: (`core.schedule_fire.NONFATAL`, a leaf both this module and `jobfacts` import: no import cycle).
NONFATAL = SF.NONFATAL

#: Fire states a report row carries beside the `core.schedule_fire` outcomes.
WOULD_FIRE, NO_RUNNER, BLOCKED = "would-fire", "no-runner", "blocked"
#: A due occurrence whose condition is false: not claimed, nothing recorded, still due.
CONDITION_FALSE = "condition-false"
#: Row states that never land in the log.
UNWRITTEN = (WOULD_FIRE, NO_RUNNER, BLOCKED, CONDITION_FALSE)
SPENT = "budget: the time this tick had is spent"


@dataclass
class TickEnv:
    """What a tick runs with. ``clock`` is the Clock port: nothing here reads the time itself."""

    repo: Path
    cfg: Config
    log: EventLog
    clock: Clock
    via: str = "tick"
    dry_run: bool = False
    #: The explicit verb: ignores `[scheduler] tick = "off"`.
    force: bool = False
    #: Monotonic instant after which no new fire starts (None: unbounded).
    deadline: float | None = None
    #: Builds the facts a job's condition reads: (env, state, job, now) -> `jobfacts.FactCtx`. None:
    #: `default_fact_ctx` (the Git port, the log's events, main's state, each read only when needed).
    fact_ctx: Callable[[TickEnv, State, Schedule, float], JF.FactCtx] | None = None
    #: (state, events) of the command this tick rides on: a stage may judge from it that there is
    #: nothing to do. It never changes it, and what it writes is decided from the log.
    loaded: tuple[State, list[Any]] | None = None
    #: Is the budget the command gives this tick spent? Asked between the stages.
    expired: Callable[[], bool] = lambda: False


@dataclass
class Row:
    job: str
    key: str
    state: str
    reason: str = ""

    def data(self) -> dict[str, str]:
        return {"job": self.job, "key": self.key, "state": self.state, "reason": self.reason}


@dataclass
class TickReport:
    now: float
    via: str
    dry_run: bool = False
    rows: list[Row] = field(default_factory=list)
    #: Why the pass ended before it had looked at everything ("" when it had).
    stopped: str = ""
    notes: list[str] = field(default_factory=list)
    #: Per stage: what it did, one line (the trigger stage's decisions, a later stage's deliveries).
    stages: dict[str, str] = field(default_factory=dict)

    def fired(self) -> list[Row]:
        return [
            r
            for r in self.rows
            if r.state in (SF.RAN, SF.FAILED, SF.AWAITING_APPROVAL, SF.UNAVAILABLE)
        ]

    def wrote(self) -> bool:
        """Did anything land in the log? (A dry run never does.)"""
        return not self.dry_run and any(r.state not in UNWRITTEN for r in self.rows)

    def data(self) -> dict[str, Any]:
        return {
            "now": clock.iso_at(self.now),
            "via": self.via,
            "dry_run": self.dry_run,
            "rows": [r.data() for r in self.rows],
            "fired": len(self.fired()),
            "stopped": self.stopped,
            "notes": list(self.notes),
            "stages": dict(self.stages),
        }


@dataclass(frozen=True)
class FireResult:
    """What a runner says of one run: an outcome of `schedule_fire.OUTCOMES` (never `skipped` or
    `interrupted`: those are the tick's), a reason line, the items it filed."""

    outcome: str = SF.RAN
    reason: str = ""
    items: tuple[str, ...] = ()


@dataclass(frozen=True)
class FireCtx:
    """What a runner is given: the job, its verdict, the idempotency key (pass it on as
    `DDFLOW_FIRE_ID`), who asked, and the seconds of the tick's budget left."""

    env: TickEnv
    job: Schedule
    verdict: JD.Verdict
    key: str
    left_s: float


FireRunner = Callable[[FireCtx], FireResult]
#: Runners by action kind (`file_item`, `check`, `command`, ...): SJ-actions registers them.
RUNNERS: Registry[FireRunner] = Registry("fire runner")

Stage = Callable[[TickEnv, TickReport], None]
#: The stages of one tick, in registration order: jobs first (below); the api layer adds event
#: triggers; wake-up delivery and bound moments register theirs (CO-wake-fire-wiring, SJ-moments).
STAGES: Registry[Stage] = Registry("tick stage", order="registered")


# -- helpers --------------------------------------------------------------------------------------


def fireable(d: SV.Defined) -> bool:
    """A job the tick may fire: enabled, defined as a job (a `[cadence]` pass is a reminder the
    `ddflow cadence` surface reads), and carrying an action."""
    return (
        d.source != SV.SOURCE_CADENCE and d.job.enabled and bool((d.job.action or {}).get("kind"))
    )


#: Not part of a job's DEFINITION: a `pause --until` must not reset its failure streak.
_NOT_DEFINITION = ("paused_until", "paused_by")


def digest_of(job: Schedule) -> str:
    """The digest of a job's current definition (what a fire records, what a pause is judged against)."""
    return SF.definition_digest({k: v for k, v in asdict(job).items() if k not in _NOT_DEFINITION})


def paused_until(job: Schedule, now: float) -> str:
    """The instant a `schedule pause --until` holds ``job`` until, while it is still ahead; else ""."""
    return pause_covers(job, now)


def pause_covers(job: Schedule, at: float) -> str:
    """The pause instant when an occurrence at ``at`` falls before it, else "". The instant is kept after
    the pause ends (only `paused_by` is cleared), so an occurrence scheduled INSIDE the pause and judged by
    the first tick after it is still recorded skipped, never run late."""
    if not job.paused_until:
        return ""
    return job.paused_until if clock.epoch(job.paused_until, default=0.0) > at else ""


def has_fireable(defs: SV.Definitions) -> bool:
    return any(fireable(d) for d in defs.jobs.values())


def pending(repo: Path, cfg: Config, st: State, now: float) -> bool:
    """Could a tick do anything NOW, judged from the state a caller already holds? A cheap pre-check
    (no log read): the lazy call sites ask it so that an idle repository costs a few folds of nothing."""
    defs = SV.definitions(repo, cfg, st)
    if not has_fireable(defs):
        return False
    if SF.stale_claims(st.schedule_fires, now):
        return True
    for v in JDS.evaluate(cfg, st, defs, now):
        d = defs.jobs.get(v.job)
        if d is not None and fireable(d) and v.state in ("due", "skipped"):
            return True
    return False


def judged(env: TickEnv) -> tuple[State, list[Any]] | None:
    """`TickEnv.loaded` when a stage may judge from it; None: it reads the log."""
    if env.loaded is None or env.dry_run or env.log.skipped_lines or strict_refuses(env.loaded[0]):
        return None
    return env.loaded


def _jobs_idle(env: TickEnv, now: float) -> bool:
    """Does the command's load already say the jobs stage would do nothing at all?"""
    if (held := judged(env)) is None:
        return False
    st = held[0]
    return not (
        pending(env.repo, env.cfg, st, now)  # also a dead claim
        or SF.clock_behind_s(st.schedule_fires, now, env.cfg.scheduler.clock_skew_s)
        or any(j.paused_until and j.paused_by for j in st.schedules.values())
    )


def read_state(log: EventLog) -> State | None:
    """The state as read now; None when the log holds what this ddflow cannot read (what a
    strict `fold` refuses, or a damaged line): deciding without it could fire an occurrence
    twice. An unknown kind of a family no handler covers is counted, not refused."""
    if not in_log_view():
        return _read(log)[0]
    try:
        return strict_view(log)[0]
    except ValueError:
        return None


def _read(log: EventLog) -> tuple[State | None, list[Any]]:
    """`read_state`, and the events it folded (the jobs stage hands them to the conditions' facts, so
    a tick reads the log once for both)."""
    if in_log_view():
        try:
            st, events = strict_view(log)
        except ValueError:
            return None, []
        # This stage keeps notes in these two, and the view's State follows what it writes: with
        # copies no fire is noted twice.
        st = copy.copy(st)
        st.schedules = copy.deepcopy(st.schedules)
        st.schedule_fires = copy.deepcopy(st.schedule_fires)
        return st, events
    events = list(log.read_all())
    if log.skipped_lines:
        return None, events
    try:
        return fold(events, strict=True), events
    except ValueError:
        return None, events


def _trigger_fires_in_hour(st: State, now: float) -> int:
    return sum(
        1
        for fires in st.trigger_fires.values()
        for f in fires
        if now - clock.epoch(str(f.get("at", "")), default=0.0) < SF.HOUR_S
    )


# -- the writes -----------------------------------------------------------------------------------


def _claim(
    env: TickEnv,
    job: str,
    key: str,
    scheduled: str,
    now: float,
    digest: str = "",
    cover: float | None = None,
) -> str:
    """Claim ``key`` for this session: "" when claimed, else why not (another session claimed it, or a
    pause recorded since the tick read the state covers the occurrence at ``cover``). The decision is
    re-made under the append lock whenever the log moved, so two callers cannot both win and a pause
    that landed first is never claimed past."""
    why = {"text": ""}

    def free() -> bool:
        st = read_state(env.log)
        if st is None:
            why["text"] = "the log holds what this ddflow cannot read"
            return False
        if key in SF.claimed_keys(st.schedule_fires.get(job, ())):
            why["text"] = "another session claimed this occurrence"
            return False
        cur = st.schedules.get(job)
        held = pause_covers(cur, cover) if cur is not None and cover is not None else ""
        why["text"] = f"paused until {held} (recorded before the claim)" if held else ""
        return not held

    with log_view(), env.log.decide_then_append(free) as is_free:
        if not is_free:
            return why["text"] or "not claimed"
        env.log.append(
            "schedule.fire.claimed",
            job,
            {
                "job": job,
                "key": key,
                "scheduled": scheduled,
                "now": now,
                "ttl_s": int(env.cfg.scheduler.claim_ttl_s),
                "via": env.via,
                "session": env.log.agent_id,
                "digest": digest,
            },
        )
    return ""


def _finish(
    env: TickEnv, job: str, key: str, outcome: str, reason: str, now: float, took: float = 0.0
) -> None:
    """Record what became of ``key``; a run (`ran`/`failed`) is also the `cadence.ran` the
    evaluator reads as this occurrence done, under the same key."""
    env.log.append(
        "schedule.fire.finished",
        job,
        {
            "job": job,
            "key": key,
            "outcome": outcome,
            "reason": reason,
            "now": now,
            "took_s": round(took, 3),
            "via": env.via,
        },
    )
    if outcome in SF.RECORDED_AS_RUN:
        env.log.append(
            "cadence.ran",
            job,
            {
                "result": f"{key}: {outcome}",
                "evidence": {
                    "key": key,
                    "outcome": "ok" if outcome == SF.RAN else "failed",
                    "via": env.via,
                },
            },
        )


# -- the jobs stage -------------------------------------------------------------------------------


@dataclass
class _Pass:
    """One run of the jobs stage: the facts it reads and what it has done so far."""

    env: TickEnv
    rep: TickReport
    st: State
    defs: SV.Definitions
    now: float
    claimed: int = 0
    running: set[str] = field(default_factory=set)
    #: The job-independent sources the conditions read, read at most once in this pass.
    reads: SharedReads | None = None

    def left_s(self) -> float:
        if self.env.deadline is None:
            return float("inf")
        return self.env.deadline - self.env.clock.monotonic()

    def cap_reason(self) -> str:
        cfg = self.env.cfg
        if self.claimed >= cfg.scheduler.max_fires_per_tick:
            return f"[scheduler].max_fires_per_tick = {cfg.scheduler.max_fires_per_tick}"
        used = SF.hourly_claims(self.st.schedule_fires, self.now) + self.claimed
        used += _trigger_fires_in_hour(self.st, self.now)
        if used >= cfg.triggers.max_fires_per_hour:
            return f"[triggers].max_fires_per_hour = {cfg.triggers.max_fires_per_hour} ({used} in the last hour)"
        return ""


def _recover(p: _Pass) -> None:
    """A claim past its ttl with no outcome is `interrupted`: its claimant died or was cut."""
    for job, e in SF.stale_claims(p.st.schedule_fires, p.now):
        why = f"claimed at {clock.iso_at(float(e.get('claimed_now', 0.0)))} by {e.get('by', '?')} via {e.get('via', '?')}, no outcome within {int(e.get('ttl_s', 0))}s"
        p.rep.rows.append(Row(job, str(e["key"]), SF.INTERRUPTED, why))
        if not p.env.dry_run:
            _finish(p.env, job, str(e["key"]), SF.INTERRUPTED, why, p.now)


def _resume(p: _Pass) -> None:
    """A `pause --until` whose instant has passed ends with ONE `schedule.updated` (decided under the
    append lock from the log as it is now, so two sessions write one resume). A dry run writes nothing."""
    for jid, job in sorted(p.st.schedules.items()):
        if (
            job.removed
            or not job.paused_until
            or not job.paused_by
            or paused_until(job, p.now)
            or p.env.dry_run
        ):
            continue
        stamp = job.paused_until

        def still(jid: str = jid, stamp: str = stamp) -> bool:
            st = read_state(p.env.log)
            cur = st.schedules.get(jid) if st is not None else None
            return cur is not None and cur.paused_until == stamp and bool(cur.paused_by)

        with log_view(), p.env.log.decide_then_append(still) as due:
            if due:
                p.env.log.append(
                    "schedule.updated",
                    jid,
                    {
                        "paused_by": "",  # the instant stays: it still covers the occurrences inside it
                        "resumed": stamp,
                        "reason": f"the pause until {stamp} ended",
                    },
                )
                job.paused_by = ""


def _overlap(p: _Pass, d: SV.Defined) -> list[str]:
    """The jobs running now that ``d`` may not run beside (itself included): empty when it may start."""
    job = d.job
    if job.overlap == "allow":
        return []
    live = {j for j in p.st.schedule_fires if SF.running(p.st.schedule_fires, j, p.now)} | p.running
    conflicting = [job.id] + [c["id"] for c in SV.conflicts_of(p.defs, job.id, p.env.cfg)]
    return SF.blocked_by(live, conflicting)


def _record_skip(p: _Pass, v: JD.Verdict, reason: str) -> None:
    """A skipped occurrence is recorded once per key, so the history says why and a later tick
    does not write it again."""
    key = v.run_key
    if not key or key in SF.claimed_keys(p.st.schedule_fires.get(v.job, ())):
        return
    p.rep.rows.append(Row(v.job, key, SF.SKIPPED, reason))
    if not p.env.dry_run:
        _finish(p.env, v.job, key, SF.SKIPPED, reason, p.now)
        p.st.schedule_fires.setdefault(v.job, []).append({"key": key, "state": SF.SKIPPED})


def _fire(p: _Pass, d: SV.Defined, v: JD.Verdict, runner: FireRunner) -> None:
    env, key = p.env, v.run_key
    if env.dry_run:
        p.rep.rows.append(Row(d.job.id, key, WOULD_FIRE, v.reason))
        p.claimed += 1
        return
    scheduled = clock.iso_at(v.scheduled) if v.scheduled is not None else ""
    manual = (
        "@manual-" in key
    )  # `schedule run` is a person's or agent's explicit act: no pause applies
    cover = None if manual else (v.scheduled if v.scheduled is not None else p.now)
    refused = _claim(env, d.job.id, key, scheduled, p.now, digest_of(d.job), cover)
    if refused.startswith("paused until"):
        _record_skip(p, v, refused)
        return
    if refused:
        p.rep.rows.append(Row(d.job.id, key, BLOCKED, refused))
        return
    p.claimed += 1
    p.running.add(d.job.id)
    began = env.clock.monotonic()
    try:
        result = runner(FireCtx(env, d.job, v, key, p.left_s()))
        outcome, reason = result.outcome, result.reason
        if outcome not in (SF.RAN, SF.FAILED, SF.AWAITING_APPROVAL, SF.UNAVAILABLE):
            outcome, reason = SF.FAILED, f"the runner answered {result.outcome!r}, not an outcome"
    except NONFATAL as exc:  # a runner that raises is a run that failed, never a tick that did
        SF.raise_if_fatal(exc)
        outcome, reason = SF.FAILED, f"{type(exc).__name__}: {exc}"
    _finish(env, d.job.id, key, outcome, reason, env.clock.wall(), env.clock.monotonic() - began)
    if outcome in SF.RECORDED_AS_RUN:
        _switch_off_when_finished(env, d)
    p.rep.rows.append(Row(d.job.id, key, outcome, reason))


def _switch_off_when_finished(env: TickEnv, d: SV.Defined) -> None:
    """A one-shot with no time left to run switches itself off (SJ-time-spec), judged on the log with
    the run just recorded in it."""
    if not SP.is_one_shot(d.job):
        return
    st = read_state(env.log)
    if st is None:
        return  # it cannot be told: the job stays on, and the evaluator says `done` all the same
    defs = SV.definitions(env.repo, env.cfg, st)
    if JDS.is_finished(env.cfg, st, defs, d.job.id, env.clock.wall()):
        SP.switch_off_if_one_shot(env.log, d)


def fire_now(
    env: TickEnv, d: SV.Defined, st: State, defs: SV.Definitions, runner: FireRunner
) -> Row:
    """Run ONE job now, due or not (`schedule run`): the same claim-before-fire, the same outcome
    records, under a key of its own (`<job>@manual-<instant>`), so a manual run is never an
    occurrence of the schedule and the next scheduled one stays due. `env.dry_run` says `would-fire`
    and writes nothing. The caller has judged who may run it and that a runner exists."""
    now = env.clock.wall()
    key = f"{d.job.id}@manual-{clock.iso_at(now)}"
    verdict = JD.Verdict(
        job=d.job.id, due=True, state="due", reason="run now, by request", run_key=key
    )
    rep = TickReport(now, env.via, env.dry_run)
    _fire(_Pass(env, rep, st, defs, now), d, verdict, runner)
    return rep.rows[-1]


@dataclass
class SharedReads:
    """The sources every job's condition may read that do not depend on the job: the log's events and
    main's state. Each is read at most once per pass, on first need, however many jobs carry a
    condition (a per-job VALUE stays in the job's own `FactCtx`)."""

    env: TickEnv
    st: State
    _events: list[Any] | None = None
    _main: Any = None
    _main_read: bool = False

    def events(self) -> list[Any]:
        if self._events is None:
            self._events = list(self.env.log.read_all())
        return self._events

    def main(self) -> Any:
        if not self._main_read:
            self._main, self._main_read = MW.current(self.env.repo, self.env.cfg, self.st), True
        return self._main


def default_fact_ctx(
    env: TickEnv, st: State, job: Schedule, now: float, shared: SharedReads | None = None
) -> JF.FactCtx:
    """The facts of one job's decision. One context per job: a per-job fact (`age_days`, `churn_lines
    since=last_run`) is cached by the context, so two jobs never share one. The job-independent sources
    come from ``shared`` (once per pass); every source is lazy. `[scheduler] facts_max_git_calls` bounds
    the git calls the facts make through the context; main's state is the one `mainwatch` read."""
    reads = shared or SharedReads(env, st)
    return JF.FactCtx(
        repo=env.repo, cfg=env.cfg, st=st, now=now, events=reads.events, main=reads.main, job=job
    )


def _condition(p: _Pass, d: SV.Defined) -> JG.Decision:
    """The job's `when`, decided now: `fire` when it has none (no fact is read), else `decide`'s answer;
    a stored condition that no longer compiles is `unavailable`, never a fire."""
    if not d.job.when:
        return JG.Decision(JG.FIRE)
    try:
        compiled = JG.compile_when(d.job.when)
    except JW.WhenError as exc:
        return JG.Decision(JG.UNAVAILABLE, f"the condition does not compile: {exc}")
    if p.env.fact_ctx is not None:
        return JG.decide(compiled, p.env.fact_ctx(p.env, p.st, d.job, p.now))
    if p.reads is None:
        p.reads = SharedReads(p.env, p.st)
    return JG.decide(compiled, default_fact_ctx(p.env, p.st, d.job, p.now, p.reads))


def _judge(p: _Pass, d: SV.Defined, v: JD.Verdict) -> bool:
    """Handle one due verdict; False when the pass must stop (budget, caps)."""
    if (stop := p.cap_reason()) and not p.env.dry_run:
        p.rep.stopped = f"cap: {stop}"
        return False
    if p.left_s() <= 0:
        p.rep.stopped = SPENT
        return False
    if v.run_key in SF.claimed_keys(p.st.schedule_fires.get(v.job, ())):
        return True
    kind = (d.job.action or {}).get("kind", "")
    runner = RUNNERS.get(kind)
    if runner is None:
        p.rep.rows.append(
            Row(v.job, v.run_key, NO_RUNNER, f"no runner for the {kind!r} action yet")
        )
        return True
    if held := pause_covers(d.job, v.scheduled if v.scheduled is not None else p.now):
        _record_skip(p, v, f"paused until {held}")
        return True
    streak, why = SF.paused(
        p.st.schedule_fires.get(v.job, ()),
        digest_of(d.job),
        p.env.cfg.scheduler.pause_after_failures,
    )
    if streak:
        _record_skip(
            p,
            v,
            f"paused after {streak} failed fire(s) in a row, last: {why or 'no reason recorded'}",
        )
        return True
    held_by = _overlap(p, d)
    if held_by:
        if d.job.overlap == "queue_one":
            p.rep.rows.append(Row(v.job, v.run_key, BLOCKED, f"queued behind {', '.join(held_by)}"))
        else:
            note = "replace needs a runner that can cancel: " if d.job.overlap == "replace" else ""
            _record_skip(p, v, f"{note}overlap: {', '.join(held_by)} is still running")
        return True
    verdict = _condition(p, d)
    if verdict.decision == JG.SKIP:
        p.rep.rows.append(Row(v.job, v.run_key, CONDITION_FALSE, "the condition is false"))
        return True
    if verdict.decision != JG.FIRE:
        _record_skip(p, v, f"condition unavailable: {verdict.reason or 'it could not be decided'}")
        return True
    if p.left_s() <= 0:  # the condition took it
        p.rep.stopped = SPENT
        return False
    _fire(p, d, v, runner)
    return True


def jobs_stage(env: TickEnv, rep: TickReport) -> None:
    """Recover dead claims, then claim and run every due occurrence inside the caps."""
    if _jobs_idle(env, rep.now):
        return
    st, events = _read(env.log)
    if st is None:
        rep.stopped = (
            "unreadable: the log holds what this ddflow cannot read (upgrade, or `ddflow doctor`)"
        )
        return
    defs = SV.definitions(env.repo, env.cfg, st)
    if not has_fireable(defs):
        return
    p = _Pass(env, rep, st, defs, rep.now, reads=SharedReads(env, st, _events=events))
    behind = SF.clock_behind_s(st.schedule_fires, rep.now, env.cfg.scheduler.clock_skew_s)
    if behind:
        rep.stopped = f"clock: it reads {behind:.0f}s behind the newest recorded fire; nothing fires until it catches up"
        return
    _recover(p)
    _resume(p)
    for v in JDS.evaluate(env.cfg, st, defs, rep.now):
        d = defs.jobs.get(v.job)
        if d is None or not fireable(d):
            continue
        if v.state == "skipped":
            _record_skip(p, v, v.reason)
        elif v.due and not _judge(p, d, v):
            return


STAGES.register(jobs_stage, "jobs")


# -- the entry ------------------------------------------------------------------------------------


def run(env: TickEnv, *, stages: list[str] | None = None) -> TickReport:
    """One bounded tick: every stage (or the named ones) in order. Never raises: a stage that fails
    is a note on the report, and the call that asked goes on."""
    rep = TickReport(now=env.clock.wall(), via=env.via, dry_run=env.dry_run)
    if env.cfg.scheduler.tick == "off" and not env.force:
        rep.stopped = "off: [scheduler].tick = off (`ddflow schedule tick` still runs)"
        return rep
    if env.deadline is None:
        env.deadline = env.clock.monotonic() + float(env.cfg.scheduler.tick_budget_s)
    for name in stages or list(STAGES):
        if env.expired():  # cut: a later tick does the rest
            rep.stopped = SPENT
            break
        try:
            STAGES[name](env, rep)
        except NONFATAL as exc:
            SF.raise_if_fatal(exc)
            rep.notes.append(f"stage {name} failed: {type(exc).__name__}: {exc}")
        if rep.stopped.startswith(("budget", "unreadable", "clock")):
            break
    return rep


def lazy_tick(cfg: Config, target: Callable[[TK.TickCtx], str | None]) -> TK.Tick:
    """The throttled, budgeted, claimed `services.ticks` row the automatic call sites run through
    (`TK.run_due(ctx, ticks=[...])`). Deliberately NOT in the tick REGISTRY: that one runs on every
    `_load`, and a read verb must not write events."""
    sc = cfg.scheduler
    return TK.Tick(
        TICK_NAME,
        every_s=float(sc.tick_min_interval_s),
        budget_s=float(sc.tick_budget_s),
        target=target,
        enabled=lambda ctx: ctx.cfg.scheduler.tick == "lazy",
    )
