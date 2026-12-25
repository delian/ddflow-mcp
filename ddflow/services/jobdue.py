"""Which scheduled jobs are due: the facts for `core.jobdue` from the log and the definitions.

`core.jobdue` is pure; this reads the folded state (`cadence.ran` runs, completion counts), the
merged definitions (`services.schedule.definitions`) and is handed `now` by its caller -- the
Clock port's reading at the edge (`api.schedule`), a fake clock in a test. The `[cadence]`
passes are jobs here, evaluated with the policy they always had: due whenever elapsed (`once`),
no jitter, so `ddflow schedule due` agrees with `ddflow cadence` on them.
"""

from __future__ import annotations

from ..config import Config
from ..core import clock
from ..core import jobdue as JD
from ..core import schedule_fields as SF
from ..core import schedule_fire as FIRE
from ..core.model import State
from . import schedule as SV
from . import schedule_spec as SP

#: A run whose evidence says this did not succeed (`ddflow cadence --ran X --note ...` records
#: none: a run is a success unless its evidence names an outcome that was not).
FAILED_OUTCOMES = frozenset({"failed", "error", "timeout"})


def run_of(record: dict) -> JD.Run:
    evidence = record.get("evidence") or {}
    ev = evidence if isinstance(evidence, dict) else {}
    return JD.Run(
        at=clock.epoch(record.get("at", ""), naive="local"),
        key=str(ev.get("key", "") or ""),
        ok=str(ev.get("outcome", "ok")).lower() not in FAILED_OUTCOMES,
    )


def policy_of(j) -> str:
    """The evaluator's missed policy for a job: `skip`, or `once` (what SJ-fields calls `run_once`
    and `coalesce`: ONE run for however many occurrences were missed). A `misfire` the job set wins;
    else the legacy `missed = "once"`; else what the job does (`effective_misfire`)."""
    if j.misfire:
        return "skip" if j.misfire == "skip" else "once"
    if j.missed == "once":
        return "once"
    return "skip" if SF.effective_misfire(j) == "skip" else "once"


def spec_of(d: SV.Defined) -> JD.JobSpec:
    """The evaluator's view of a defined job. A `[cadence]` pass keeps the policy it always had."""
    j, from_config = d.job, d.source == SV.SOURCE_CADENCE
    return JD.JobSpec(
        id=j.id,
        cadence=dict(j.cadence),
        needs=tuple(j.needs),
        missed="once" if from_config else policy_of(j),
        jitter=0 if from_config else j.jitter,
        enabled=j.enabled,
        grace_s=float(SF.effective_grace_s(j)),
        expires_at=clock.epoch(j.expires_at, default=0.0) if j.expires_at else 0.0,
        max_runs=j.max_runs,
        triggers=SP.triggers_of(j),
        tz=j.tz,
        on_gap=j.on_gap,
        on_fold=j.on_fold,
    )


def _first_runs(st: State, defs: SV.Definitions) -> dict[str, float]:
    """The first-run instant of every built-in `[cadence]` calendar pass that never ran: the SAME
    function `ddflow cadence` uses (`schedule.first_run_of`). A job someone defined has none: it is
    due when never run, as it always was."""
    out: dict[str, float] = {}
    for jid, d in defs.jobs.items():
        days = d.job.cadence.get("every_days")
        if (
            d.source != SV.SOURCE_CADENCE
            or not isinstance(days, int | float)
            or st.cadences.get(jid)
        ):
            continue
        at = SV.first_run_of(st, jid, float(days))
        if at is not None:
            out[jid] = at
    return out


#: Outcomes that settle an occurrence WITHOUT a run (`cadence.ran` is written only for ran/failed).
SETTLED_WITHOUT_RUN = (FIRE.SKIPPED, FIRE.INTERRUPTED, FIRE.UNAVAILABLE)


def _settled(st: State) -> dict[str, float]:
    """job id -> the newest instant (the tick's Clock reading) an occurrence of a job that never ran was
    settled without running; the evaluator counts the next occurrence from it (Bb9960e3791)."""
    out: dict[str, float] = {}
    for jid, entries in st.schedule_fires.items():
        if st.cadences.get(jid):
            continue  # it ran: its last run is the anchor
        times = [
            float(e.get("finished_now") or 0.0)
            for e in entries
            if e.get("state") in SETTLED_WITHOUT_RUN and "@manual-" not in str(e.get("key", ""))
        ]
        if times and max(times) > 0:
            out[jid] = max(times)
    return out


def facts_of(st: State, defs: SV.Definitions, now: float) -> JD.Facts:
    tasks, phases = SV.done_counts(st)
    counted: dict[str, int] = {}
    for jid, d in defs.jobs.items():
        unit = next(iter(d.job.cadence), "")
        if unit in ("every_tasks", "every_phases"):
            counted[jid] = SV.count_at_last_run(st, jid, tasks if unit == "every_tasks" else phases)
    return JD.Facts(
        now=now,
        runs={jid: tuple(run_of(r) for r in runs) for jid, runs in st.cadences.items()},
        tasks_done=tasks,
        phases_done=phases,
        counted_at=counted,
        defined_at={jid: clock.epoch(d.job.at, default=0.0) for jid, d in defs.jobs.items()},
        zones=SP.zones_for([d.job for d in defs.jobs.values()]),
        first_runs=_first_runs(st, defs),
        settled=_settled(st),
        **_clocks(st, defs, now),
    )


def clock_start(st: State, jid: str) -> float:
    """When the clock of a job recorded in the log started (epoch seconds, 0 unknown): its last enable
    or trigger change; for a state folded without that note, its creation."""
    job = st.schedules.get(jid)
    return clock.epoch(st.schedule_armed.get(jid) or (job.at if job else ""), default=0.0)


def _clocks(st: State, defs: SV.Definitions, now: float) -> dict[str, dict]:
    """Since when each job's times count. A job in a file that no tick has seen yet counts from
    ``now``: it is not due before its first sighting is on record."""
    start: dict[str, float] = {}
    due: dict[str, dict[str, float]] = {}
    seen_at: dict[str, float] = {}
    for jid, d in defs.jobs.items():
        if d.source == SV.SOURCE_LOG:
            start[jid] = clock_start(st, jid)
            stored = st.schedule_due.get(jid, {})
        elif d.source == SV.SOURCE_CADENCE:
            continue
        else:
            seen = st.schedule_seen.get(jid, {}).get(SP.trigger_digest(d.job), {})
            start[jid] = seen_at[jid] = float(seen.get("now") or now)
            stored = seen.get("due", {})
        due[jid] = {
            text: at for text, iso in stored.items() if (at := clock.epoch(iso, default=0.0))
        }
    return {"counts_from": start, "due_at": due, "first_seen": seen_at}


def is_finished(cfg: Config, st: State, defs: SV.Definitions, jid: str, now: float) -> bool:
    """Whether no time of ``jid`` is left to run: every one-shot trigger was answered or can never
    fire, or the job ran out (`max_runs`, `expires_at`)."""
    verdict = next((v for v in evaluate(cfg, st, defs, now) if v.job == jid), None)
    return verdict is not None and verdict.state in ("done", "expired")


def evaluate(cfg: Config, st: State, defs: SV.Definitions, now: float) -> list[JD.Verdict]:
    """Every defined job's verdict at `now`, by id."""
    del cfg  # the knobs the evaluation reads are on the jobs themselves
    f = facts_of(st, defs, now)
    return JD.evaluate_all([spec_of(defs.jobs[i]) for i in sorted(defs.jobs)], f)
