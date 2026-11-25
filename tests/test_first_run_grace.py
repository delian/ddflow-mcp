"""SJ-first-run-grace (D-first-run-spread-2026-11-24): a never-run built-in calendar pass makes its first
real run at first_known + a deterministic per-job offset spread over the FIRST interval, never later than
one interval; `ddflow cadence` and `schedule due` use one function and agree; a legacy log is unchanged."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.adapters.fakes.clock import FakeClock
from ddflow.config import Config
from ddflow.core import clock
from ddflow.core import firstrun as FR
from ddflow.core import jobdue as JD
from ddflow.core.model import State, fold
from ddflow.infra.log import EventLog
from ddflow.services import cadence as CAD
from ddflow.services import jobdue as JDS
from ddflow.services import schedule as SV

DAY = 86400.0
KNOWN = "2026-11-01T00:00:00.000000Z"
KNOWN_S = clock.epoch(KNOWN)
NAMES = [f"pass{i}" for i in range(10)]


# -- the pure rule --------------------------------------------------------------------------------


def test_ten_passes_first_known_together_get_ten_distinct_offsets_inside_one_interval():
    offsets = [FR.offset_s(n, KNOWN, 7 * DAY) for n in NAMES]
    assert len(set(offsets)) == 10
    assert all(0 <= o < 7 * DAY for o in offsets)
    assert (
        max(offsets) - min(offsets) > 3 * DAY
    )  # spread across the interval, not bunched at one end


def test_the_same_inputs_give_the_same_offsets_and_another_project_gives_others():
    again = [FR.offset_s(n, KNOWN, 7 * DAY) for n in NAMES]
    assert again == [FR.offset_s(n, KNOWN, 7 * DAY) for n in NAMES]
    other = [FR.offset_s(n, "2026-12-01T00:00:00.000000Z", 7 * DAY) for n in NAMES]
    assert other != again  # the project is part of the hash


def test_no_first_run_is_later_than_one_interval_after_first_known():
    for days in (1, 7, 14, 21, 90):
        for n in NAMES:
            at = FR.first_run_at(n, KNOWN, days * DAY)
            assert KNOWN_S <= at < KNOWN_S + days * DAY


def test_the_offset_scales_with_the_interval_and_is_a_pure_hash():
    frac = FR.offset_s("bug_hunt", KNOWN, 1.0)
    assert 0 <= frac < 1
    assert FR.offset_s("bug_hunt", KNOWN, 7 * DAY) == pytest.approx(frac * 7 * DAY)


@pytest.mark.parametrize("known", ["", "garbage", "0"])
def test_a_legacy_log_with_no_first_known_has_no_grace(known):
    assert FR.first_run_at("bug_hunt", known, 7 * DAY) is None
    assert FR.first_run_at("bug_hunt", KNOWN, 0) is None


def test_core_jobdue_waits_for_the_first_run_then_is_due():
    job = JD.JobSpec(id="bug_hunt", cadence={"every_days": 7})
    at = FR.first_run_at("bug_hunt", KNOWN, 7 * DAY)
    early = JD.evaluate(job, JD.Facts(now=at - 60, first_runs={"bug_hunt": at}))
    assert early.state == "not-due" and early.next_at == at and not early.due
    due = JD.evaluate(job, JD.Facts(now=at, first_runs={"bug_hunt": at}))
    assert due.due
    none = JD.evaluate(job, JD.Facts(now=at - 60))  # no entry: no grace, due when never run
    assert none.due


# -- the fold: first_known ------------------------------------------------------------------------


def test_first_known_is_the_earliest_event_whatever_the_order_the_shards_are_read(tmp_path):
    repo = tmp_path / "p"
    repo.mkdir()
    import subprocess

    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    EventLog(repo, "a").append("phase.added", "P1", {"title": "p"})
    EventLog(repo, "b").append("phase.added", "P2", {"title": "p"})
    events = EventLog(repo, "r").read_all()
    first = min(e.ts for e in events)
    assert fold(events, strict=False).first_event_at == first
    assert fold(list(reversed(events)), strict=False).first_event_at == first
    assert State().first_event_at == ""  # an empty log has none


# -- cadence and schedule due agree ---------------------------------------------------------------


@pytest.fixture
def project(repo: Path):
    assert run_cli(repo, "init")[0] == 0
    specs = [f"{n}={7 + (i % 3) * 7}" for i, n in enumerate(NAMES)]
    run_cli(repo, "config", "--set", "cadence.every_days", str(specs).replace("'", '"'))
    EventLog(repo, "seed").append("phase.added", "P1", {"title": "p"})
    return repo


def _views(repo: Path, now: float, first_known: str = KNOWN):
    cfg = Config.load(repo)
    st = fold(EventLog(repo, "r").read_all(), strict=False)
    st.first_event_at = first_known
    cal = SV.calendar(cfg)
    cadence_due = {r["cadence"] for r in SV.calendar_due(st, cal, now)}
    defs = SV.definitions(repo, cfg, st)
    jobs_due = {v.job for v in JDS.evaluate(cfg, st, defs, now) if v.due and v.job in cal}
    return cal, cadence_due, jobs_due, st


def test_cadence_and_schedule_due_agree_at_every_moment_of_the_first_interval(project):
    cal = SV.calendar(Config.load(project))
    horizon = max(cal.values()) + 1
    for step in range(0, int(horizon * 24) + 1, 7):  # every seven hours, past the longest interval
        now = KNOWN_S + step * 3600
        _cal, cadence_due, jobs_due, _st = _views(project, now)
        assert cadence_due == jobs_due, (step, cadence_due ^ jobs_due)


def test_a_fresh_project_gets_its_passes_one_at_a_time_none_at_once_none_skipped(project):
    cal = SV.calendar(Config.load(project))
    first = {n: FR.first_run_at(n, KNOWN, d * DAY) for n, d in cal.items()}
    assert len(set(first.values())) == len(cal)  # ten distinct instants
    assert _views(project, KNOWN_S)[1] == set()  # at first_known nothing is due
    seen: set[str] = set()
    for at in sorted(first.values()):
        now_due = _views(project, at)[1]
        assert len(now_due - seen) >= 1
        seen |= now_due
    assert seen == set(cal)  # by the end of the longest first interval every pass has had its turn


def test_none_waits_past_its_own_interval(project):
    cal, _c, _j, _s = _views(project, KNOWN_S)
    for name, days in cal.items():
        assert name in _views(project, KNOWN_S + days * DAY)[1]


def test_a_project_older_than_the_interval_is_due_exactly_as_before(project):
    old = "2026-01-01T00:00:00.000000Z"  # long before any interval ends
    now = clock.epoch("2026-11-24T00:00:00Z")
    cal, cadence_due, jobs_due, _st = _views(project, now, first_known=old)
    assert cadence_due == jobs_due == set(cal)


def test_a_log_with_no_first_event_is_due_as_before(project):
    now = KNOWN_S
    cal, cadence_due, jobs_due, _st = _views(project, now, first_known="")
    assert cadence_due == jobs_due == set(cal)


def test_a_pass_that_ran_is_judged_by_its_period_not_by_the_grace(project):
    cfg = Config.load(project)
    EventLog(project, "r").append("cadence.ran", "pass0", {"result": "", "evidence": {}})
    st = fold(EventLog(project, "r").read_all(), strict=False)
    st.first_event_at = KNOWN
    ran_at = clock.epoch(st.cadences["pass0"][-1]["at"], naive="local")
    cal = SV.calendar(cfg)
    assert "pass0" not in {r["cadence"] for r in SV.calendar_due(st, cal, ran_at + 1)}
    assert "pass0" in {r["cadence"] for r in SV.calendar_due(st, cal, ran_at + cal["pass0"] * DAY)}


# -- what a person sees ---------------------------------------------------------------------------


def test_the_waiting_rows_name_the_offsets_in_a_stable_order(project):
    cfg = Config.load(project)
    st = fold(EventLog(project, "r").read_all(), strict=False)
    st.first_event_at = KNOWN
    rows = SV.first_runs_waiting(st, SV.calendar(cfg), KNOWN_S)
    assert [r["cadence"] for r in rows] == sorted(
        r["cadence"] for r in rows
    )  # by name, never by instant
    assert len(rows) == 10
    for r in rows:
        assert r["offset_s"] == pytest.approx(clock.epoch(r["first_run_at"]) - KNOWN_S, abs=1)
        assert 0 <= r["offset_s"] < r["interval_s"]
    CTX = CAD.DueContext(project, cfg, st, SV.calendar(cfg), KNOWN_S)
    assert len(CAD.first_runs(CTX)) >= 10  # the roadmap review passes wait too
    assert {"roadmap_review", "roadmap_full_review"} <= {r["cadence"] for r in CAD.first_runs(CTX)}


def test_ddflow_cadence_says_who_waits_and_how_to_run_one_sooner(project):
    _code, out, _err = run_cli(project, "cadence")
    assert "WAITING: pass0" in out and "offset" in out and "ddflow cadence --ran pass0" in out
    assert "DUE: pass" not in out  # nothing is due at the first moment of a project


def test_running_one_immediately_is_recording_it_and_it_stops_waiting(project):
    assert run_cli(project, "cadence", "--ran", "pass3")[0] == 0
    _code, out, _err = run_cli(project, "cadence")
    assert "WAITING: pass3" not in out and "WAITING: pass4" in out


def test_the_clock_is_the_ports_when_no_now_is_given(project, monkeypatch):
    cfg = Config.load(project)
    st = fold(EventLog(project, "r").read_all(), strict=False)
    st.first_event_at = KNOWN
    cal = SV.calendar(cfg)
    monkeypatch.setattr(SV, "CLOCK", FakeClock(wall=KNOWN_S + 30 * DAY))
    assert {r["cadence"] for r in SV.calendar_due(st, cal)} == set(cal)
    monkeypatch.setattr(SV, "CLOCK", FakeClock(wall=KNOWN_S))
    assert SV.calendar_due(st, cal) == []


def test_the_pure_module_reads_no_clock():
    import inspect

    src = inspect.getsource(FR)
    for banned in ("time.time", "datetime.now", "import time", "import random", "random."):
        assert banned not in src


def test_the_waiting_order_does_not_depend_on_the_time_based_offsets(project):
    """B266db38d91: two projects whose first-known times swap the passes' offsets list them in the SAME
    order (by name), so a transcript of `ddflow cadence` cannot flap with the clock."""
    cfg = Config.load(project)
    cal = SV.calendar(cfg)
    a, b = "pass0", "pass1"
    swap = None
    for n in range(400):
        known = f"2026-11-{1 + n % 28:02d}T{n % 24:02d}:{n % 60:02d}:00.{n:06d}Z"
        gap = FR.first_run_at(a, known, cal[a] * DAY) - FR.first_run_at(b, known, cal[b] * DAY)
        if swap is None:
            swap = (known, gap > 0)
        elif (gap > 0) != swap[1]:
            first, second = swap[0], known
            break
    else:  # pragma: no cover - 400 hash draws always include both orders
        pytest.fail("no two first-known values swap the offsets")
    orders = []
    for known in (first, second):
        st = fold(EventLog(project, "r").read_all(), strict=False)
        st.first_event_at = known
        rows = SV.first_runs_waiting(st, cal, clock.epoch(known))
        orders.append([r["cadence"] for r in rows])
    assert orders[0] == orders[1] == sorted(cal)
