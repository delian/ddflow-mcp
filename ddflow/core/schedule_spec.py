"""The closed time grammar of a job's time trigger, and its pure `next_after` / `preview` (SJ-time-spec).

PURE. Text in, instants out, over a `tzinfo` the CALLER supplies: no clock, no file, no zone database
read here (the service layer resolves a zone name through `zoneinfo` and says so when the host has no
database: unavailable, never a silent UTC). Instants are epoch seconds. r-hexagonal-clean-architecture.

The grammar is hand-written and closed, like SJ-when-grammar (decision D-schedule-semantics-2026-11-23);
no croniter, no APScheduler, no dateparser, and natural language stays OUTSIDE ddflow (the calling model
translates; every write echoes the next fire times to confirm). A trigger names ONE form:

* ``at <instant>`` -- ``2026-12-01T09:00:00Z``, ``...+02:00``, or a local time ``2026-12-01 09:00``
  with an optional zone (``... Europe/Sofia``; else the job's zone). Fires once.
* ``in <duration>`` -- ``90s``, ``15m``, ``2h30m``, ``1d``, ``1w``, from the job's creation. Fires once.
* ``every <N><unit> [from <anchor>]`` -- units ``m h d w`` (minutes to weeks), RFC 5545 INTERVAL: an
  elapsed step for minutes and hours (zones do not matter), CALENDAR steps in the zone for days and
  weeks (the wall time of the anchor holds across a DST change, so ``every 3w`` is the same 09:00 of
  the right calendar week). The anchor is ``at``'s text; without one, the job's creation.
* ``cron`` -- five fields ``minute hour day-of-month month day-of-week`` (``*``, lists, ranges, steps,
  month and weekday names); when NEITHER day field starts with ``*`` a day matches either one (Vixie
  OR), and `warnings` says so; ``*/2`` is a star with a step, and a day must match both fields.
* ``calendar`` -- ``daily [at] HH:MM``, ``weekly mon,thu HH:MM``, ``monthly 1 HH:MM``,
  ``monthly last HH:MM``, ``monthly 3rd fri HH:MM`` (``1st`` .. ``5th``, ``last``), ``yearly 01-01 [HH:MM]``.

Every form may end with an IANA zone name (`Spec.zone`: the CALLER resolves that name and passes the
`tzinfo`; the core never maps a name to a zone); otherwise the job's zone applies. DST (D-schedule-semantics):
a wall time inside a spring-forward gap ``shift``s to the first valid instant after the gap (or ``skip``s
the occurrence), and one repeated by a fall-back runs once, at its ``first`` occurrence (or the ``last``).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo

from . import clock

FORMS = ("at", "in", "every", "cron", "calendar")
ON_GAP = ("shift", "skip")
ON_FOLD = ("first", "last")
#: How far a recurrence is searched for its next or previous occurrence (a Feb 29 or a rare
#: weekday-of-month atom is found within this; a rule that never matches is `None`, not a loop).
MAX_SEARCH_DAYS = 8 * 366 + 62  # a Feb 29 rule across the eight-year gap of 2100
MAX_TEXT = 200  # a spec is short; longer is refused
MAX_HOUR, MAX_MINUTE, MAX_DOM, CRON_FIELDS, NTH_WORDS = 23, 59, 31, 5, 2
MAX_COUNT = 1_000_000  # an `every` step count and a duration part: bounded, never unlimited
MAX_SECONDS = 20 * 366 * 86400  # no duration reaches past about twenty years
UNIT_S = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}
UNIT_NAMES = {
    "s": "s",
    "sec": "s",
    "second": "s",
    "seconds": "s",
    "m": "m",
    "min": "m",
    "minute": "m",
    "minutes": "m",
    "h": "h",
    "hour": "h",
    "hours": "h",
    "d": "d",
    "day": "d",
    "days": "d",
    "w": "w",
    "week": "w",
    "weeks": "w",
}
_MONTHS = {
    m: i for i, m in enumerate(("jan feb mar apr may jun jul aug sep oct nov dec").split(), 1)
}
_DOW = {d: i for i, d in enumerate("mon tue wed thu fri sat sun".split())}  # Python's weekday()
_NTH = {"1st": 1, "2nd": 2, "3rd": 3, "4th": 4, "5th": 5, "last": -1}
_ZONE = re.compile(r"[A-Za-z][A-Za-z0-9_+-]*(?:/[A-Za-z0-9_+-]+){0,2}")
_HM = re.compile(r"(\d{1,2}):(\d{2})")
_DUR = re.compile(r"(\d+)\s*([a-z]+)")


class SpecError(ValueError):
    """The text is not in the grammar."""


class NoZone(LookupError):
    """The spec needs a zone and the caller gave none (or the host cannot supply it)."""


class NoCreated(LookupError):
    """The spec is measured from the job's creation and the caller gave none."""


