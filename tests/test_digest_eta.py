"""OD-digest: the estimate of a phase is a labelled range from two methods, never a guess and never zero."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from lanes_fixture import T0, Log
from metrics_fixture import NOW, H, frozen, twelve

from ddflow.services.digest import eta as ETA
from ddflow.services.digest.entry import make
from ddflow.services.metrics.facts import collect
from ddflow.services.metrics.forecast import forecast

DAY = 24 * H


def phase(log: Log, pid: str) -> None:
    log.add("phase.added", pid, "lead", T0 - 1000, title=f"phase {pid}", body="")


def task(log: Log, tid: str, pid: str, needs: str = "") -> None:
    globs, want = [f"{tid}.py"], [n for n in needs.split(",") if n]
    log.add(
        "task.added",
        tid,
        "lead",
        T0 - 1000,
        title=tid,
        body="",
        parent=pid,
        globs=globs,
        needs=want,
    )


def done(log: Log, tid: str, pid: str, at: float, hours: float = 1.0) -> None:
    task(log, tid, pid)
    log.claim("a1", tid, at, f"{tid}.py")
    log.complete("a1", tid, at + hours * H)


def queue(log: Log | None = None) -> Log:
    """Twelve finished tasks of no phase, and phase P with a chain of two and one task beside it."""
    log = twelve(log)
    phase(log, "P")
    for tid, needs in (("A", ""), ("B", "A"), ("C", "")):
        task(log, tid, "P", needs)
    return log


def guess(log: Log, pid: str = "P", now: float = NOW, knobs: dict | None = None, **kw):
    st, cfg, _ = frozen(log)
    for name, value in (knobs or {}).items():
        section, _, key = name.partition(".")
        setattr(getattr(cfg, section), key, value)
    return ETA.estimate(collect(log.events, st, now, cfg), st, cfg, now, pid, **kw)


def path_of(log: Log, pid: str = "P", now: float = NOW) -> dict:
    st, cfg, _ = frozen(log)
    return forecast(collect(log.events, st, now, cfg), st, cfg, now, pid)


# --- the range -------------------------------------------------------------------------------------


def test_the_range_runs_from_the_longest_chain_to_the_pace():
    log = queue()
    path, got = path_of(log), guess(log)
    # 12 finished in the 100 h (and 1000 s) since the project began: one phase moves, 3 tasks are left
    pace = 3 / (12 / (100 * H + 1000))
    assert got.available and got.remaining == 3
    assert got.low_s == path["low_s"] and got.pace_s == pytest.approx(pace)
    assert got.high_s == pytest.approx(max(path["high_s"], pace))


def test_the_high_end_is_never_below_the_chains_own_cautious_end():
    log = queue()
    for n in range(40):  # a very fast week: the pace alone would promise too much
        done(log, f"Q{n}", "", NOW - 2 * H - n, 0.01)
    path, got = path_of(log), guess(log)
    assert got.pace_s < path["high_s"] == got.high_s


def test_the_line_says_estimate_names_both_methods_and_what_is_ignored():
    said = ETA.line(guess(queue()))
    assert said.startswith("estimate ") and " to " in said
    assert "chain of 2" in said and "pace: " in said and "12 the project finished" in said
    assert "ignores rework" in said


def test_the_same_log_and_time_give_the_same_text():
    assert ETA.line(guess(queue())) == ETA.line(guess(queue()))


# --- the pace --------------------------------------------------------------------------------------


def test_a_phase_that_finished_enough_is_measured_by_its_own_pace():
    log = queue()
    for n in range(10):
        done(log, f"D{n}", "P", NOW - DAY - n * H)
    got = guess(log, knobs={"digest.eta_window": "2d"})
    assert "10 finished in 2d" in got.method and got.pace_s == pytest.approx(3 / (10 / (2 * DAY)))


def test_otherwise_it_gets_an_equal_share_of_what_the_project_finished():
    log = queue()
    phase(log, "OTHER")
    for n in range(9):
        done(log, f"D{n}", "OTHER", NOW - DAY - n * H)
    got = guess(log, knobs={"digest.eta_window": "2d"})
    assert "equal share of the 12" in got.method  # nine here, and T10 to T12
    assert got.pace_s == pytest.approx(3 / (12 / (2 * DAY) / 2))  # P and OTHER


def test_work_finished_before_the_window_does_not_count():
    got = guess(queue(), knobs={"digest.eta_window": "1h"})
    assert got.pace_s is None and got.available
    assert got.confidence == "low" and "0 finished in 1h, need 10" in got.doubt


def test_an_item_completed_without_a_claim_is_no_sign_of_pace():
    log = queue()
    for n in range(50):
        task(log, f"I{n}", "P")
        log.complete("a1", f"I{n}", NOW - H)
    assert guess(log).pace_s == pytest.approx(guess(queue()).pace_s)


# --- unavailable, and low confidence ---------------------------------------------------------------


def test_too_few_finished_items_is_unavailable_and_never_a_number():
    log = Log()
    phase(log, "P")
    task(log, "A", "P")
    got = guess(log)
    assert not got.available and got.low_s is None and got.high_s is None
    assert "estimate unavailable: not enough data" in ETA.line(got)


def test_a_dependency_cycle_is_unavailable_with_the_pace_said_as_one_method():
    log = queue()
    task(log, "X1", "P", "X2")
    task(log, "X2", "P", "X1")
    said = ETA.line(guess(log))
    assert said.startswith("estimate unavailable:") and "cycle" in said
    assert "at the present pace alone about" in said


def test_a_phase_with_nothing_left_says_so_and_is_not_unavailable():
    log = twelve()
    phase(log, "P")
    done(log, "A", "P", T0)
    assert ETA.line(guess(log)) == "nothing left to do"


@pytest.mark.parametrize(("times", "confidence"), [(1.0, "low"), (1000.0, "normal")])
def test_methods_that_disagree_by_more_than_the_setting_give_low_confidence(times, confidence):
    got = guess(queue(), knobs={"digest.eta_disagree": times})
    assert got.confidence == confidence
    assert ("the methods disagree" in ETA.line(got)) is (confidence == "low")


# --- what it is conditional on ---------------------------------------------------------------------


def _entry(blocks: str):
    st, cfg, now = frozen(queue())
    return make(
        st,
        cfg,
        now,
        "decision",
        f"D-{blocks}",
        what="w",
        why="y",
        since="",
        default="",
        blocks=[blocks],
    )


def test_an_open_question_on_the_way_makes_the_range_conditional_on_the_answer():
    got = guess(queue(), pending=[_entry("A"), _entry("T01")])
    assert got.answers == ("decision:D-A",)
    assert "+ your answers (decision:D-A)" in ETA.line(got)


def queue_with_waits() -> Log:
    """`queue` and twelve more items that each waited two hours for files, then took half an hour."""
    log = queue()
    for n in range(12):
        tid = f"W{n}"
        task(log, tid, "")
        log.add("lease.waiting", tid, "a2", NOW - 3 * H, at=NOW - 3 * H, on=[])
        log.claim("a2", tid, NOW - H, f"{tid}.py")
        log.complete("a2", tid, NOW - H / 2)
    return log


def test_a_chain_link_waiting_for_files_adds_the_usual_wait():
    log = queue_with_waits()
    free, held = guess(log), guess(log, contended=["A", "T01"])
    assert held.files_wait_s == pytest.approx(2 * H) and free.files_wait_s == 0
    assert held.low_s == pytest.approx(free.low_s + 2 * H)
    assert held.high_s == pytest.approx(free.high_s + 2 * H)
    assert "2h of it waiting for files" in ETA.line(held)


def test_a_wait_for_files_is_no_disagreement_between_the_methods():
    log = queue_with_waits()
    for n in range(100):  # fast work: the pace is quicker than the chain
        done(log, f"Q{n}", "", NOW - 2 * H - n, 0.5)
    day = {"digest.eta_window": "1d"}
    free = guess(log, knobs=day)
    assert free.low_s > free.pace_s
    edge = {**day, "digest.eta_disagree": free.low_s / free.pace_s}
    assert guess(log, knobs=edge).confidence == "normal"
    assert guess(log, knobs=edge, contended=["A"]).confidence == "normal"


def test_too_few_waits_on_record_add_nothing():
    log = queue()
    log.task("W", "w.py")
    log.add("lease.waiting", "W", "a2", NOW - 3 * H, at=NOW - 3 * H, on=[])
    log.claim("a2", "W", NOW - H, "w.py")
    assert guess(log, contended=["A"]).files_wait_s == 0


def test_work_in_another_phase_that_the_chain_waits_for_is_left_to_do_too():
    log = queue()
    phase(log, "FIRST")
    task(log, "F1", "FIRST")
    task(log, "F2", "FIRST")
    task(log, "D", "P", "F1")
    task(log, "E", "P", "D")
    # A, B, C, D and E of the phase, and F1; F2 is on nobody's way
    assert guess(log).remaining == 6
