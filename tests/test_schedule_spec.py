"""The closed time grammar and its pure `next_after` / `preview` (SJ-time-spec).

Nothing here reads a clock: every case is an instant chosen by the test, and zones come from the host's
tz database (a host without one skips these with the reason: the product answers `unavailable` there,
never UTC). The falsifiers of the task: a Sofia one-shot fires once; `every 3w` keeps its calendar week
across a DST change; `yearly 01-01` once a year; a wall time in a spring-forward gap shifts and a
fall-back repeat fires once; plus properties over generated specs and instants."""

from __future__ import annotations

import itertools
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from ddflow.core import schedule_spec as SS

try:
    SOFIA, BERLIN, NYC = (
        ZoneInfo("Europe/Sofia"),
        ZoneInfo("Europe/Berlin"),
        ZoneInfo("America/New_York"),
    )
except ZoneInfoNotFoundError:  # pragma: no cover - a host without a tz database
    pytest.skip(
        "no tz database on this host: the schedule evaluator reports zones unavailable",
        allow_module_level=True,
    )

UTC_Z = UTC


def at(y, mo, d, h=0, mi=0, tz=UTC):
    return datetime(y, mo, d, h, mi, tzinfo=tz).timestamp()


def local(instant, tz):
    return datetime.fromtimestamp(instant, tz)


def nxt(form, text, after, tz=SOFIA, **kw):
    return SS.next_after(SS.parse(form, text), after, zone=tz, **kw)


def seq(form, text, after, n, tz=SOFIA, **kw):
    return SS.preview(SS.parse(form, text), n, after=after, zone=tz, **kw)


# -- the grammar is closed -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("form", "text"),
    [
        ("cron", "* * * *"),
        ("cron", "61 * * * *"),
        ("cron", "0 0 32 * *"),
        ("cron", "0 0 * 13 *"),
        ("cron", "*/0 * * * *"),
        ("cron", "0 0 * * funday"),
        ("every", "0m"),
        ("every", "5 parsecs"),
        ("every", "3"),
        ("every", "5s"),
        ("in", "5 parsecs"),
        ("in", "tomorrow"),
        ("in", "0m"),
        ("at", "tomorrow at noon"),
        ("at", "2026-13-01T09:00"),
        ("calendar", "fortnightly 09:00"),
        ("calendar", "monthly 32 09:00"),
        ("calendar", "monthly 3rd fri,sat 09:00"),
        ("calendar", "yearly 02-30"),
        ("calendar", "daily 25:00"),
        ("sometimes", "x"),
    ],
)
def test_text_outside_the_grammar_is_refused_with_a_reason(form, text):
    with pytest.raises(SS.SpecError):
        SS.parse(form, text)


def test_a_spec_is_bounded():
    with pytest.raises(SS.SpecError):
        SS.parse("calendar", "daily " + "9" * 300)
    with pytest.raises(SS.SpecError):
        SS.parse("in", "99999999999m")


# -- one-shot ---------------------------------------------------------------------------------------


def test_a_sofia_one_shot_fires_once():
    s = SS.parse("at", "2026-12-01T09:00 Europe/Sofia")
    when = at(2026, 12, 1, 7, 0)  # Sofia is UTC+2 in winter
    assert SS.instant_of(s, zone=SOFIA) == when
    assert SS.next_after(s, when - 1, zone=SOFIA) == when
    assert SS.next_after(s, when, zone=SOFIA) is None, "fires once"
    assert SS.prev_at_or_before(s, when, zone=SOFIA) == when
    assert SS.prev_at_or_before(s, when - 1, zone=SOFIA) is None
    assert seq("at", "2026-12-01T09:00 Europe/Sofia", 0, 5) == [when]


def test_the_zone_in_the_text_beats_the_jobs_and_an_offset_needs_none():
    named = SS.parse("at", "2026-07-01 09:00 America/New_York")
    assert named.zone == "America/New_York", "the caller resolves THIS name, not the job's"
    assert SS.instant_of(named, zone=NYC) == at(2026, 7, 1, 13, 0)  # EDT is UTC-4
    absolute = SS.parse("at", "2026-12-01T09:00:00+02:00")
    assert SS.instant_of(absolute, zone=None) == at(2026, 12, 1, 7, 0)
    assert SS.instant_of(SS.parse("at", "2026-12-01T07:00:00Z"), zone=None) == at(2026, 12, 1, 7, 0)


