"""The fire ledger of scheduled jobs: PURE rules over the claims and outcomes in the log (SJ-tick).

A fire is one occurrence of a job -- the job and its SCHEDULED instant, the run key `core.jobdue`
names (`j@2026-12-01T09:00:00.000000Z`). The life of one:

    claimed  -> ran | failed | awaiting_approval | unavailable     (a runner decided)
    claimed  -> interrupted                                        (nobody decided within the ttl)
    (none)   -> skipped                                            (late past its grace, or overlapped)

`schedule.fire.claimed` is written BEFORE anything runs and under the log's append lock, so two
control sessions that both saw an occurrence due claim it once: the second finds the key taken and
does not run. A claim that never records an outcome is not retried; after its ttl it is taken as
`interrupted`, which keeps the occurrence done (at-most-once START) and shows the crash. Nothing here
reads a clock, a file or the log: the caller hands `now` (the Clock port's reading), a test any instant.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from . import clock

#: Fire records kept per job in the folded state; every one stays in the log.
FIRES_KEPT = 20

CLAIMED = "claimed"
RAN, FAILED, SKIPPED, INTERRUPTED = "ran", "failed", "skipped", "interrupted"
AWAITING_APPROVAL, UNAVAILABLE = "awaiting_approval", "unavailable"
#: What a finished fire may say (the closed vocabulary of `schedule.fire.finished`).
OUTCOMES = (RAN, FAILED, SKIPPED, INTERRUPTED, AWAITING_APPROVAL, UNAVAILABLE)
#: The outcomes that make `cadence.ran` record the occurrence as done for the evaluator.
RECORDED_AS_RUN = (RAN, FAILED)

HOUR_S = float(clock.AGE_UNITS["h"][0])  # seconds in the hour the hourly cap counts over

Fires = Mapping[str, list[dict[str, Any]]]


def claimed_keys(entries: Iterable[Mapping[str, Any]]) -> set[str]:
    """Every run key with a record (claimed, finished or skipped): an occurrence NOT to fire again."""
    return {str(e.get("key", "")) for e in entries if e.get("key")}


def unfinished(entries: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [e for e in entries if e.get("state") == CLAIMED]


def is_live(entry: Mapping[str, Any], now: float) -> bool:
    """A claim still inside its ttl: the job counts as running."""
    return entry.get("state") == CLAIMED and now - float(entry.get("claimed_now", 0.0)) < float(
        entry.get("ttl_s", 0.0)
    )


def running(fires: Fires, job: str, now: float) -> Mapping[str, Any] | None:
    """The live claim of ``job``, or None."""
    return next((e for e in fires.get(job, ()) if is_live(e, now)), None)


def stale_claims(fires: Fires, now: float) -> list[tuple[str, Mapping[str, Any]]]:
    """Claims past their ttl with no outcome, as (job, entry), by job and key: what becomes `interrupted`."""
    return [
        (job, e)
        for job in sorted(fires)
        for e in fires[job]
        if e.get("state") == CLAIMED and not is_live(e, now)
    ]


def hourly_claims(fires: Fires, now: float) -> int:
    """Claims made in the hour before ``now``, across every job: what counts against the hourly cap."""
    return sum(
        1
        for entries in fires.values()
        for e in entries
        if e.get("claimed_now") is not None and now - float(e["claimed_now"]) < HOUR_S
    )


def newest_recorded(fires: Fires) -> float:
    """The latest `now` any fire record carries (0 when there is none)."""
    newest = 0.0
    for entries in fires.values():
        for e in entries:
            for field in ("claimed_now", "finished_now"):
                if e.get(field) is not None:
                    newest = max(newest, float(e[field]))
    return newest


def clock_behind_s(fires: Fires, now: float, skew_s: float) -> float:
    """How many seconds ``now`` reads behind the newest recorded fire beyond ``skew_s`` (0: fine)."""
    behind = newest_recorded(fires) - now
    return behind if behind > skew_s else 0.0


def blocked_by(running_jobs: Iterable[str], conflicting: Iterable[str]) -> list[str]:
    """The jobs a due job may not run beside that are running now, sorted."""
    live = set(running_jobs)
    return sorted(j for j in conflicting if j in live)
