"""When a never-run built-in calendar pass makes its FIRST real run (SJ-first-run-grace).

Decision D-first-run-spread-2026-11-24 (the operator: 'Wait one full interval, then run', refined by 'Or
better spread it the full run?'). A built-in `[cadence]` calendar pass that has never run does not fall
due the moment it is first seen, and the passes of a fresh project do not all fall due at once: each runs
for the first time at

    first_known + offset(job, project)        with 0 <= offset < one interval,

the offset a STABLE HASH of the job id and the project (never random), so a replay and a second machine
agree and a project gets its maintenance passes one at a time across the first interval, none skipped,
none later than one interval.

* ``first_known`` is the timestamp of the EARLIEST event in the project's log: the moment ddflow first
  knew this project. For a project that has existed longer than a pass's interval it is long past, so
  the pass is due exactly as it always was (a legacy log replays unchanged); with no readable first
  event (an empty or unstamped log) there is no grace and the pass is due, as before.
* the project is identified by that same timestamp: it is in the log, so every clone agrees.

PURE: the one function both `ddflow cadence` (`services.schedule.calendar_due`) and `schedule due`
(`services.jobdue`) call, so they cannot disagree. r-hexagonal-clean-architecture: no clock, no file.
"""

from __future__ import annotations

from ..adapters.digest import content_digest
from . import clock

#: Hex digits of the hash used for the offset: 64 bits, far more than a spread of seconds needs.
HASH_DIGITS = 16


def offset_s(job: str, project: str, interval_s: float) -> float:
    """The job's offset into the first interval, in ``[0, interval_s)``: a hash, never a draw."""
    if interval_s <= 0:
        return 0.0
    head = content_digest(f"{job}\0{project}", "sha256", length=HASH_DIGITS)
    return int(head, 16) / 16**HASH_DIGITS * interval_s


def earliest_ts(events) -> str:
    """The earliest event timestamp ("" for none): when ddflow first knew the project. The MINIMUM, so
    every clone folds the same value whatever order its shards were read in."""
    return min((e.ts for e in events if e.ts), default="")


def first_run_at(job: str, first_known: str, interval_s: float) -> float | None:
    """The instant (epoch seconds) ``job`` makes its first real run, or None when there is no grace
    to apply: ``first_known`` is empty or unreadable (a legacy log with no first event), or the
    interval is not positive. The caller treats None as 'due now', which is what it always was."""
    known = clock.epoch(first_known, default=0.0) if first_known else 0.0
    if known <= 0 or interval_s <= 0:
        return None
    return known + offset_s(job, first_known, interval_s)
