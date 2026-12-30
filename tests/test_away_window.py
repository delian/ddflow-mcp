"""AWY-window: one answer of the operator opens a window with an explicit start and end, which arms
exactly the standing rules it names. Times: `services/away/times`. Forgery: test_away_adversarial."""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from approvals_policy_support import _a_person_fixture  # noqa: F401
from away_support import (
    GONE_LEASE,
    SOFIA,
    answer_open,
    away_cfg,
    claim_canon,
    item_with_a_vanished_holder,
    opened,
    state_of,
)

from ddflow.config import Config
from ddflow.core import clock
from ddflow.infra.log import EventLog
from ddflow.services.approvals import consume as C
from ddflow.services.approvals import policy as PO
from ddflow.services.away import plan as PL
from ddflow.services.away import times as TM
from ddflow.services.away import window as AW

T0 = datetime(2026, 12, 30, 20, 0, tzinfo=UTC)  # 22:00 in Sofia


@pytest.fixture
def at(monkeypatch):
    now = [T0]
    monkeypatch.setattr(clock, "now_utc", lambda: now[0])
    return now


@pytest.fixture
def proj(repo):
    return item_with_a_vanished_holder(repo)


def _fires(repo, cfg, canon=None) -> bool:
    return C.operator_gate(EventLog(repo, "bot"), cfg, canon or claim_canon(), reason="r").ok


def test_window_survives_a_silent_day_and_ends_on_time(proj, at):
    """The falsifier: a window with no use for 25 h still approves, and nothing does at its end."""
    cfg = away_cfg(max_hours=30, max_uses=9)
    opened(proj, cfg, at, hours=26)
    at[0] = T0 + timedelta(hours=25)
    assert _fires(proj, cfg)
    at[0] = T0 + timedelta(hours=26, seconds=-1)
    assert _fires(proj, cfg)
    at[0] = T0 + timedelta(hours=26)
    assert not _fires(proj, cfg), "the end is not part of the window"
    at[0] = T0 + timedelta(hours=26, seconds=1)
    assert not _fires(proj, cfg)


def test_nothing_is_armed_before_a_start_in_the_future(proj, at):
    cfg = away_cfg(max_uses=9)
    opened(proj, cfg, at, start="23:00", until="07:30")
    assert not _fires(proj, cfg)
    at[0] = T0 + timedelta(minutes=59, seconds=59)
    assert not _fires(proj, cfg)
    at[0] = T0 + timedelta(hours=1)
    assert _fires(proj, cfg)


def test_it_ships_off_and_the_switch_turns_an_open_window_off(proj, at):
    assert Config().away.enabled is False
    cfg = away_cfg()
    opened(proj, cfg, at, hours=8)
    assert AW.active(state_of(proj), cfg, at[0].timestamp())
    cfg.away.enabled = False
    assert not _fires(proj, cfg)


def test_it_arms_only_the_rules_it_names(proj, at):
    cfg = away_cfg(conservative=["pins_regenerate"])
    opened(proj, cfg, at, hours=8)
    assert not _fires(proj, cfg)
    assert cfg.approvals.policy == ["skip_exhausted_rounds_triaged"]  # the settings are untouched


def test_the_cap_is_the_one_the_operator_read(proj, at):
    cfg = away_cfg(max_uses=1)
    opened(proj, cfg, at, hours=8)
    cfg.away.max_uses = 50  # raised afterwards: the open window keeps its own
    assert _fires(proj, cfg)
    assert not _fires(proj, cfg)


def test_ending_it_disarms_at_once_and_nothing_older_comes_back(proj, at):
    cfg = away_cfg(max_uses=9)
    opened(proj, cfg, at, hours=20)
    at[0] += timedelta(minutes=1)
    opened(proj, cfg, at, hours=8)
    assert _fires(proj, cfg)
    at[0] += timedelta(minutes=1)
    AW.close(EventLog(proj, "bot"), why="back early")
    assert not _fires(proj, cfg)
    assert AW.current(state_of(proj), cfg) is None


def test_the_newest_answer_replaces_the_window_before_it(proj, at):
    cfg = away_cfg(max_uses=9)
    opened(proj, cfg, at, hours=20)
    at[0] += timedelta(minutes=1)
    opened(proj, cfg, at, hours=1)
    at[0] += timedelta(hours=2)
    assert not _fires(proj, cfg), "the longer, earlier window does not take over again"


# --- what is never armed ---------------------------------------------------------------------------