@dataclass(frozen=True)
class Anchor:
    """An instant as written: absolute (an offset or Z) or a local wall time in a zone."""

    instant: float | None
    local: datetime | None  # naive wall time when no offset was written
    zone: str  # a zone named in the text ("" = the job's)


@dataclass(frozen=True)
class DayRule:
    """Which calendar days a recurrence falls on. A day matches when it passes every present
    restriction; `either` makes the two day-of-month/day-of-week restrictions an OR (cron)."""

    months: frozenset[int] = frozenset(range(1, 13))
    dom: frozenset[int] | None = None  # 1..31, -1 = the last day
    dow: frozenset[int] | None = None  # 0 = Monday
    nth: tuple[tuple[int, int], ...] = ()  # (n, weekday): n = 1..5, -1 = last
    either: bool = False
    step_days: int = 0  # every N days from `start` (calendar steps)
    start: date | None = None


@dataclass(frozen=True)
class Spec:
    form: str
    text: str
    zone: str = ""  # a zone named in the text
    warnings: tuple[str, ...] = ()
    # one-shot
    at: Anchor | None = None
    after_s: float = 0.0
    # elapsed `every` (minutes, hours)
    step_s: float = 0.0
    anchor: Anchor | None = None
    # recurrences on the calendar
    days: DayRule | None = None
    times: tuple[tuple[int, int], ...] = ()
    #: `every Nd|Nw` with no anchor starts from the job's creation, at its wall time.
    from_created: bool = False

    @property
    def one_shot(self) -> bool:
        return self.form in ("at", "in")


# -- parsing ----------------------------------------------------------------------------------


def _split_zone(text: str) -> tuple[str, str]:
    """(the text without a trailing zone name, the zone or '')."""
    head, _, tail = text.strip().rpartition(" ")
    if head and _ZONE.fullmatch(tail) and ("/" in tail or tail == "UTC"):
        return head.strip(), tail
    return text.strip(), ""


def _anchor(text: str) -> Anchor:
    body, zone = _split_zone(text)
    try:
        return Anchor(clock.parse_ts(body, naive="refuse").timestamp(), None, zone)
    except clock.NoTimezone:  # a local wall time: its zone is the text's or the job's
        pass
    except clock.UNPARSEABLE as exc:
        raise SpecError(f"{text!r} is not an ISO instant or a local time: {exc}") from None
    try:
        return Anchor(None, clock.parse_ts(body).replace(tzinfo=None), zone)
    except clock.UNPARSEABLE as exc:
        raise SpecError(f"{text!r} is not an ISO instant or a local time: {exc}") from None


def parse_duration(text: str) -> float:
    """``2h30m`` -> seconds. Units s m h d w; at least one part; bounded."""
    t = text.strip().lower()
    parts = _DUR.findall(t)
    if not parts or "".join(f"{n}{u}" for n, u in parts) != re.sub(r"\s+", "", t):
        raise SpecError(f"{text!r} is not a duration such as 90s, 15m, 2h30m, 1d or 1w")
    total = 0.0
    for n, u in parts:
        unit = UNIT_NAMES.get(u)
        if unit is None:
            raise SpecError(f"unknown duration unit {u!r} in {text!r}: use s, m, h, d or w")
        if int(n) > MAX_COUNT:
            raise SpecError(f"{n} {u} is more than the bound {MAX_COUNT}")
        total += int(n) * UNIT_S[unit]
    if total <= 0 or total > MAX_SECONDS:
        raise SpecError(f"{text!r} must be above zero and under twenty years")
    return total


def _hm(text: str) -> tuple[int, int]:
    m = _HM.fullmatch(text.strip())
    if not m or int(m[1]) > MAX_HOUR or int(m[2]) > MAX_MINUTE:
        raise SpecError(f"{text!r} is not a time of day HH:MM")
    return int(m[1]), int(m[2])


