"""The roadmap review passes ship as DEFAULTS (D-roadmap-review-modes, RR-pass-def).

Operator 2026-11-21: once a week ddflow reviews its own queue with no agent (the deterministic
`roadmap_review`, default 7 days) and every 3 weeks an agent reviews every phase, task and open
bug (`roadmap_full_review`, default 21 days). The cadence pass `roadmap_review` was 35 days overdue
only because nothing declared it by default.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.config import Config
from ddflow.core import clock
from ddflow.core.model import State
from ddflow.services import cadence as CAD
from ddflow.services import schedule as SV

DAY = 86400.0
RAN_AT = "2026-11-01T00:00:00Z"


def _ctx(cfg: Config, st: State, *, now: float | None = None) -> CAD.DueContext:
    return CAD.DueContext(Path("."), cfg, st, SV.calendar(cfg), now)


def _ran(st: State, name: str, at: str = RAN_AT) -> float:
    st.cadences[name] = [{"at": at, "result": "0"}]
    return clock.epoch(at)


def _by_name(rows: list[dict]) -> dict[str, dict]:
    return {r["cadence"]: r for r in rows}


def test_the_defaults_are_a_week_and_three_weeks():
    cfg = Config()
    assert cfg.roadmap.review_every_days == 7.0
    assert cfg.roadmap.full_review_every_days == 21.0


def test_both_passes_are_due_on_a_project_that_never_ran_them():
    due = _by_name(CAD.due_all(_ctx(Config(), State())))
    assert due["roadmap_review"]["since"] == "never"
    assert due["roadmap_review"]["every"] == 7.0
    assert due["roadmap_full_review"]["every"] == 21.0
    # a due row names its procedure, so brief, doctor and `ddflow cadence` can show it
    assert "roadmap" in due["roadmap_review"]["runs"]
    assert "agent" in due["roadmap_full_review"]["runs"]


def test_the_weekly_pass_is_due_again_after_7_days_and_the_full_one_after_21():
    cfg, st = Config(), State()
    ran = _ran(st, "roadmap_review")
    _ran(st, "roadmap_full_review")
    day = lambda n: _by_name(CAD.due_all(_ctx(cfg, st, now=ran + n * DAY)))  # noqa: E731
    assert not {"roadmap_review", "roadmap_full_review"} & set(day(6.9))
    assert set(day(7)) == {"roadmap_review"}
    assert set(day(20.9)) == {"roadmap_review"}
    assert set(day(21)) == {"roadmap_review", "roadmap_full_review"}


def test_a_period_of_zero_turns_a_pass_off():
    cfg = Config()
    cfg.roadmap.review_every_days = 0
    cfg.roadmap.full_review_every_days = 0
    assert not {"roadmap_review", "roadmap_full_review"} & set(
        _by_name(CAD.due_all(_ctx(cfg, State())))
    )


def test_a_cadence_every_days_entry_of_the_same_name_replaces_the_default():
    """The operator's 7-day stopgap in their own config keeps working, reported once."""
    cfg = Config()
    cfg.cadence.every_days = ["roadmap_review=3"]
    rows = [r for r in CAD.due_all(_ctx(cfg, State())) if r["cadence"] == "roadmap_review"]
    assert len(rows) == 1
    assert rows[0]["every"] == 3.0


def test_a_malformed_period_is_refused_naming_the_knob(repo):
    run_cli(repo, "init")
    for bad in ("-1", "nan", '"weekly"', "true"):
        (repo / ".ddflow" / "config.toml").write_text(f"[roadmap]\nreview_every_days = {bad}\n")
        code, out, err = run_cli(repo, "config", "--explain")
        assert "review_every_days" in out + err, bad
        assert code != 0 or "must be" in out + err, bad


def test_cadence_lists_both_by_default_and_ran_clears_one(repo):
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "--json", "cadence")
    assert code == 0, err
    due = _by_name(json.loads(out)["due"] if isinstance(json.loads(out), dict) else json.loads(out))
    assert {"roadmap_review", "roadmap_full_review"} <= set(due)
    code, _o, err = run_cli(repo, "cadence", "--ran", "roadmap_review", "--note", "queue reviewed")
    assert code == 0, err
    # the run is the project's first event, so the other pass now waits for ITS first run (a deterministic
    # offset into its first interval, D-first-run-spread-2026-11-24) instead of being due this second
    code, out, _e = run_cli(repo, "--json", "cadence")
    body = json.loads(out)
    rows = _by_name(body["due"] if isinstance(body, dict) else body)
    assert "roadmap_review" not in rows and "roadmap_full_review" not in rows
    code, out, _e = run_cli(repo, "cadence")
    assert "WAITING: roadmap_full_review" in out and "WAITING: roadmap_review " not in out


def test_the_knobs_are_settable_by_file(repo):
    run_cli(repo, "init")
    (repo / ".ddflow" / "config.toml").write_text(
        "[roadmap]\nreview_every_days = 14\nfull_review_every_days = 0\n"
    )
    code, out, err = run_cli(repo, "--json", "cadence")
    body = json.loads(out)
    rows = _by_name(body["due"] if isinstance(body, dict) else body)
    assert code == 0, err
    assert rows["roadmap_review"]["every"] == 14.0
    assert "roadmap_full_review" not in rows