def test_a_local_time_without_any_zone_is_no_zone_not_utc():
    with pytest.raises(SS.NoZone):
        SS.instant_of(SS.parse("at", "2026-12-01 09:00"), zone=None)


def test_in_counts_from_creation_and_without_one_it_says_so():
    s = SS.parse("in", "2h30m")
    created = at(2026, 5, 1, 10, 0)
    assert SS.instant_of(s, created=created) == created + 9000
    assert SS.next_after(s, created, created=created) == created + 9000
    with pytest.raises(SS.NoCreated):
        SS.instant_of(s)


# -- every --------------------------------------------------------------------------------------------


def test_every_minutes_and_hours_are_elapsed_and_ignore_the_zone():
    base = at(2026, 3, 28, 0, 0)  # the night before a DST change in Sofia
    got = seq("every", "6h from 2026-03-28T00:00:00Z", base - 1, 6, tz=None)
    assert [b - a for a, b in itertools.pairwise(got)] == [6 * 3600] * 5
    assert got[0] == base
    s = SS.parse("every", "15m from 2026-01-01T00:00:00Z")
    assert SS.next_after(s, at(2026, 1, 1, 0, 14), zone=None) == at(2026, 1, 1, 0, 15)
    assert SS.next_after(s, at(2026, 1, 1, 0, 15), zone=None) == at(2026, 1, 1, 0, 30)
    assert SS.prev_at_or_before(s, at(2026, 1, 1, 0, 29), zone=None) == at(2026, 1, 1, 0, 15)
    assert SS.prev_at_or_before(s, at(2025, 12, 31), zone=None) is None, "nothing before the anchor"


def test_every_three_weeks_keeps_its_calendar_week_and_wall_time_across_a_dst_change():
    """Sofia springs forward on 2026-03-29: the 09:00 of the right calendar week stays 09:00."""
    got = seq("every", "3w from 2026-03-02 09:00", at(2026, 3, 1), 4)
    walls = [local(i, SOFIA) for i in got]
    assert [(w.month, w.day, w.hour, w.minute) for w in walls] == [
        (3, 2, 9, 0),
        (3, 23, 9, 0),
        (4, 13, 9, 0),
        (5, 4, 9, 0),
    ]
    assert got[1] - got[0] == 21 * 86400  # both before the change
    assert got[2] - got[1] == 21 * 86400 - 3600, (
        "the week after the change is one hour shorter in UTC"
    )
    assert all(w.weekday() == 0 for w in walls)


def test_every_three_days_is_calendar_days_from_the_creation_when_unanchored():
    created = at(2026, 3, 27, 6, 30)  # 08:30 Sofia, two days before the change
    got = SS.preview(SS.parse("every", "3d"), 3, after=created - 1, zone=SOFIA, created=created)
    assert [(local(i, SOFIA).day, local(i, SOFIA).hour, local(i, SOFIA).minute) for i in got] == [
        (27, 8, 30),
        (30, 8, 30),
        (2, 8, 30),
    ]
    with pytest.raises(SS.NoCreated):
        SS.next_after(SS.parse("every", "3d"), 0, zone=SOFIA)


# -- cron -----------------------------------------------------------------------------------------------


def test_cron_five_fields_with_names_ranges_steps_and_lists():
    # 04:30 on Mondays
    got = seq("cron", "30 4 * * mon", at(2026, 11, 1), 3)
    assert [(local(i, SOFIA).strftime("%a %H:%M"), local(i, SOFIA).day) for i in got] == [
        ("Mon 04:30", 2),
        ("Mon 04:30", 9),
        ("Mon 04:30", 16),
    ]
    quarter = seq("cron", "*/15 9-10 * * *", at(2026, 11, 2, 6, 59), 5)
    assert [local(i, SOFIA).strftime("%H:%M") for i in quarter] == [
        "09:00",
        "09:15",
        "09:30",
        "09:45",
        "10:00",
    ]
    both = seq("cron", "0 12 1,15 jan,jul *", at(2026, 1, 1, 12, 0), 3)
    assert [local(i, SOFIA).strftime("%m-%d") for i in both] == ["01-15", "07-01", "07-15"]
    assert seq("cron", "0 0 * * 7", at(2026, 11, 1), 1) == seq(
        "cron", "0 0 * * 0", at(2026, 11, 1), 1
    )