def _field(text: str, lo: int, hi: int, names: dict[str, int] | None, what: str) -> frozenset[int]:
    out: set[int] = set()
    for part in text.split(","):
        base, _, step_text = part.partition("/")
        step = 1
        if step_text:
            if not step_text.isdigit() or int(step_text) < 1:
                raise SpecError(f"{what}: step {step_text!r} must be a positive number")
            step = int(step_text)
        if base == "*":
            a, b = lo, hi
        else:
            a_text, dash, b_text = base.partition("-")
            a = _value(a_text, names, what)
            b = _value(b_text, names, what) if dash else (hi if step_text else a)
        if not (lo <= a <= hi and lo <= b <= hi) or a > b:
            raise SpecError(f"{what}: {base!r} is outside {lo}-{hi}")
        out.update(range(a, b + 1, step))
    return frozenset(out)


_LONG = {
    "month": "january february march april may june july august september october november december",
    "day of week": "monday tuesday wednesday thursday friday saturday sunday",
}


def _value(text: str, names: dict[str, int] | None, what: str) -> int:
    if text.isdigit():
        return int(text)
    low = text.lower()
    if names and (low in names or low in _LONG.get(what, "").split()):
        return names[low[:3]]
    raise SpecError(f"{what}: {text!r} is not a number or a name")


def _parse_cron(text: str, zone: str) -> Spec:
    fields = text.split()
    if len(fields) != CRON_FIELDS:
        raise SpecError(
            f"cron has five fields (minute hour day-of-month month day-of-week), got {len(fields)}"
        )
    minute, hour, dom, month, dow = fields
    minutes = _field(minute, 0, 59, None, "minute")
    hours = _field(hour, 0, 23, None, "hour")
    doms = _field(dom, 1, 31, None, "day of month")
    months = _field(month, 1, 12, _MONTHS, "month")
    dows_cron = _field(dow, 0, 7, dict(zip(("sun", *_DOW), range(8), strict=False)), "day of week")
    dows = frozenset((d + 6) % 7 for d in dows_cron)  # cron Sunday = 0 or 7 -> Python weekday 6
    dom_star, dow_star = dom.startswith("*"), dow.startswith("*")
    warnings = ()
    if not dom_star and not dow_star:
        warnings = (
            "both day-of-month and day-of-week are set: a day matches EITHER (cron OR semantics), "
            "not both",
        )
    rule = DayRule(
        months=months,
        # a leading star chooses AND or OR; only one without a step leaves no day out (B6b281bf8c0)
        dom=None if dom_star and len(doms) == MAX_DOM else doms,
        dow=None if dow_star and len(dows) == len(_DOW) else dows,
        either=not dom_star and not dow_star,
    )
    times = tuple(sorted((h, m) for h in hours for m in minutes))
    return Spec("cron", text, zone, warnings, days=rule, times=times)


def _dow_list(text: str) -> frozenset[int]:
    out = set()
    for part in text.lower().split(","):
        key = part[:3]
        if key not in _DOW or part not in (key, *_LONG["day of week"].split()):
            raise SpecError(f"{part!r} is not a weekday (mon, tue, ...)")
        out.add(_DOW[key])
    return frozenset(out)


def _time_of_day(rest: list[str]) -> tuple[int, int]:
    """Take a trailing ``[at] HH:MM`` off ``rest`` (no time of day is midnight)."""
    if rest and _HM.fullmatch(rest[-1]):
        when = _hm(rest.pop())
        if rest and rest[-1] == "at":
            rest.pop()
        return when
    if len(rest) == NTH_WORDS and rest[0] == "at":
        when = _hm(rest[1])
        rest.clear()
        return when
    return (0, 0)


def _monthly(text: str, zone: str, rest: list[str], when: tuple[int, int]) -> Spec | None:
    if len(rest) == 1 and (rest[0].isdigit() or rest[0] == "last"):
        day = -1 if rest[0] == "last" else int(rest[0])
        if day != -1 and not 1 <= day <= MAX_DOM:
            raise SpecError(f"monthly day {rest[0]!r} must be 1-{MAX_DOM} or last")
        return Spec("calendar", text, zone, days=DayRule(dom=frozenset({day})), times=(when,))
    if len(rest) == NTH_WORDS and rest[0] in _NTH:
        wd = _dow_list(rest[1])
        if len(wd) != 1:
            raise SpecError("monthly <nth> takes ONE weekday")
        rule = DayRule(nth=((_NTH[rest[0]], next(iter(wd))),))
        return Spec("calendar", text, zone, days=rule, times=(when,))
    return None


