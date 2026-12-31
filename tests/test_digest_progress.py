"""OD-digest: what `ddflow digest` shows below the queue: each moving phase with its estimate, what is next
and why the rest is held, and what happened since."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from _templates import installed_project
from conftest import run_cli
from lanes_fixture import T0, build_inputs
from metrics_fixture import NOW, H
from test_digest_eta import done, phase, queue, task

from ddflow.infra.log import EventLog
from ddflow.services.digest import progress as DP


def _seen(log):
    return build_inputs(log.events, NOW)


# --- which phases ----------------------------------------------------------------------------------


def test_phases_with_work_in_flight_come_first_then_those_that_finished_most():
    log = queue()
    for pid in ("QUIET", "ONE", "TWO", "Z-BUSY"):
        phase(log, pid)
        task(log, f"{pid}-open", pid)
    done(log, "o1", "ONE", T0)
    for n in range(2):
        done(log, f"t{n}", "TWO", T0)
    log.claim("a1", "Z-BUSY-open", NOW - H, "Z-BUSY-open.py")
    st, _cfg, _plan = _seen(log)
    assert DP.moving(st, ["o1", "t0", "t1"]) == ["Z-BUSY", "TWO", "ONE"]


def test_a_watched_phase_is_shown_first_even_when_nothing_moves_in_it():
    log = queue()
    phase(log, "QUIET")
    st, _cfg, _plan = _seen(log)
    assert DP.moving(st, ["A"], ["QUIET", "NO-SUCH", "A"]) == ["QUIET", "P"]


def test_a_finished_phase_is_not_shown():
    log = queue()
    phase(log, "OVER")
    done(log, "x", "OVER", T0)
    log.complete("a1", "OVER", T0 + 2 * H)
    st, _cfg, _plan = _seen(log)
    assert DP.moving(st, ["x"], ["OVER"]) == []


# --- the lines -------------------------------------------------------------------------------------


def test_a_phase_line_counts_done_of_live_and_what_is_ready():
    log = queue()
    done(log, "D", "P", T0)
    st, _cfg, plan = _seen(log)
    (row,) = DP.rows(st, plan, ["P"])
    assert (row.done, row.live, row.ready, row.held) == (1, 4, 2, {"deps": 1})
    assert DP.phase_line(row) == "[##........] P 1/4, 0 in flight, 2 ready"


def test_a_phase_nothing_can_be_taken_from_says_why():
    log = queue()
    for tid in ("A", "C"):
        log.claim("a1", tid, NOW - 60, f"{tid}.py")
    st, _cfg, plan = _seen(log)
    (row,) = DP.rows(st, plan, ["P"])
    assert DP.phase_line(row).endswith("2 in flight, 0 ready (held: 1 deps)")


def test_a_bar_is_full_only_when_all_is_done():
    assert DP._bar(306, 307) == "#########." and DP._bar(3, 3) == "##########"


def test_next_names_the_first_ready_items_and_counts_the_held():
    _st, _cfg, plan = _seen(queue())
    offered = [i.id for i in plan.ready]
    assert DP.next_lines(plan, 1) == [
        f"next: {offered[0]} (+{len(offered) - 1} ready)",
        "held: 1 deps",
    ]


@pytest.mark.parametrize("ready", [0, 1])
def test_what_only_the_limit_holds_back_is_named_with_the_limit(ready):
    _st, _cfg, plan = _seen(queue())
    offered = [i.id for i in plan.ready]
    plan.capped, plan.cap_note = offered[ready:], "limit 1"
    plan.ready = plan.ready[:ready]
    said = DP.next_lines(plan, 1)
    assert said[:ready] == [f"next: {i}" for i in offered[:ready]]
    more = len(plan.capped) - 1
    tail = f" +{more} more" if more else ""
    assert said[ready] == f"when a slot frees: {plan.capped[0]}{tail} (limit 1)"


# --- the command -----------------------------------------------------------------------------------


@pytest.fixture
def proj(repo):
    installed_project(repo)
    for args in (
        ("decision", "add", "--id", "D-one", "--title", "Use one queue", "--decision", "One queue.",
         "--status", "proposed"),
        ("phase", "add", "P9", "--title", "nine"),
        ("task", "add", "T9", "--phase", "P9", "--title", "t", "--globs", "t.py"),
        ("claim", "T9", "--no-worktree"),
    ):  # fmt: skip
        code, out, err = run_cli(repo, *args)
        assert code == 0, out + err
    return repo


def test_the_digest_puts_the_queue_first_then_progress_then_what_happened(proj):
    code, out, err = run_cli(proj, "digest")
    assert code == 0, err
    order = ["# 1 waiting for you", "## progress", "Progress: tasks 0/1", "P9 0/1, 1 in flight",
             "estimate unavailable: not enough data", "next: ", "## since ", "Bugs: "]  # fmt: skip
    places = [out.index(part) for part in order]
    assert places == sorted(places), out


def test_queue_prints_only_the_queue(proj):
    code, out, _e = run_cli(proj, "digest", "--queue")
    assert code == 0 and "decision:D-one" in out and "## progress" not in out


def test_an_empty_queue_is_no_reason_to_hide_the_progress(repo):
    installed_project(repo)
    code, out, err = run_cli(repo, "digest")
    assert code == 0, err
    assert out.startswith("# nothing waits for you") and "Progress: " in out


def test_the_machine_view_has_the_same_figures(proj):
    code, out, err = run_cli(proj, "--json", "digest")
    data = json.loads(out)
    assert code == 0, err
    (row,) = data["phases"]
    assert (row["id"], row["done"], row["live"], row["in_flight"]) == ("P9", 0, 1, 1)
    assert row["eta"]["available"] is False and row["eta"]["low_s"] is None and row["eta"]["reason"]
    assert [s["id"] for s in data["sections"]] == [
        "main", "lanes",  "jobs", "progress", "bugs"
    ]  # fmt: skip


def test_a_since_that_is_none_is_refused_with_the_forms_it_takes(proj):
    code, out, err = run_cli(proj, "digest", "--since", "yesterdayish")
    assert code == 1 and "give a duration" in out + err


def test_the_settings_choose_the_sections_the_phases_and_the_watched(proj):
    for args in (
        ("phase", "add", "QUIET", "--title", "q"),
        ("config", "--set", "digest.sections", "bugs"),
        ("config", "--set", "digest.watch", "QUIET, NONE, OVER"),
        ("config", "--set", "digest.phases", "1"),
        ("phase", "add", "OVER", "--title", "o"),
        ("task", "add", "T-free", "--title", "f", "--globs", "f.py"),
        ("task", "add", "T-more", "--title", "m", "--globs", "m.py"),
        ("config", "--set", "digest.next", "1"),
    ):
        code, out, err = run_cli(proj, *args)
        assert code == 0, out + err
    EventLog(proj, "bot").append("item.completed", "OVER", {"gates": {}})
    data = json.loads(run_cli(proj, "--json", "digest")[1])
    assert [p["id"] for p in data["phases"]] == ["QUIET"] and len(data["next"]) == 1
    assert [s["id"] for s in data["sections"]] == ["bugs"]
    notes = " ".join(data["phase_notes"])
    assert "watched phase OVER is done" in notes
    assert "'NONE'" in notes and "1 more moving phase" in notes


@pytest.mark.parametrize(
    ("key", "bad", "good"),
    [
        ("eta_window", "soon", "3d"),
        ("eta_disagree", "0.5", "2"),
        ("phases", "-1", "0"),
        ("next", "0", "5"),
    ],
)
def test_a_setting_that_makes_no_sense_is_refused(proj, key, bad, good):
    code, out, err = run_cli(proj, "config", "--set", f"digest.{key}", bad)
    assert code != 0 and key in out + err
    assert run_cli(proj, "config", "--set", f"digest.{key}", good)[0] == 0
