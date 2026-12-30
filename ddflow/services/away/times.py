"""Clock times of an away window, in the operator's zone, as instants. Pure over a `tzinfo`.

When the clocks change, a local time can be missing or come twice. Neither may give a window more
than was asked: a start takes the LATER reading, an end the EARLIER one."""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, tzinfo

HM = tuple[int, int]
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
EVERY_DAY = ("daily", "all", "every day")
_HM = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)")
#: Days looked at for the next night: any weekday comes within a week, and a night has two dates.
_AHEAD_DAYS = 9


def clock_time(text: str) -> HM | None:
    """`HH:MM` as (hour, minute); None for anything else."""
    m = _HM.fullmatch(text.strip())
    return (int(m.group(1)), int(m.group(2))) if m else None


def day_names(text: str) -> list[str] | None:
    """`mon,wed` or `daily` as day names in week order; None when one is no day."""
    if text.strip().lower() in EVERY_DAY:
        return list(DAYS)
    given = {d.strip().lower()[:3] for d in text.split(",") if d.strip()}
    return [d for d in DAYS if d in given] if given and given <= set(DAYS) else None


def instant(day: date, at: HM, zone: tzinfo, *, late: bool) -> float:
    """``at`` on ``day`` as an instant: the later of its two readings when ``late``, else the earlier
    (they differ only where the clocks change)."""
    local = datetime.combine(day, time(*at), zone)
    both = [local.replace(fold=f).timestamp() for f in (0, 1)]
    return max(both) if late else min(both)


def next_at(now: float, at: HM, zone: tzinfo, *, late: bool) -> float:
    """The first ``at`` after ``now``."""
    today = day_of(now, zone)
    days = (today + timedelta(days=n) for n in range(3))
    return next(t for t in (instant(d, at, zone, late=late) for d in days) if t > now)


def night(day: date, start: HM, until: HM, zone: tzinfo) -> tuple[float, float]:
    """The window that starts on ``day``: it ends the next day when ``until`` is not after ``start``."""
    end_day = day if until > start else day + timedelta(days=1)
    return instant(day, start, zone, late=True), instant(end_day, until, zone, late=False)


def next_night(
    now: float, start: HM, until: HM, days: list[str], last: date, zone: tzinfo, *, since: float
) -> tuple[float, float] | None:
    """The night that ``now`` is in, else the next one; none starts before ``since`` or on a day after
    ``last``."""
    first = day_of(max(now, since), zone) - timedelta(days=1)
    for n in range(_AHEAD_DAYS + 1):
        day = first + timedelta(days=n)
        if day > last or DAYS[day.weekday()] not in days:
            continue
        opens, ends = night(day, start, until, zone)
        if since <= opens < ends and now < ends:
            return opens, ends
    return None


def day_of(at: float, zone: tzinfo) -> date:
    return datetime.fromtimestamp(at, zone).date()


def shown(at: float, zone: tzinfo) -> str:
    """`Wed 2026-12-30 22:00`."""
    return datetime.fromtimestamp(at, zone).strftime("%a %Y-%m-%d %H:%M")