def _yearly(text: str, zone: str, rest: list[str], when: tuple[int, int]) -> Spec | None:
    if len(rest) != 1 or not re.fullmatch(r"\d\d-\d\d", rest[0]):
        return None
    month, day = int(rest[0][:2]), int(rest[0][3:])
    try:
        date(2024, month, day)  # a leap year: 02-29 is a real yearly date (it skips common years)
    except ValueError:
        raise SpecError(f"yearly {rest[0]!r} is not a MM-DD date") from None
    rule = DayRule(months=frozenset({month}), dom=frozenset({day}))
    return Spec("calendar", text, zone, days=rule, times=(when,))


def _parse_calendar(text: str, zone: str) -> Spec:
    words = text.lower().split()
    if not words:
        raise SpecError("calendar needs daily, weekly, monthly or yearly")
    atom, rest = words[0], words[1:]
    when = _time_of_day(rest)
    spec: Spec | None = None
    if atom == "daily" and not rest:
        spec = Spec("calendar", text, zone, days=DayRule(), times=(when,))
    elif atom == "weekly" and len(rest) == 1:
        spec = Spec("calendar", text, zone, days=DayRule(dow=_dow_list(rest[0])), times=(when,))
    elif atom == "monthly":
        spec = _monthly(text, zone, rest, when)
    elif atom == "yearly":
        spec = _yearly(text, zone, rest, when)
    if spec is None:
        raise SpecError(
            f"calendar {text!r}: use daily HH:MM, weekly mon,thu HH:MM, monthly 1|last HH:MM, "
            "monthly 3rd fri HH:MM or yearly 01-01 [HH:MM]"
        )
    return spec


def _parse_every(text: str, zone: str) -> Spec:
    head, sep, anchor_text = text.partition(" from ")
    m = re.fullmatch(r"(\d+)\s*([a-z]+)", head.strip().lower())
    if not m:
        raise SpecError(f"every takes <N><unit> [from <anchor>], got {text!r}")
    n, unit = int(m[1]), UNIT_NAMES.get(m[2], "")
    if unit not in ("m", "h", "d", "w"):
        raise SpecError(f"every units are m, h, d and w (minutes to weeks), got {m[2]!r}")
    if not 1 <= n <= MAX_COUNT:
        raise SpecError(f"every {n}{unit}: the step must be 1-{MAX_COUNT}")
    anchor = _anchor(anchor_text) if sep else None
    zone = zone or (anchor.zone if anchor else "")
    if unit in ("m", "h"):
        return Spec(
            "every", text, zone, step_s=n * UNIT_S[unit], anchor=anchor, from_created=anchor is None
        )
    step_days = n * (7 if unit == "w" else 1)
    return Spec(
        "every",
        text,
        zone,
        anchor=anchor,
        days=DayRule(step_days=step_days),
        from_created=anchor is None,
    )


def parse(form: str, text: str) -> Spec:
    """The text of one time trigger as a `Spec`. Raises `SpecError` naming what is wrong."""
    if form not in FORMS:
        raise SpecError(f"a time trigger is one of {', '.join(FORMS)}, got {form!r}")
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
        raise SpecError(f"{form}: a spec of 1-{MAX_TEXT} characters is needed")
    body, zone = _split_zone(text) if form != "every" else (text.strip(), "")
    if form == "at":
        a = _anchor(text)
        return Spec("at", text, a.zone, at=a)
    if form == "in":
        return Spec("in", text, zone, after_s=parse_duration(body))
    if form == "every":
        return _parse_every(body, "")
    if form == "cron":
        return _parse_cron(body, zone)
    return _parse_calendar(body, zone)


# -- local time on a zone ------------------------------------------------------------------------


def _local(instant: float, tz: tzinfo) -> datetime:
    return datetime.fromtimestamp(instant, tz)