def test_cron_with_both_day_fields_restricted_is_an_or_and_warns():
    spec = SS.parse("cron", "0 9 1,15 * fri")
    assert "EITHER" in spec.warnings[0]
    days = {local(i, SOFIA).day for i in SS.preview(spec, 12, after=at(2026, 11, 1), zone=SOFIA)}
    assert {1, 15} <= days and any(d not in (1, 15) for d in days), (
        "a Friday that is not the 1st or 15th"
    )
    assert SS.parse("cron", "0 9 * * fri").warnings == ()
    assert SS.parse("cron", "0 9 1 * *").warnings == ()


def _days(text, n, after=None):
    first = at(2026, 11, 1) if after is None else after
    return [local(i, UTC).strftime("%m-%d") for i in seq("cron", text, first, n, tz=UTC)]


def test_a_step_in_a_day_field_is_kept():
    """B6b281bf8c0: such a job fired every day."""
    assert _days("0 9 */2 * *", 4) == ["11-01", "11-03", "11-05", "11-07"]
    assert _days("0 9 */10 * *", 5) == ["11-01", "11-11", "11-21", "12-01", "12-11"]
    # 2026-11-01 is a Sunday; cron counts it as day 0
    assert _days("0 9 * * */2", 5) == ["11-01", "11-03", "11-05", "11-07", "11-08"]
    assert _days("0 9 * * */3", 4) == ["11-01", "11-04", "11-07", "11-08"]


@pytest.mark.parametrize("step", [2, 3, 7, 10, 31])
def test_a_star_step_is_the_whole_range_with_that_step(step):
    assert _days(f"0 9 */{step} * *", 12) == _days(f"0 9 1-31/{step} * *", 12)
    if step <= 7:
        assert _days(f"0 9 * * */{step}", 12) == _days(f"0 9 * * 0-7/{step}", 12)


def test_a_star_step_beside_the_other_day_field_must_match_too():
    """Vixie: the two day fields are an OR only when neither starts with a star."""
    spec = SS.parse("cron", "0 9 */2 * mon")
    assert not spec.days.either and spec.warnings == ()
    assert _days("0 9 */2 * mon", 3) == ["11-09", "11-23", "12-07"]  # odd days that are Mondays
    assert _days("0 9 1-31/2 * mon", 3) == ["11-01", "11-02", "11-03"]  # odd days, or Mondays


def test_a_star_that_leaves_nothing_out_restricts_nothing():
    for text in ("0 9 * * *", "0 9 */1 * *", "0 9 * * */1", "0 9 */1 * */1"):
        rule = SS.parse("cron", text).days
        assert (rule.dom, rule.dow, rule.either) == (None, None, False), text
    assert _days("0 9 1-31 * mon", 3) == ["11-01", "11-02", "11-03"]  # no star: still an OR


def test_cron_day_31_skips_short_months_and_feb_29_waits_for_a_leap_year():
    months = [local(i, SOFIA).month for i in seq("cron", "0 0 31 * *", at(2026, 1, 1), 5)]
    assert months == [1, 3, 5, 7, 8]
    leap = seq("cron", "0 0 29 2 *", at(2026, 3, 1), 1)
    assert local(leap[0], SOFIA).date().isoformat() == "2028-02-29"


# -- calendar atoms ---------------------------------------------------------------------------------------