@pytest.mark.parametrize("profile", PL.PROFILES)
def test_no_profile_arms_a_skip_of_a_failed_review_or_a_high_risk_act(profile):
    rules = PL.rules_of(away_cfg(), profile)
    assert rules
    for rule in rules:
        assert AW.armable(rule)
    assert "gate.skip.failed_review" not in AW.ARMABLE.values()
    for rule, verb in AW.ARMABLE.items():
        assert PO.RULES[rule].verb == verb
        site = PO.sites.BY_VERB[verb]
        assert (site.tier, site.min_level) == (PO.sites.T2, PO.sites.L1), verb


def test_a_rule_written_later_is_not_armed_by_its_command_alone(monkeypatch):
    late = PO.Rule("late", "claim.force", "x", lambda it, target, cfg: True)
    monkeypatch.setitem(PO.RULES, "late", late)
    with pytest.raises(PL.PlanError, match="late"):
        PL.rules_of(away_cfg(standard=["late"]), "standard")
    moved = PO.Rule("claim_unavailable", "gate.skip.failed_review", "x", late.when)
    monkeypatch.setitem(PO.RULES, "claim_unavailable", moved)
    assert not AW.armable("claim_unavailable")


@pytest.mark.parametrize(
    "rule", ["skip_after_unavailable", "skip_exhausted_rounds_triaged", "pins_snapshot", "nope"]
)
def test_a_profile_that_names_a_skip_rule_is_refused(rule):
    cfg = away_cfg(conservative=["claim_unavailable", rule])
    with pytest.raises(PL.PlanError, match=rule):
        PL.rules_of(cfg, "conservative")


def test_a_failed_unit_test_gate_is_never_completed_over(proj, at):
    from approvals_policy_support import _record

    from ddflow.services.approvals.canon import Canon

    cfg = away_cfg(max_uses=9)
    opened(proj, cfg, at, hours=8, profile="standard")
    canon = Canon(verb="complete.force", agent="bot", item="T1", target="unit_tests", state="s")
    assert _record(proj, "unit_tests", "unavailable", "no runner") == 0
    assert _fires(proj, cfg, canon)
    assert _record(proj, "unit_tests", "failed", "red") == 0
    assert not _fires(proj, cfg, canon)


# --- times -----------------------------------------------------------------------------------------


def _local(text: str) -> float:
    return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo(SOFIA)).timestamp()


def test_clock_times_are_the_operators_and_the_question_says_so(at):
    p = PL.build(away_cfg(), now=at[0].timestamp(), start="23:15", until="07:30")
    assert clock.epoch(p["start"]) == _local("2026-12-30T23:15")
    assert clock.epoch(p["end"]) == _local("2026-12-31T07:30")
    text = AW.question_text(p)
    assert "2026-12-30 23:15" in text and "2026-12-31 07:30" in text and SOFIA in text


def test_a_window_over_the_limit_is_refused_and_the_limit_has_a_ceiling(at):
    now = at[0].timestamp()
    assert Config().away.max_hours == 72  # the operator, Q7bbd6dce2d
    PL.build(away_cfg(), now=now, hours=72)
    with pytest.raises(PL.PlanError, match="max_hours"):
        PL.build(away_cfg(max_hours=24), now=now, hours=24.5)
    cfg = away_cfg()
    cfg.away.max_hours = 1000  # past every check: the ceiling still holds
    with pytest.raises(PL.PlanError, match="72"):
        PL.build(cfg, now=now, hours=73)


@pytest.mark.parametrize(
    "bad",
    [
        {}, {"until": "25:00"}, {"until": "7h"}, {"hours": 0}, {"hours": -1},
        {"until": "07:30", "hours": 3}, {"hours": 8, "days": "mon"}, {"until": "07:30", "days": "xyz"},
        {"until": "07:30", "profile": "reckless"}, {"hours": float("nan")}, {"hours": float("inf")},
    ],
)  # fmt: skip
def test_a_plan_that_says_no_clear_time_is_refused(at, bad):
    with pytest.raises(PL.PlanError):
        PL.build(away_cfg(), now=at[0].timestamp(), **bad)


def test_a_zone_nobody_can_name_is_refused_not_guessed(at):
    with pytest.raises(PL.PlanError, match="timezone"):
        PL.build(away_cfg(timezone="Mars/Olympus"), now=at[0].timestamp(), hours=8)


SPRING, AUTUMN = "2026-03-29", "2026-10-25"  # Sofia: 03:00 -> 04:00, and 04:00 -> 03:00