def resolve_local(
    naive: datetime, tz: tzinfo, on_gap: str = "shift", on_fold: str = "first"
) -> float | None:
    """The instant of a local wall time. A time that exists once is that instant; one that exists twice
    (a fall-back repeat) is its `first` or `last` occurrence; one that does not exist (a spring-forward
    gap) is the first valid instant after the gap (`shift`) or None (`skip`)."""
    a, b = naive.replace(tzinfo=tz, fold=0), naive.replace(tzinfo=tz, fold=1)
    ua, ub = a.timestamp(), b.timestamp()
    ok_a, ok_b = (
        _local(ua, tz).replace(tzinfo=None) == naive,
        _local(ub, tz).replace(tzinfo=None) == naive,
    )
    if ok_a and ok_b:
        return ua if ua == ub else (min(ua, ub) if on_fold == "first" else max(ua, ub))
    if ok_a or ok_b:
        return ua if ok_a else ub
    if on_gap == "skip":
        return None
    lo, hi = sorted((ua, ub))
    after = _local(hi, tz).utcoffset()
    lo_i, hi_i = math.floor(lo), math.ceil(hi)
    while lo_i < hi_i:  # the first whole second whose offset is the one AFTER the gap
        mid = (lo_i + hi_i) // 2
        if _local(mid, tz).utcoffset() == after:
            hi_i = mid
        else:
            lo_i = mid + 1
    return float(lo_i)


def _need_zone(spec: Spec, zone: tzinfo | None) -> tzinfo:
    if zone is None:
        raise NoZone(f"{spec.form} {spec.text!r} needs a time zone and none is available")
    return zone


# -- occurrences ----------------------------------------------------------------------------------


def _nth_weekday(d: date, n: int, wd: int) -> bool:
    if d.weekday() != wd:
        return False
    if n > 0:
        return (d.day - 1) // 7 + 1 == n
    return (d + timedelta(days=7)).month != d.month  # the last such weekday of its month


def _dom_ok(d: date, dom: frozenset[int]) -> bool:
    last = (d + timedelta(days=1)).month != d.month
    return d.day in dom or (-1 in dom and last)


def day_ok(rule: DayRule, d: date) -> bool:
    if rule.step_days:
        return (
            rule.start is not None
            and d >= rule.start
            and (d - rule.start).days % rule.step_days == 0
        )
    if d.month not in rule.months:
        return False
    if rule.nth:
        return any(_nth_weekday(d, n, wd) for n, wd in rule.nth)
    by_dom = None if rule.dom is None else _dom_ok(d, rule.dom)
    by_dow = None if rule.dow is None else d.weekday() in rule.dow
    if rule.either:
        return bool(by_dom or by_dow)
    return all(x for x in (by_dom, by_dow) if x is not None)


def _rule_and_times(
    spec: Spec, tz: tzinfo, created: float | None, on_gap: str, on_fold: str
) -> tuple[DayRule, tuple[tuple[int, int], ...]]:
    """The day rule and the times of day, with an `every Nd|Nw` anchor filled in."""
    assert spec.days is not None
    if not spec.days.step_days:
        return spec.days, spec.times
    if spec.anchor is not None and spec.anchor.local is not None:
        wall = spec.anchor.local
    else:
        if spec.anchor is not None and spec.anchor.instant is not None:
            inst = spec.anchor.instant
        elif created is not None:
            inst = created
        else:
            raise NoCreated(f"every {spec.text!r} counts from the job's creation, which is unknown")
        wall = _local(inst, tz).replace(tzinfo=None)
    rule = DayRule(step_days=spec.days.step_days, start=wall.date())
    return rule, ((wall.hour, wall.minute),)


def _day_instants(
    d: date, times: tuple[tuple[int, int], ...], tz: tzinfo, on_gap: str, on_fold: str
) -> list[float]:
    out = []
    for h, m in times:
        got = resolve_local(datetime.combine(d, time(h, m)), tz, on_gap, on_fold)
        if got is not None:
            out.append(got)
    return sorted(set(out))


def _one_shot_instant(
    spec: Spec, zone: tzinfo | None, created: float | None, on_gap: str, on_fold: str
) -> float | None:
    if spec.form == "in":
        if created is None:
            raise NoCreated(f"in {spec.text!r} counts from the job's creation, which is unknown")
        return created + spec.after_s
    a = spec.at
    assert a is not None
    if a.instant is not None:
        return a.instant
    assert a.local is not None
    return resolve_local(a.local, _need_zone(spec, zone), on_gap, on_fold)