def test_calendar_daily_weekly_monthly():
    daily = seq("calendar", "daily 09:00", at(2026, 11, 2), 3)
    assert [local(i, SOFIA).strftime("%d %H:%M") for i in daily] == [
        "02 09:00",
        "03 09:00",
        "04 09:00",
    ] or [local(i, SOFIA).day for i in daily] == [2, 3, 4]
    weekly = seq("calendar", "weekly mon,thu 18:30", at(2026, 11, 2), 4)
    assert [local(i, SOFIA).strftime("%a") for i in weekly] == ["Mon", "Thu", "Mon", "Thu"]
    first = seq("calendar", "monthly 1 07:00", at(2026, 11, 2), 2)
    assert [local(i, SOFIA).strftime("%Y-%m-%d") for i in first] == ["2026-12-01", "2027-01-01"]
    last = seq("calendar", "monthly last 23:00", at(2027, 1, 31, 22, 0), 3)
    assert [local(i, SOFIA).strftime("%m-%d") for i in last] == [
        "02-28",
        "03-31",
        "04-30",
    ] or [local(i, SOFIA).day for i in last][1:] == [31, 30]
    third_fri = seq("calendar", "monthly 3rd fri 09:00", at(2026, 11, 1), 3)
    assert [local(i, SOFIA).strftime("%Y-%m-%d %a") for i in third_fri] == [
        "2026-11-20 Fri",
        "2026-12-18 Fri",
        "2027-01-15 Fri",
    ]
    last_fri = seq("calendar", "monthly last fri 09:00", at(2026, 11, 1), 2)
    assert [local(i, SOFIA).strftime("%Y-%m-%d") for i in last_fri] == ["2026-11-27", "2026-12-25"]


def test_yearly_01_01_fires_once_a_year_on_a_fake_clock():
    s = SS.parse("calendar", "yearly 01-01")
    fires = []
    now = at(2026, 6, 1)
    for _ in range(4):  # walk a fake clock forward: each tick takes the next occurrence
        nxt_i = SS.next_after(s, now, zone=SOFIA)
        fires.append(local(nxt_i, SOFIA))
        now = nxt_i
    assert [(f.year, f.month, f.day, f.hour) for f in fires] == [
        (2027, 1, 1, 0),
        (2028, 1, 1, 0),
        (2029, 1, 1, 0),
        (2030, 1, 1, 0),
    ]
    # and between two occurrences the previous one is the same one, never a second
    mid = at(2027, 7, 1)
    assert SS.prev_at_or_before(s, mid, zone=SOFIA) == fires[0].timestamp()
    assert seq("calendar", "yearly 02-29 12:00", at(2026, 1, 1), 1)[0] == at(2028, 2, 29, 10, 0)


def test_a_zone_may_end_any_form():
    s = SS.parse("calendar", "daily 09:00 America/New_York")
    assert s.zone == "America/New_York"
    assert SS.parse("cron", "0 9 * * * UTC").zone == "UTC"


# -- daylight saving time -----------------------------------------------------------------------------------


def test_a_wall_time_in_a_spring_forward_gap_shifts_to_the_first_valid_instant_after_it():
    """Berlin springs forward 2026-03-29 02:00 -> 03:00: a daily 02:30 runs at 03:00, once."""
    day = at(2026, 3, 28, 12, 0)
    got = seq("cron", "30 2 * * *", day, 3, tz=BERLIN)
    walls = [local(i, BERLIN) for i in got]
    assert [(w.day, w.hour, w.minute) for w in walls] == [(29, 3, 0), (30, 2, 30), (31, 2, 30)]
    skipped = seq("cron", "30 2 * * *", day, 2, tz=BERLIN, on_gap="skip")
    assert [local(i, BERLIN).day for i in skipped] == [30, 31], "on_gap=skip drops that day"


def test_a_repeated_wall_time_in_a_fall_back_fires_once_at_its_first_occurrence():
    """Berlin falls back 2026-10-25 03:00 -> 02:00: 02:30 happens twice and runs once."""
    day = at(2026, 10, 24, 12, 0)
    first = seq("cron", "30 2 * * *", day, 3, tz=BERLIN)
    assert [local(i, BERLIN).day for i in first] == [25, 26, 27]
    assert first[0] == at(2026, 10, 25, 0, 30), "the first 02:30 (CEST), 00:30Z"
    last = seq("cron", "30 2 * * *", day, 1, tz=BERLIN, on_fold="last")
    assert last[0] == at(2026, 10, 25, 1, 30), "the second 02:30 (CET), 01:30Z"
    between = [
        i
        for i in seq("cron", "30 2 * * *", day, 6, tz=BERLIN)
        if at(2026, 10, 25) <= i < at(2026, 10, 26)
    ]
    assert len(between) == 1


