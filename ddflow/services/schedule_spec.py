"""The service side of the time grammar (SJ-time-spec): zones, and what a write echoes.

`core/schedule_spec` is pure over a `tzinfo` its caller supplies. Here the host's tz database is read
(`zoneinfo`), the machine's own zone is found (the project default zone: `TZ`, else where
`/etc/localtime` points), and the next fire times of a job are previewed in its zone and in UTC.

A zone the host cannot supply is NOT replaced by UTC: `zone` answers None and the evaluator reports the
trigger `unavailable` with the reason (a host without a tz database: install the OS `tzdata`, or set the
`tzdata` Python package). Only a job with no calendar trigger needs no zone at all.
"""

from __future__ import annotations

from datetime import tzinfo
from functools import lru_cache
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..adapters.digest import of_obj
from ..adapters.env import DEFAULT as ENV
from ..core import clock
from ..core import schedule_spec as SS
from ..core.model import Schedule
from . import schedule as SV

LOCALTIME = Path("/etc/localtime")
#: How many fire times a write echoes (D-schedule-semantics-2026-11-23: the next five).
ECHO_COUNT = 5
ONE_SHOT_FORMS = ("at", "in")


@lru_cache(maxsize=64)
def _zone(name: str) -> tzinfo | None:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


def machine_zone_name() -> str:
    """The IANA name of the machine's own zone, or "" when it cannot be told (never a guess)."""
    name = (ENV.get("TZ", "") or "").lstrip(":")
    if name and _zone(name) is not None:
        return name
    try:
        parts = LOCALTIME.resolve().parts
    except OSError:
        return ""
    if "zoneinfo" in parts:
        guess = "/".join(parts[parts.index("zoneinfo") + 1 :])
        if _zone(guess) is not None:
            return guess
    return ""


def zone(name: str) -> tzinfo | None:
    """The zone of ``name`` ("" = the machine's), or None when this host cannot supply it."""
    return _zone(name or machine_zone_name()) if (name or machine_zone_name()) else None


def zones_for(jobs: list[Schedule]) -> dict[str, tzinfo]:
    """Every zone the jobs' triggers can ask for: each job's, each zone named in a trigger's text, and
    the default (""). A zone this host lacks is left out, which makes its triggers `unavailable`."""
    names = {""} | {j.tz for j in jobs}
    for j in jobs:
        for t in j.triggers:
            form = next((f for f in SS.FORMS if f in t), "")
            if not form:
                continue
            try:
                names.add(SS.parse(form, t[form]).zone)
            except SS.SpecError:
                continue
    out: dict[str, tzinfo] = {}
    for n in names:
        z = zone(n)
        if z is not None:
            out[n] = z
    return out


def triggers_of(job: Schedule) -> tuple[tuple[str, str], ...]:
    """The job's time triggers as (form, text), in order."""
    out = []
    for t in job.triggers:
        if t.get("kind") == "time":
            form = next((f for f in SS.FORMS if f in t), "")
            if form:
                out.append((form, str(t[form])))
    return tuple(out)


def trigger_digest(job: Schedule) -> str:
    """What a sighting of a file's job is recorded under: its time triggers and their zone."""
    return of_obj([list(triggers_of(job)), job.tz], length=16)


def due_of(job: Schedule, start: float) -> dict[str, str]:
    """The due instant of each `in` trigger of ``job`` when its clock starts at ``start``, by the
    trigger's text: stored in the event that starts the clock, so the promise made then stands."""
    out: dict[str, str] = {}
    for form, text in triggers_of(job):
        if form == "in":
            try:
                when = SS.instant_of(SS.parse(form, text), created=start)
            except SS.SpecError:
                continue  # an unreadable spec is the evaluator's to report
            if when is not None:
                out[text] = clock.iso_at(when)
    return out


def is_one_shot(job: Schedule) -> bool:
    """Time triggers `at` / `in` only, and no cadence: a job that fires once."""
    forms = [form for form, _text in triggers_of(job)]
    return bool(forms) and not job.cadence and all(f in ONE_SHOT_FORMS for f in forms)


def switch_off_if_one_shot(log: Any, defined: Any) -> bool:
    """After a one-shot's LAST run is recorded (by `cadence --ran` or by the tick; the caller asks
    `jobdue.is_finished`, a second time or a run by hand leaves it on): `enabled = false`, its runs
    kept. Only a job DEFINED IN THE LOG is rewritten: an update event on a file or `[cadence]`
    job would replace its whole definition, and the evaluator reports a finished one `done` anyway.
    Returns whether it switched the job off."""
    job = defined.job
    if not (is_one_shot(job) and defined.source == SV.SOURCE_LOG and job.enabled):
        return False
    log.append("schedule.updated", job.id, {"enabled": False})
    return True


def preview_job(
    job: Schedule, now: float, count: int = ECHO_COUNT, *, created: float | None = None
) -> dict[str, Any]:
    """What a write echoes for ``job``: its next fire times, local to its zone and UTC, and any warning
    of the grammar. ``created``: when the job's clock started (default: ``now``). Nothing for a job
    with no time trigger; a problem named when a zone is missing."""
    forms = triggers_of(job)
    if not forms:
        return {"next_fires": [], "warnings": []}
    fires: list[float] = []
    warnings: list[str] = []
    problems: list[str] = []
    default = zone(job.tz)
    for form, text in forms:
        try:
            spec = SS.parse(form, text)
        except SS.SpecError as exc:
            problems.append(f"{form} {text!r}: {exc}")
            continue
        warnings += list(spec.warnings)
        tz = zone(spec.zone) if spec.zone else default
        try:
            fires += SS.preview(
                spec,
                count,
                after=now,
                zone=tz,
                created=created or now,
                on_gap=job.on_gap,
                on_fold=job.on_fold,
            )
        except SS.NoZone as exc:
            problems.append(f"unavailable: {exc}")
    shown = sorted(set(fires))[:count]
    shown_tz = default
    rows = [
        {"utc": SS.utc_text(i), "local": SS.local_text(i, shown_tz) if shown_tz else ""}
        for i in shown
    ]
    out: dict[str, Any] = {"next_fires": rows, "warnings": warnings}
    if problems:
        out["problems"] = problems
    out["zone"] = job.tz or machine_zone_name()
    return out