@pytest.mark.parametrize(
    ("day", "start_utc", "end_utc"),
    [
        # 03:30 does not exist: a start waits for the later reading, an end takes the earlier
        (SPRING, "2026-03-29T01:30", "2026-03-29T00:30"),
        # 03:30 comes twice: a start takes the second, an end the first
        (AUTUMN, "2026-10-25T01:30", "2026-10-25T00:30"),
    ],
)
def test_a_clock_change_never_opens_early_or_ends_late(day, start_utc, end_utc):
    zone, date = ZoneInfo(SOFIA), datetime.fromisoformat(day).date()
    want = [datetime.fromisoformat(t).replace(tzinfo=UTC).timestamp() for t in (start_utc, end_utc)]
    assert TM.instant(date, (3, 30), zone, late=True) == want[0]
    assert TM.instant(date, (3, 30), zone, late=False) == want[1]


def test_a_night_across_a_clock_change_keeps_the_clock_times(at):
    at[0] = datetime(2026, 3, 27, 12, 0, tzinfo=UTC)
    p = PL.build(away_cfg(), now=at[0].timestamp(), start="22:00", until="07:30", days="sat,sun")
    first = AW.span(p, _local("2026-03-28T23:00"))
    assert first == (_local("2026-03-28T22:00"), _local("2026-03-29T07:30"))
    assert first[1] - first[0] == 8.5 * 3600
    second = AW.span(p, _local("2026-03-29T12:00"))
    assert second == (_local("2026-03-29T22:00"), _local("2026-03-30T07:30"))


# --- the nightly repeat ----------------------------------------------------------------------------


def test_one_answer_opens_every_named_night_until_the_last_day(proj, at):
    cfg = away_cfg(max_uses=99)
    opened(proj, cfg, at, start="22:30", until="07:30", days="wed,thu")
    assert not _fires(proj, cfg)
    for when, on in (
        ("2026-12-30T22:30", True), ("2026-12-31T07:29", True), ("2026-12-31T07:30", False),
        ("2026-12-31T12:00", False), ("2026-12-31T23:00", True), ("2027-01-01T03:00", True),
        ("2027-01-01T23:00", False), ("2027-01-06T23:00", True), ("2027-01-28T23:00", True),
        ("2027-02-03T23:00", False),
    ):  # fmt: skip
        at[0] = datetime.fromtimestamp(_local(when), UTC)
        assert _fires(proj, cfg) is on, when


def test_the_repeat_has_a_last_day_and_the_question_names_it(at):
    assert Config().away.repeat_max_days == 30
    p = PL.build(away_cfg(), now=at[0].timestamp(), start="22:30", until="07:30", days="daily")
    assert p["repeat"]["last"] == "2027-01-29"
    text = AW.question_text(p)
    assert "every day" in text and "2027-01-29" in text


# --- the record ------------------------------------------------------------------------------------


def test_the_question_fits_and_says_what_is_allowed_and_how_to_end_it(at):
    cfg = away_cfg()
    p = PL.build(cfg, now=at[0].timestamp(), start="22:30", until="07:30", days="daily", profile="standard")  # fmt: skip
    text = AW.question_text(p)
    assert len(text) < cfg.lease.inbox_max_chars / 1.2
    for rule in p["rules"]:
        assert PO.RULES[rule].verb in text
    for must in ("ddflow away end", "never", "replaces", "installs", "pushes"):
        assert must in text, must


def test_the_record_names_the_answer_the_profile_and_the_end(proj, at):
    cfg = away_cfg()
    ask_id = opened(proj, cfg, at, hours=8)
    (ev,) = [e for e in EventLog(proj, "probe").read_all() if e.kind == "away.opened"]
    assert ev.data["ask"] == ask_id and ev.data["profile"] == "conservative"
    assert ev.data["via"] == "harness" and ev.data["level"] == 2 and ev.data["by"]
    assert clock.epoch(ev.data["end"]) == at[0].timestamp() + 8 * 3600
    assert ev.data["rules"]


def test_an_approval_it_gave_is_explained_by_it(proj, at):
    from ddflow.services.approvals import why as W

    cfg = away_cfg()
    opened(proj, cfg, at, hours=8)
    got = C.operator_gate(EventLog(proj, "bot"), cfg, claim_canon(), reason="r")
    told = W.explain(state_of(proj), cfg, got.ask_id)
    assert not told["anomaly"], told
    assert clock.epoch(told["evidence"]["window_expires"]) == at[0].timestamp() + 8 * 3600


