"""Due evaluation for scheduled jobs (B-sched-due, D-schedule-semantics-2026-11-23).

PURE: it is handed the facts -- `now`, the runs recorded under each job, the completion counts --
and reads no clock, no file and no log, so a test runs every case at a chosen instant and the
service layer decides where `now` comes from (the Clock port). The rule is
r-hexagonal-clean-architecture: nothing in `core` reads the wall clock.

What it decides, per job, is one `Verdict`:

* **kinds** -- `cadence` holds exactly one `{kind: value}`. A kind is a function
  `(value, job, facts) -> Reading` in the registry (`register_kind`): `every_days`, `every_tasks`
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
from typing import Any

from ..adapters.digest import content_digest
from . import clock

DAY_S = clock.AGE_UNITS["days"][0]
STATES = (
    "due",
    "not-due",
    "skipped",
    "waiting",
    "disabled",
    "expired",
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


Kind = Callable[[Any, JobSpec, Facts], Reading]
_KINDS: dict[str, Kind] = {}


def register_kind(name: str, read: Kind) -> Kind:
    """Add a cadence kind. Refused (ValueError) for a name already registered."""
    if name in _KINDS:
        raise ValueError(f"a cadence kind named {name!r} is already registered")
    _KINDS[name] = read
    return read


def kinds() -> tuple[str, ...]:
    return tuple(_KINDS)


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
        if self.since is None:
            shown: Any = "never"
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
    if last is None:
        return Reading(
            due=True,
            scheduled=f.defined_at.get(job.id) or None,
            every=period,
            unit="days",
            period_s=period * DAY_S,
            first=True,
        )
    age_days = (f.now - last.at) / DAY_S
    n = math.floor(age_days / period) if age_days >= 0 else 0
    if n >= 1:
        return Reading(
            due=True,
            scheduled=last.at + n * period * DAY_S,
            ordinal=n,
            since=age_days,
            every=period,
            unit="days",
            period_s=period * DAY_S,
        )
    return Reading(
        due=False,
        next_at=last.at + period * DAY_S,
        since=age_days,
        every=period,
        unit="days",
        period_s=period * DAY_S,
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


register_kind("every_days", _every_days)
register_kind("every_tasks", _counted("tasks"))
register_kind("every_phases", _counted("phases"))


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
        return _verdict(job, "expired", f"expired {clock.iso_at(job.expires_at)}")
    if job.max_runs and len(f.runs.get(job.id, ())) >= job.max_runs:
        return _verdict(job, "expired", f"already ran its {job.max_runs} run(s)")
    kind, value = next(iter(job.cadence.items()), ("", None))
    read = _KINDS.get(kind)
    if read is None:
        return _verdict(
            job, "unknown-kind", f"no cadence kind {kind!r} (known: {', '.join(_KINDS)})"
        )
    r = read(value, job, f)
    return _occurrence(job, r, f) if r.due else _not_due(job, r)


def _not_due(job: JobSpec, r: Reading) -> Verdict:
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
