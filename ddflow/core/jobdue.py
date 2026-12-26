"""Due evaluation for scheduled jobs (B-sched-due, D-schedule-semantics-2026-11-23).

PURE: it is handed the facts -- `now`, the runs recorded under each job, the completion counts --
and reads no clock, no file and no log, so a test runs every case at a chosen instant and the
service layer decides where `now` comes from (the Clock port). The rule is
r-hexagonal-clean-architecture: nothing in `core` reads the wall clock.

What it decides, per job, is one `Verdict`:

* **kinds** -- `cadence` holds exactly one `{kind: value}`. A kind is a function
  `(value, job, facts) -> Reading` in the registry (`KINDS`): `every_days`, `every_tasks`
  and `every_phases` are built in and read exactly as `ddflow cadence` always read them; the closed
  time grammar of SJ-time-spec (one-shot, in N minutes, cron5, every N units from an anchor, a zone)
  registers more kinds into the SAME seam, and everything below then applies to them unchanged.
* **run key** -- the job and the SCHEDULED instant (`j@2026-12-01T09:00:00.000000Z`), or the count
  milestone (`j#15`), never the time of the tick that noticed it. A run recorded under a key makes
  that occurrence done: two ticks, two sessions or a crash and a retry run one occurrence once.
* **jitter** -- a deterministic offset in `[0, jitter minutes)` from the job and the run key, so jobs
  due together do not all start together and a re-evaluation gives the same instant.
* **missed policy** -- lateness is `now - (scheduled + offset)`. `skip` drops an occurrence later than
  its grace (`grace_s`, SJ-fields: an hour unless the job says; never less than its jitter) and
  waits for the next; `once` runs it. Either way several missed occurrences are ONE run, the newest:
  never a catch-up of every period. A job that has never run is due, never "late".
* **limits** -- a job past `expires_at`, or that already ran `max_runs` times, is not due.
* **needs** -- Makefile semantics: due only when each upstream job's LATEST run succeeded since this
  job's own last run.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import tzinfo
from typing import Any

from ..adapters.digest import content_digest
from ..adapters.registry import Registry
from . import clock
from . import schedule_spec as SS

DAY_S = clock.AGE_UNITS["days"][0]
STATES = (
    "due",
    "not-due",
    "skipped",
    "waiting",
    "disabled",
    "expired",
    "done",
    "unavailable",
    "already-ran",
    "unknown-kind",
)


@dataclass(frozen=True)
class Run:
    """One recorded run of a job (a `cadence.ran`): when, under which run key, and whether it succeeded."""

    at: float
    key: str = ""
    ok: bool = True


@dataclass(frozen=True)
class JobSpec:
    """What the evaluator reads of a job: not the whole definition."""

    id: str
    cadence: Mapping[str, Any]
    needs: tuple[str, ...] = ()
    missed: str = "skip"  # skip | once: the policy in force (`services.jobdue` resolves misfire)
    jitter: int = 0  # minutes
    enabled: bool = True
    #: How late a `skip` job's occurrence may still start, in seconds.
    grace_s: float = 3600.0
    #: A UTC instant (epoch seconds) after which it stops firing, 0 = never; a cap on runs, 0 = none.
    expires_at: float = 0.0
    max_runs: int = 0
    #: The job's time triggers as (form, text): `at`, `in`, `every`, `cron`, `calendar` (SJ-time-spec).
    triggers: tuple[tuple[str, str], ...] = ()
    #: The IANA zone of a calendar trigger ("" = the machine's, resolved by the caller) and its DST policy.
    tz: str = ""
    on_gap: str = "shift"
    on_fold: str = "first"


@dataclass(frozen=True)
class Facts:
    """Everything the evaluation reads that is not the job: the clock (as a number), the runs, the counts."""

    now: float
    runs: Mapping[str, tuple[Run, ...]] = field(default_factory=dict)
    tasks_done: int = 0
    phases_done: int = 0
    #: job id -> the completion count its last run recorded (the baseline of a counted kind).
    counted_at: Mapping[str, int] = field(default_factory=dict)
    #: job id -> when it was defined (epoch seconds, 0 unknown): the instant a never-run job was due from.
    defined_at: Mapping[str, float] = field(default_factory=dict)
    #: job id -> the instant `in` and an unanchored `every` count from (epoch seconds): the last time the
    #: job was enabled or its triggers changed, for a job in a file its first sighting. Absent: when it
    #: was defined.
    counts_from: Mapping[str, float] = field(default_factory=dict)
    #: job id -> {the text of an `in` trigger: its due instant, as stored when its clock started}.
    due_at: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    #: job id -> when a job that a FILE defines was first seen: nothing scheduled before it runs.
    first_seen: Mapping[str, float] = field(default_factory=dict)
    #: job id -> the instant a never-run BUILT-IN calendar pass makes its first real run
    #: (`core.firstrun`): first known plus its offset into the first interval. A job absent here has no
    #: grace and is due when never run, as before.
    first_runs: Mapping[str, float] = field(default_factory=dict)
    #: job id -> the instant the newest occurrence of a NEVER-RUN job was settled without running (recorded
    #: skipped, interrupted or unavailable): its one run key is then used up, so the next occurrence is
    #: counted one period from here instead of staying due under the used key (Bb9960e3791).
    settled: Mapping[str, float] = field(default_factory=dict)
    #: zone name -> the `tzinfo` the CALLER resolved ("" is the job-default zone). A name missing here
    #: is a zone this host cannot supply: a trigger that needs it is `unavailable`, never UTC.
    zones: Mapping[str, tzinfo] = field(default_factory=dict)


@dataclass(frozen=True)
class Reading:
    """What a kind says about a job right now."""

    due: bool
    #: The nominal instant of the newest occurrence reached (None for a counted kind).
    scheduled: float | None = None
    #: Which occurrence: periods elapsed, or the count milestone.
    ordinal: int = 0
    #: The next instant it falls due, when it is not due now and the kind knows it.
    next_at: float | None = None
    since: float | int | None = None  # elapsed days / completed units; None: never ran
    every: float | int = 0
    unit: str = ""
    period_s: float | None = None
    first: bool = False  # the job never ran
    #: Why the kind cannot answer (an unknown zone, no creation time, text outside the grammar).
    problem: str = ""
    #: A one-shot whose instant was run: finished, never due again for it.
    done: bool = False


Kind = Callable[[Any, JobSpec, Facts], Reading]
#: The cadence kinds, in registration order. SJ-time-spec adds its kinds with `KINDS.register(fn, name)`.
KINDS: Registry[Kind] = Registry("cadence kind", order="registered")


@dataclass(frozen=True)
class Verdict:
    job: str
    due: bool
    state: str
    reason: str
    run_key: str = ""
    scheduled: float | None = None
    #: When the run may start: scheduled plus the jitter offset.
    runs_at: float | None = None
    late_s: float = 0.0
    next_at: float | None = None
    since: float | int | None = None
    every: float | int = 0
    unit: str = ""
    policy: str = ""
    jitter_s: float = 0.0
    waiting_on: tuple[str, ...] = ()

    def row(self) -> dict[str, Any]:
        """The row `ddflow cadence` prints (`cadence`, `since`, `every`, `unit`: the same
        text for the same pass) plus what the evaluation adds."""
        if self.unit == "instant":
            shown: Any = clock.iso_at(self.scheduled) if self.scheduled is not None else "-"
        elif self.since is None:
            shown = "never"
        elif self.unit == "days":
            shown = clock.fmt_age(float(self.since) * DAY_S, "days", places=1)
        else:
            shown = self.since
        row: dict[str, Any] = {
            "cadence": self.job,
            "since": shown,
            "every": self.every,
            "unit": self.unit,
            "state": self.state,
            "reason": self.reason,
            "run_key": self.run_key,
            "policy": self.policy,
        }
        if self.scheduled is not None:
            row["scheduled"] = clock.iso_at(self.scheduled)
        if self.runs_at is not None:
            row["runs_at"] = clock.iso_at(self.runs_at)
        if self.next_at is not None:
            row["next_at"] = clock.iso_at(self.next_at)
        if self.late_s:
            row["late_s"] = round(self.late_s, 1)
        if self.waiting_on:
            row["waiting_on"] = list(self.waiting_on)
        return row


# -- the built-in kinds ----------------------------------------------------------------------


def _newest(runs: tuple[Run, ...]) -> Run | None:
    return max(runs, key=lambda r: r.at, default=None)


def _every_days(value: Any, job: JobSpec, f: Facts) -> Reading:
    period = float(value)
    runs = f.runs.get(job.id, ())
    last = _newest(runs)
    if last is None and (first_at := f.first_runs.get(job.id)) is not None and f.now < first_at:
        return Reading(  # its first run is still ahead: not due until `first_at`
            due=False,
            next_at=first_at,
            every=period,
            unit="days",
            period_s=period * DAY_S,
            first=True,
        )
    anchor = last.at if last is not None else f.settled.get(job.id)
    if anchor is None:
        return Reading(
            due=True,
            scheduled=f.defined_at.get(job.id) or None,
            every=period,
            unit="days",
            period_s=period * DAY_S,
            first=True,
        )
    return _from_anchor(anchor, period, f.now, first=last is None)


def _from_anchor(anchor: float, period: float, now: float, *, first: bool) -> Reading:
    """The `every_days` reading counted from ``anchor``: the last run, or (a never-run job) the instant its
    first occurrence was settled without running."""
    age_days = (now - anchor) / DAY_S
    n = math.floor(age_days / period) if age_days >= 0 else 0
    since = None if first else age_days  # a never-run job has no "days since the last run"
    if n >= 1:
        return Reading(
            due=True,
            scheduled=anchor + n * period * DAY_S,
            ordinal=n,
            since=since,
            every=period,
            unit="days",
            period_s=period * DAY_S,
            first=first,
        )
    return Reading(
        due=False,
        next_at=anchor + period * DAY_S,
        since=since,
        every=period,
        unit="days",
        period_s=period * DAY_S,
        first=first,
    )


def _counted(unit: str) -> Kind:
    def read(value: Any, job: JobSpec, f: Facts) -> Reading:
        every = int(value)
        count = f.tasks_done if unit == "tasks" else f.phases_done
        base = min(f.counted_at.get(job.id, 0), count)
        since = count - base
        if every > 0 and since >= every:
            return Reading(
                due=True,
                ordinal=base + every * (since // every),
                since=since,
                every=every,
                unit=unit,
                first=not f.runs.get(job.id),
            )
        return Reading(due=False, since=since, every=every, unit=unit)

    return read


KINDS.register(_every_days, "every_days")
KINDS.register(_counted("tasks"), "every_tasks")
KINDS.register(_counted("phases"), "every_phases")


# -- the time grammar kinds (SJ-time-spec) -------------------------------------------------------------


def _time(form: str) -> Kind:
    def read(value: Any, job: JobSpec, f: Facts) -> Reading:
        try:
            spec = SS.parse(form, value)
        except SS.SpecError as exc:
            return Reading(due=False, problem=f"{form} {value!r}: {exc}")
        zone = f.zones.get(spec.zone or job.tz)
        created = f.counts_from.get(job.id) or f.defined_at.get(job.id) or None
        try:
            if spec.one_shot:
                stored = f.due_at.get(job.id, {}).get(str(value)) if form == "in" else None
                return _one_shot(spec, job, f, zone, created, stored)
            return _recurring(spec, job, f, zone, created)
        except (SS.NoZone, SS.NoCreated) as exc:
            return Reading(due=False, problem=str(exc))

    return read


def _answered(run: Run) -> float | None:
    """The instant of the occurrence ``run`` answered: the one in its key, or for a run recorded
    without one the time of its record; None for a run by hand, which answers none."""
    named = run.key.rpartition("@")[2] if "@" in run.key else ""
    if named.startswith("manual-"):
        return None
    return clock.epoch(named, default=run.at)


def _in_a_key(at: float) -> float:
    """``at`` as a run key holds it, to the microsecond. Two instants are compared only when both are:
    the clock is finer, and a rounded one can lie on either side of itself."""
    return clock.epoch(clock.iso_at(at))


def _answers(run: Run, when: float) -> bool:
    """Whether ``run`` made a one-shot's instant ``when`` done: it ran for that occurrence or for a
    later one (several missed are one run, the newest). A run by hand has a key of its own and
    answers none; one recorded without a key answers what lay behind it (Bdc924ba3c6)."""
    at = _answered(run)
    # by its text first: the key holds the instant rounded to the microsecond
    return at is not None and (run.key.endswith(f"@{clock.iso_at(when)}") or at >= when)


def _one_shot(
    spec: SS.Spec,
    job: JobSpec,
    f: Facts,
    zone: tzinfo | None,
    created: float | None,
    stored: float | None = None,
) -> Reading:
    when = stored or SS.instant_of(
        spec, zone=zone, created=created, on_gap=job.on_gap, on_fold=job.on_fold
    )
    if when is None:
        return Reading(
            due=False, done=True, unit="instant"
        )  # a skipped DST gap: it will never fire
    if any(_answers(run, when) for run in f.runs.get(job.id, ())):
        return Reading(due=False, done=True, scheduled=when, unit="instant")
    if when < f.first_seen.get(job.id, 0.0):
        return Reading(due=False, problem="its time passed before ddflow first saw this file")
    if f.now < when:
        return Reading(due=False, next_at=when, unit="instant")
    return Reading(due=True, scheduled=when, ordinal=1, unit="instant")


def _recurring(
    spec: SS.Spec,
    job: JobSpec,
    f: Facts,
    zone: tzinfo | None,
    created: float | None,
) -> Reading:
    kw = {"zone": zone, "created": created, "on_gap": job.on_gap, "on_fold": job.on_fold}
    # an occurrence at or before this is behind us
    lower = max(
        f.defined_at.get(job.id, 0.0),
        f.first_seen.get(job.id, 0.0),
        # a step counted from the clock's start: that instant itself is no occurrence
        (created or 0.0) if spec.from_created else 0.0,
        # the newest occurrence a run answered: not when it was recorded, since another one can fall
        # due while a late run is going, or just before a run by hand (B7fde6b92db)
        *(_answered(run) or 0.0 for run in f.runs.get(job.id, ())),
    )
    newest = SS.prev_at_or_before(spec, f.now, **kw)
    if newest is not None and _in_a_key(newest) > _in_a_key(lower):
        return Reading(due=True, scheduled=newest, ordinal=1, unit="instant")
    return Reading(due=False, next_at=SS.next_after(spec, max(f.now, lower), **kw), unit="instant")


for _form in SS.FORMS:
    KINDS.register(_time(_form), _form)


# -- the evaluation ------------------------------------------------------------------------


def jitter_offset(job: str, run_key: str, span_s: float) -> float:
    """A deterministic spread in `[0, span_s)` seconds from the job and the run key (a hash, not a
    random draw: the same occurrence is due at the same instant on every evaluation)."""
    if span_s <= 0:
        return 0.0
    head = content_digest(f"{job}\0{run_key}", "sha256", length=16)
    return int(head, 16) / 16**16 * span_s


def _key(job: str, reading: Reading, defined: float) -> str:
    if reading.scheduled is not None:
        return f"{job}@{clock.iso_at(reading.scheduled)}"
    if reading.first and reading.unit in ("days", "instant"):
        return f"{job}@first"
    return f"{job}#{reading.ordinal}"


def _waiting_on(job: JobSpec, f: Facts) -> tuple[str, ...]:
    own = _newest(f.runs.get(job.id, ()))
    since = own.at if own else float("-inf")
    out = []
    for up in job.needs:
        latest = _newest(f.runs.get(up, ()))
        if latest is None or not latest.ok or latest.at <= since:
            out.append(up)
    return tuple(out)


def _verdict(job: JobSpec, state: str, reason: str, **kw: Any) -> Verdict:
    return Verdict(
        job=job.id, due=state == "due", state=state, reason=reason, policy=job.missed, **kw
    )


def evaluate(job: JobSpec, f: Facts) -> Verdict:
    """Is `job` due at `f.now`, and for which occurrence?"""
    if not job.enabled:
        return _verdict(job, "disabled", "the job is disabled")
    if job.expires_at and f.now >= job.expires_at:
        return _expired(job, f)
    if job.max_runs and len(f.runs.get(job.id, ())) >= job.max_runs:
        return _verdict(job, "expired", f"already ran its {job.max_runs} run(s)")
    forms = [*job.cadence.items(), *job.triggers]
    if not forms:
        return _verdict(job, "unknown-kind", "the job has neither a cadence nor a time trigger")
    readings = []
    for kind, value in forms:
        read = KINDS.get(kind)
        if read is None:
            return _verdict(
                job, "unknown-kind", f"no cadence kind {kind!r} (known: {', '.join(KINDS)})"
            )
        readings.append(read(value, job, f))
    r = _combine(readings)
    return _occurrence(job, r, f) if r.due else _not_due(job, r)


def _expired(job: JobSpec, f: Facts) -> Verdict:
    """Past `expires_at`. A one-shot whose instant came before that and that nothing ran is named by its
    run key, so the tick can record that it was skipped."""
    ended = f"expired {clock.iso_at(job.expires_at)}"
    for form, text in job.triggers:
        r = KINDS[form](text, job, f) if form in ("at", "in") else None
        if r is not None and r.due and r.scheduled is not None and r.scheduled < job.expires_at:
            key = _key(job.id, r, 0.0)
            return _verdict(
                job,
                "expired",
                f"{ended}, before anything ran it",
                run_key=key,
                scheduled=r.scheduled,
            )
    return _verdict(job, "expired", ended)


def _combine(readings: list[Reading]) -> Reading:
    """One reading from the job's triggers: the newest occurrence reached (several due at once are ONE
    run), else a problem, else the soonest next time, else the first (all done)."""
    due = [r for r in readings if r.due]
    if due:
        return max(due, key=lambda r: (r.scheduled or 0.0, r.ordinal))
    live = [r for r in readings if not r.problem and not r.done]
    if live:
        return min(live, key=lambda r: r.next_at if r.next_at is not None else float("inf"))
    problems = [r for r in readings if r.problem]
    if problems and len(problems) == len(readings):
        return problems[0]
    return next((r for r in readings if r.done), readings[0])


def _not_due(job: JobSpec, r: Reading) -> Verdict:
    if r.problem:
        return _verdict(job, "unavailable", r.problem)
    if r.done:
        return _verdict(job, "done", "a one-shot that already ran (or can never fire)")
    why = "not yet"
    if r.next_at is not None:
        why = f"next due {clock.iso_at(r.next_at)}"
    elif r.every and r.unit in ("tasks", "phases"):
        why = f"{r.since} of {r.every} {r.unit} since the last run"
    return _verdict(
        job, "not-due", why, next_at=r.next_at, since=r.since, every=r.every, unit=r.unit
    )


def _occurrence(job: JobSpec, r: Reading, f: Facts) -> Verdict:
    """A kind says an occurrence is reached: is it already done, too early (jitter), too late
    (policy skip), waiting on its needs, or due?"""
    key = _key(job.id, r, f.defined_at.get(job.id, 0.0))
    span = job.jitter * 60.0
    runs_at = None if r.scheduled is None else r.scheduled + jitter_offset(job.id, key, span)
    common: dict[str, Any] = {
        "run_key": key,
        "scheduled": r.scheduled,
        "runs_at": runs_at,
        "jitter_s": span,
        "since": r.since,
        "every": r.every,
        "unit": r.unit,
    }
    if key in {run.key for run in f.runs.get(job.id, ()) if run.key}:
        return _verdict(job, "already-ran", f"this occurrence already ran ({key})", **common)
    if runs_at is not None and f.now < runs_at:
        return _verdict(
            job, "not-due", f"jitter: starts at {clock.iso_at(runs_at)}", next_at=runs_at, **common
        )
    late = max(0.0, f.now - runs_at) if runs_at is not None and not r.first else 0.0
    common["late_s"] = late
    if job.missed == "skip" and late > max(span, job.grace_s):
        nxt = None if r.period_s is None or r.scheduled is None else r.scheduled + r.period_s
        why = f"missed by {clock.fmt_age(late, 'h', places=1)} (policy skip): waits for the next"
        return _verdict(job, "skipped", why, next_at=nxt, **common)
    waiting = _waiting_on(job, f)
    if waiting:
        why = f"waiting for {', '.join(waiting)} (no successful run since this job's last)"
        return _verdict(job, "waiting", why, waiting_on=waiting, **common)
    return _verdict(job, "due", _why_due(r), **common)


def _why_due(r: Reading) -> str:
    if r.first:
        return "never run"
    if r.unit == "days":
        return f"{r.ordinal} period(s) elapsed since the last run"
    return f"{r.since} of {r.every} {r.unit} since the last run"


def evaluate_all(jobs: list[JobSpec], f: Facts) -> list[Verdict]:
    return [evaluate(j, f) for j in jobs]