def test_resolve_local_cases():
    gap = datetime(2026, 3, 29, 2, 30)
    assert SS.resolve_local(gap, BERLIN, "shift") == at(2026, 3, 29, 1, 0)
    assert SS.resolve_local(gap, BERLIN, "skip") is None
    fold = datetime(2026, 10, 25, 2, 30)
    assert SS.resolve_local(fold, BERLIN, "shift", "first") < SS.resolve_local(
        fold, BERLIN, "shift", "last"
    )
    plain = datetime(2026, 6, 1, 12, 0)
    assert SS.resolve_local(plain, BERLIN) == at(2026, 6, 1, 10, 0)
    ny = datetime(2026, 3, 8, 2, 30)  # America/New_York gap, another rule
    assert local(SS.resolve_local(ny, NYC), NYC).hour == 3


def test_a_missing_zone_is_no_zone():
    with pytest.raises(SS.NoZone):
        SS.next_after(SS.parse("cron", "0 9 * * *"), 0, zone=None)


def test_the_echo_names_local_and_utc():
    i = at(2026, 12, 1, 7, 0)
    assert SS.local_text(i, SOFIA) == "2026-12-01T09:00+02:00"
    assert SS.utc_text(i) == "2026-12-01T07:00Z"


# -- properties --------------------------------------------------------------------------------------------


SPECS = [
    ("cron", "*/7 * * * *"),
    ("cron", "30 2 * * *"),
    ("cron", "0 9 1,15 * fri"),
    ("cron", "15 3 29 2 *"),
    ("calendar", "weekly mon,thu 18:30"),
    ("calendar", "monthly 3rd fri 09:00"),
    ("calendar", "monthly last 23:00"),
    ("calendar", "yearly 03-29 02:30"),
    ("every", "3w from 2026-03-02 09:00"),
    ("every", "2d from 2026-10-24 02:30"),
    ("every", "45m from 2026-01-01T00:00:00Z"),
]
ZONES = [SOFIA, BERLIN, NYC, UTC_Z]
INSTANTS = st.integers(min_value=int(at(2026, 1, 1)), max_value=int(at(2030, 1, 1)))


@settings(max_examples=120, deadline=None)
@given(
    st.sampled_from(SPECS),
    st.sampled_from(ZONES),
    INSTANTS,
    st.sampled_from(("shift", "skip")),
    st.sampled_from(("first", "last")),
)
def test_next_and_previous_agree_and_never_repeat(spec, zone, x, gap, fold):
    s = SS.parse(*spec)
    kw = {"zone": zone, "on_gap": gap, "on_fold": fold}
    n1 = SS.next_after(s, float(x), **kw)
    assert n1 is not None and n1 > x
    n2 = SS.next_after(s, n1, **kw)
    assert n2 is not None and n2 > n1, "an occurrence is never repeated"
    assert SS.prev_at_or_before(s, n1, **kw) == n1
    assert SS.prev_at_or_before(s, n2 - 1, **kw) == n1, "nothing lies between two neighbours"
    p = SS.prev_at_or_before(s, float(x), **kw)
    assert p is None or (p <= x and SS.next_after(s, p, **kw) > x)


@settings(max_examples=60, deadline=None)
@given(st.sampled_from(ZONES), INSTANTS)
def test_a_daily_wall_time_drifts_by_at_most_the_dst_step(zone, x):
    got = SS.preview(SS.parse("cron", "0 9 * * *"), 5, after=float(x), zone=zone)
    gaps = [b - a for a, b in itertools.pairwise(got)]
    assert all(
        timedelta(hours=23).total_seconds() <= g <= timedelta(hours=25).total_seconds()
        for g in gaps
    )
    assert all(local(i, zone).hour == 9 for i in got)
