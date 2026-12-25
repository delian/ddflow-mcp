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

import json
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from ..adapters.digest import content_digest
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

#: What a fire runner, a tick stage or a fact may raise without taking the call that asked down with
#: it: EVERY ordinary error family -- the operational ones and the programming slips alike, because one
#: job's bug must not stop the tick for the others; it is recorded (a failed run, an unavailable fact, a
#: stage note) with its type and message. Never what ends a process: `KeyboardInterrupt`, `SystemExit`,
#: `GeneratorExit`, and not `MemoryError` (a process out of memory must die; a claim is then recovered as
#: `interrupted`). Named, not `Exception`: the architecture ratchet counts blind excepts and this is the
#: list of what we expect (B6fccd69645 added the direct `Exception` subclasses the first list missed, e.g.
#: a `StopIteration` from `next()` on empty data, and `ExceptionGroup`, what a task group raises). A
#: `BaseExceptionGroup` (one carrying a `KeyboardInterrupt` or `SystemExit`) is not an `ExceptionGroup`
#: and stays fatal; an `ExceptionGroup` that wraps a `MemoryError` is re-raised by every handler through
#: `raise_if_fatal` (the except clause sees only the group). It lives in this leaf so that
#: `services.schedule_tick` and `services.jobfacts` share it without an import cycle.
NONFATAL = (
    ArithmeticError,
    AssertionError,
    AttributeError,
    BufferError,
    EOFError,
    ExceptionGroup,
    ImportError,
    LookupError,
    NameError,
    OSError,
    ReferenceError,
    RuntimeError,
    StopAsyncIteration,
    StopIteration,
    SyntaxError,
    SystemError,
    TypeError,
    ValueError,
    Warning,
)
#: What no handler may turn into a failed run, even wrapped in an `ExceptionGroup`.
FATAL_LEAVES = (MemoryError,)


def raise_if_fatal(exc: BaseException) -> None:
    """Re-raise ``exc`` when it is an `ExceptionGroup` carrying a fatal leaf (`MemoryError`): every
    `except NONFATAL` handler calls this first, so an out-of-memory process dies however it was wrapped."""
    if isinstance(exc, BaseExceptionGroup) and exc.subgroup(FATAL_LEAVES) is not None:
        raise exc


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


def hourly_trigger_fires(fires: Mapping[str, Sequence[Mapping[str, Any]]], now: float) -> int:
    """Trigger fires recorded in the hour before ``now``, counted beside `hourly_claims`."""
    return sum(
        1
        for tail in fires.values()
        for f in tail
        if now - clock.epoch(str(f.get("at", "")), default=0.0) < HOUR_S
    )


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


#: Fields of a job that are not part of its DEFINITION: who made it and when, and what the layers
#: derive. Editing any other field is a new definition, which resumes a paused job.
_NOT_DEFINITION = ("id", "at", "by", "removed", "layer", "locked", "origin", "definition_hash")


def definition_digest(fields: Mapping[str, Any]) -> str:
    """A short digest of a job's definition (a dict of its fields): the same job gives the same one,
    any edit another. A fire records it, so a failure streak belongs to ONE definition."""
    body = {k: v for k, v in fields.items() if k not in _NOT_DEFINITION}
    return content_digest(json.dumps(body, sort_keys=True, default=str), "sha256", length=16)


def failure_streak(entries: Iterable[Mapping[str, Any]], digest: str) -> tuple[int, str]:
    """``(how many fires in a row failed, the last reason)`` for the CURRENT definition: newest
    first, a `failed` or `interrupted` fire counts, a skip or a live claim is passed over, and a
    `ran` fire, or a fire of another definition, ends the streak."""
    count, reason = 0, ""
    for e in reversed(list(entries)):
        state = e.get("state")
        if state in (SKIPPED, CLAIMED, UNAVAILABLE, AWAITING_APPROVAL):
            continue
        if e.get("digest") and e.get("digest") != digest:
            break
        if state not in (FAILED, INTERRUPTED):
            break
        count += 1
        reason = reason or str(e.get("reason", ""))
    return count, reason


def paused(entries: Iterable[Mapping[str, Any]], digest: str, limit: int) -> tuple[int, str]:
    """``(streak, reason)`` when the streak has reached ``limit`` (0: no auto-pause), else ``(0, "")``."""
    if limit <= 0:
        return 0, ""
    count, reason = failure_streak(entries, digest)
    return (count, reason) if count >= limit else (0, "")


def pause_covers(job: Any, at: float) -> str:
    """The pause instant when an occurrence at ``at`` falls before it, else "". The instant is kept after
    the pause ends (only `paused_by` is cleared), so an occurrence scheduled INSIDE the pause and judged by
    the first tick after it is still recorded skipped, never run late."""
    if not job.paused_until:
        return ""
    return job.paused_until if clock.epoch(job.paused_until, default=0.0) > at else ""


def pause_over(job: Any, now: float) -> bool:
    """Is there a pause to lift: one whose instant has passed?"""
    held = not job.removed and job.paused_until and job.paused_by
    return bool(held and not pause_covers(job, now))