def test_doctor_and_the_brief_name_the_window(proj, at):
    from ddflow.services.approvals import audit as AU

    cfg = away_cfg()
    opened(proj, cfg, at, start="23:00", until="07:30")
    now = at[0].timestamp()
    (line,) = AW.lines(state_of(proj), cfg, now)
    assert "2026-12-30 23:00" in line and SOFIA in line and "ddflow away end" in line
    assert line in AU.findings(state_of(proj), cfg, now=now)
    assert line in AU.expiring_brief(state_of(proj), cfg, now=now)


def test_the_holder_really_is_gone(proj):
    assert state_of(proj).items["T1"].lease.holder == GONE_LEASE["holder"]


@pytest.mark.parametrize(
    ("words", "same"),
    [
        ({"until": "07:30"}, True), ({"hours": 8}, True), ({"start": "23:00", "until": "07:30"}, True),
        ({"until": "07:30", "profile": "standard"}, None),
    ],
)  # fmt: skip
def test_the_same_window_is_asked_for_once(proj, at, words, same):
    """Minutes later, "until 07:30" is still the same wish, though it now starts later."""
    cfg, log = away_cfg(), EventLog(proj, "bot")
    first = AW.ask(log, cfg, PL.build(cfg, now=at[0].timestamp(), **words), now=at[0].timestamp())
    at[0] += timedelta(minutes=5)
    again = words if same else {"until": "07:30"}
    then = AW.ask(log, cfg, PL.build(cfg, now=at[0].timestamp(), **again), now=at[0].timestamp())
    assert (then.id == first.id) is bool(same)


def test_eight_hours_asked_for_later_is_another_window(proj, at):
    """The old question would open a window that is half over."""
    cfg, log = away_cfg(), EventLog(proj, "bot")
    first = AW.ask(log, cfg, PL.build(cfg, now=at[0].timestamp(), hours=8), now=at[0].timestamp())
    at[0] += timedelta(hours=2, minutes=30)
    then = AW.ask(log, cfg, PL.build(cfg, now=at[0].timestamp(), hours=8), now=at[0].timestamp())
    assert then.new and then.id != first.id


def test_a_question_whose_window_is_over_is_not_asked_again(proj, at):
    cfg, log = away_cfg(), EventLog(proj, "bot")
    first = AW.ask(log, cfg, PL.build(cfg, now=at[0].timestamp(), hours=0.1), now=at[0].timestamp())
    at[0] += timedelta(minutes=7)
    then = AW.ask(log, cfg, PL.build(cfg, now=at[0].timestamp(), hours=0.1), now=at[0].timestamp())
    assert then.new and then.id != first.id


def test_a_single_window_can_be_asked_for_whatever_the_settings_repeat(at):
    cfg = away_cfg(days=["daily"], start="22:00", until="07:30")
    now = at[0].timestamp()
    assert PL.build(cfg, now=now)["repeat"]["days"] == list(TM.DAYS)
    assert PL.build(cfg, now=now, days="once")["repeat"] is None
    with pytest.raises(PL.PlanError):
        PL.build(cfg, now=now, hours=8)  # which nights? it does not guess
    assert PL.build(cfg, now=now, hours=8, days="once")["repeat"] is None


@pytest.mark.parametrize("changes", [SPRING, AUTUMN])
def test_a_window_inside_the_hour_the_clocks_change_does_not_open_that_night(changes):
    zone, day = ZoneInfo(SOFIA), datetime.fromisoformat(changes).date()
    opens, ends = TM.night(day, (3, 0), (3, 30), zone)
    assert ends <= opens
    last = day + timedelta(days=5)
    found = TM.next_night(opens - 7200, (3, 0), (3, 30), list(TM.DAYS), last, zone, since=0.0)
    assert found == TM.night(day + timedelta(days=1), (3, 0), (3, 30), zone)


def test_an_unanswered_or_declined_question_opens_nothing(proj, at):
    cfg = away_cfg()
    log = EventLog(proj, "bot")
    p = PL.build(cfg, now=at[0].timestamp(), hours=8)
    ask = AW.ask(log, cfg, p, now=at[0].timestamp())
    with pytest.raises(AW.NotOpened):
        AW.open_with(log, cfg, ask.id)
    answer_open(proj, cfg, ask.id, choice=AW.KEEP_SHUT)
    with pytest.raises(AW.NotOpened):
        AW.open_with(log, cfg, ask.id)
    assert not _fires(proj, cfg)
