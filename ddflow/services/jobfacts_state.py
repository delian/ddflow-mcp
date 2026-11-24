"""The facts the folded state answers (SJ-facts): main, bugs, the queue, activity, a job's age.

All are derived from `FactCtx` (the state, the Clock port's `now`, the lazy event reader, main's state);
none writes, none shells out. A fact whose source is missing or silent is UNAVAILABLE, not false:
`main_red` is unavailable when main's state is `unknown`; `idle_for_minutes` when no lane, session or lease
event exists to measure from; `advisories_new` while the advisory source (SEC-deps) is not installed.
"""

from __future__ import annotations

from typing import Any

from ..core import clock
from ..core import globs as GL
from .jobfacts import (
    BOOL,
    FACTS,
    FLOAT,
    INT,
    Arg,
    FactCtx,
    FactDef,
    FactValue,
    unavailable,
)

DAY_S = clock.AGE_UNITS["days"][0]
MIN_S = clock.AGE_UNITS["m"][0]
#: The event kinds that are somebody WORKING: a lane's life, a session's, a lease. The schedule's own
#: records (`schedule.*`, `cadence.ran`) are deliberately not here: a tick must not make the project look busy.
ACTIVITY_PREFIXES = ("lane.", "session.", "lease.")


def main_red(ctx: FactCtx, args: dict[str, Any]) -> FactValue:
    if ctx.main is None:
        return unavailable("no source for main's state was given")
    state = ctx.main()
    if getattr(state, "state", "") == "unknown":
        return unavailable(f"main's state is unknown: {getattr(state, 'why', '') or 'no evidence'}")
    return FactValue(bool(getattr(state, "red", False)))


def open_bugs(ctx: FactCtx, args: dict[str, Any]) -> FactValue:
    """Open bugs; with globs, those found in an item whose own globs overlap them (a bug with no
    known scope is not counted under a glob filter)."""
    want = [g for g in args["globs"] if g]
    count = 0
    for bug in ctx.st.bugs.values():
        if bug.fixed_at or bug.invalid_at:
            continue
        if want:
            item = ctx.st.items.get(bug.item)
            scope = list(getattr(item, "globs", []) or [])
            if not any(GL.overlap(a, b) for a in want for b in scope):
                continue
        count += 1
    return FactValue(count)


def queue_idle(ctx: FactCtx, args: dict[str, Any]) -> FactValue:
    """No item is held under a live lease: nobody is working the queue right now."""
    return FactValue(not ctx.st.active_leases(ctx.now, int(ctx.cfg.lease.grace_s)))


def advisories_new(ctx: FactCtx, args: dict[str, Any]) -> FactValue:
    return unavailable("no advisory source is installed (SEC-deps has not landed)")


def age_days(ctx: FactCtx, args: dict[str, Any]) -> FactValue:
    """Days since the job last ran, else since it was defined."""
    job = ctx.job
    if job is None:
        return unavailable("age_days needs a job")
    runs = ctx.st.cadences.get(job.id, [])
    stamp = str(runs[-1].get("at", "")) if runs else job.at
    at = clock.epoch(stamp, default=0.0)
    if not at:
        return unavailable(f"job {job.id} has neither a run nor a definition time")
    return FactValue(max(0.0, (ctx.now - at) / DAY_S))


def idle_for_minutes(ctx: FactCtx, args: dict[str, Any]) -> FactValue:
    """Minutes since the newest lane, session or lease event: no agent has done anything for this long."""
    newest = 0.0
    for ev in ctx.all_events():
        if str(ev.kind).startswith(ACTIVITY_PREFIXES):
            newest = max(newest, clock.epoch(str(ev.ts), default=0.0))
    if not newest:
        return unavailable("no lane, session or lease event exists to measure activity from")
    return FactValue(max(0.0, (ctx.now - newest) / MIN_S))


def first_run_wait(interval_s: float, anchor: float, now: float) -> float:
    """Seconds a job that never ran still waits for its FIRST real run: one full interval counted from
    ``anchor`` (when the job, or the project, began), so a maintenance pass does not fire the moment it
    is first seen. Pure; 0 once the interval has passed."""
    return max(0.0, anchor + interval_s - now)


def first_run_wait_s(ctx: FactCtx, args: dict[str, Any]) -> FactValue:
    """The first-run grace of a calendar job (`every_days`) that has not run yet: 0 once it ran or the
    interval is up. The anchor is the job's definition time, else the project's first event."""
    job = ctx.job
    if job is None:
        return unavailable("first_run_wait_s needs a job")
    days = (job.cadence or {}).get("every_days")
    if not isinstance(days, int | float) or isinstance(days, bool) or days <= 0:
        return unavailable(f"job {job.id} has no calendar interval (every_days)")
    if ctx.st.cadences.get(job.id):
        return FactValue(0.0)
    anchor = clock.epoch(job.at, default=0.0) or min(
        (clock.epoch(str(e.ts), default=0.0) for e in ctx.all_events() if e.ts), default=0.0
    )
    if not anchor:
        return unavailable("neither the job nor the log has a start time to count the grace from")
    return FactValue(first_run_wait(float(days) * DAY_S, anchor, ctx.now))


_GLOBS = (Arg("globs", "list", [], "path globs the count is limited to; empty is everything"),)

for _fact in (
    FactDef("main_red", BOOL, "main's last verified state is red", main_red),
    FactDef(
        "open_bugs", INT, "open bugs, optionally of items overlapping the globs", open_bugs, _GLOBS
    ),
    FactDef("queue_idle", BOOL, "no item is held under a live lease", queue_idle),
    FactDef("advisories_new", INT, "new dependency advisories since the last run", advisories_new),
    FactDef(
        "first_run_wait_s",
        FLOAT,
        "seconds a calendar job that never ran still waits for its first real run (one full interval)",
        first_run_wait_s,
    ),
    FactDef("age_days", FLOAT, "days since the job last ran, else since it was defined", age_days),
    FactDef(
        "idle_for_minutes",
        FLOAT,
        "minutes since the newest lane, session or lease event (no agent activity)",
        idle_for_minutes,
    ),
):
    FACTS.register(_fact)