def instant_of(
    spec: Spec,
    *,
    zone: tzinfo | None = None,
    created: float | None = None,
    on_gap: str = "shift",
    on_fold: str = "first",
) -> float | None:
    """The one instant of a one-shot spec (`at`, `in`); None for a recurrence or a skipped gap."""
    if not spec.one_shot:
        return None
    return _one_shot_instant(spec, zone, created, on_gap, on_fold)


def _elapsed_anchor(
    spec: Spec, zone: tzinfo | None, created: float | None, on_gap: str, on_fold: str
) -> float:
    if spec.anchor is not None:
        if spec.anchor.instant is not None:
            return spec.anchor.instant
        assert spec.anchor.local is not None
        got = resolve_local(spec.anchor.local, _need_zone(spec, zone), on_gap, on_fold)
        if got is None:
            raise NoZone(f"the anchor {spec.anchor.local} falls in a DST gap and on_gap=skip")
        return got
    if created is None:
        raise NoCreated(f"every {spec.text!r} counts from the job's creation, which is unknown")
    return created


def next_after(
    spec: Spec,
    instant: float,
    *,
    zone: tzinfo | None = None,
    created: float | None = None,
    on_gap: str = "shift",
    on_fold: str = "first",
) -> float | None:
    """The first occurrence strictly after ``instant``, or None (a one-shot already past, or a rule that
    never matches within the search bound). ``zone`` is needed by every form but an absolute `at`,
    an `in`, and `every <N>m|h`."""
    if spec.one_shot:
        s = _one_shot_instant(spec, zone, created, on_gap, on_fold)
        return s if s is not None and s > instant else None
    if spec.step_s:
        a = _elapsed_anchor(spec, zone, created, on_gap, on_fold)
        if instant < a:
            return a
        return a + (math.floor((instant - a) / spec.step_s) + 1) * spec.step_s
    tz = _need_zone(spec, zone)
    rule, times = _rule_and_times(spec, tz, created, on_gap, on_fold)
    d = _local(instant, tz).date() - timedelta(days=1)  # a shifted instant may sit on the next day
    for _ in range(MAX_SEARCH_DAYS):
        d += timedelta(days=1)
        if day_ok(rule, d):
            later = [i for i in _day_instants(d, times, tz, on_gap, on_fold) if i > instant]
            if later:
                return later[0]
    return None


def prev_at_or_before(
    spec: Spec,
    instant: float,
    *,
    zone: tzinfo | None = None,
    created: float | None = None,
    on_gap: str = "shift",
    on_fold: str = "first",
) -> float | None:
    """The newest occurrence at or before ``instant``, or None."""
    if spec.one_shot:
        s = _one_shot_instant(spec, zone, created, on_gap, on_fold)
        return s if s is not None and s <= instant else None
    if spec.step_s:
        a = _elapsed_anchor(spec, zone, created, on_gap, on_fold)
        if instant < a:
            return None
        return a + math.floor((instant - a) / spec.step_s) * spec.step_s
    tz = _need_zone(spec, zone)
    rule, times = _rule_and_times(spec, tz, created, on_gap, on_fold)
    d = _local(instant, tz).date() + timedelta(days=1)
    for _ in range(MAX_SEARCH_DAYS):
        d -= timedelta(days=1)
        if rule.step_days and rule.start is not None and d < rule.start:
            return None
        if day_ok(rule, d):
            earlier = [i for i in _day_instants(d, times, tz, on_gap, on_fold) if i <= instant]
            if earlier:
                return earlier[-1]
    return None


def preview(
    spec: Spec,
    n: int,
    *,
    after: float,
    zone: tzinfo | None = None,
    created: float | None = None,
    on_gap: str = "shift",
    on_fold: str = "first",
) -> list[float]:
    """The next ``n`` (at most 50) occurrences after ``after``, in order."""
    out: list[float] = []
    at = after
    for _ in range(max(0, min(n, 50))):
        nxt = next_after(spec, at, zone=zone, created=created, on_gap=on_gap, on_fold=on_fold)
        if nxt is None:
            break
        out.append(nxt)
        at = nxt
    return out


def local_text(instant: float, tz: tzinfo) -> str:
    """An instant as local wall time with its UTC offset, for the echo of a fire time."""
    return _local(instant, tz).isoformat(timespec="minutes")


def utc_text(instant: float) -> str:
    return datetime.fromtimestamp(instant, UTC).strftime("%Y-%m-%dT%H:%MZ")
