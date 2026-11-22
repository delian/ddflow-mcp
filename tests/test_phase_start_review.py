"""Phase-start review (RR-phase-start, D-roadmap-review-modes): when a phase falls due for an agent
review, how the review is scoped to it, and how `collect` records it.

START: the phase's first task became claimable and nothing under it has begun. WEEKLY: it changed
within the period and was last reviewed longer ago (or never). Both are cadence rows
`phase_review:<phase>`; the review is read-only reviewers filing PROPOSALS for that phase only."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.api import roadmap as R
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import approval as APV
from ddflow.services import phase_start as PS


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", *APV.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)


def _seed(repo):
    run_cli(repo, "init")
    run_cli(repo, "phase", "add", "P", "--title", "first phase")
    run_cli(repo, "phase", "add", "Q", "--title", "second phase", "--needs", "P")
    run_cli(repo, "task", "add", "A", "--phase", "P", "--title", "task A", "--globs", "a.py")
    run_cli(
        repo,
        "task",
        "add",
        "B",
        "--phase",
        "P",
        "--title",
        "task B",
        "--globs",
        "b.py",
        "--needs",
        "A",
    )
    run_cli(repo, "task", "add", "C", "--phase", "Q", "--title", "task C", "--globs", "c.py")


def _due(repo) -> dict[str, dict]:
    code, out, err = run_cli(repo, "--json", "cadence")
    assert code in (0, 2), err
    rows = json.loads(out) if out.strip().startswith("[") else json.loads(out).get("due", [])
    return {r["cadence"]: r for r in rows if r["cadence"].startswith(PS.NAME + ":")}


def _state(repo):
    return fold(EventLog(repo, "probe").read_all(), strict=False)


def _config(repo, text: str):
    cfg = repo / ".ddflow" / "config.toml"
    cfg.parent.mkdir(exist_ok=True)
    cfg.write_text(text)


# -- when a phase is due ----------------------------------------------------------------------------


def test_a_phase_whose_first_task_is_claimable_is_due_at_start_and_one_waiting_on_a_phase_is_not(
    repo,
):
    _seed(repo)
    rows = _due(repo)
    assert set(rows) == {"phase_review:P"}  # Q waits for P; P's task A has no open needs
    row = rows["phase_review:P"]
    assert row["since"] == "never" and row["why"] == "its first task is claimable"
    assert "roadmap review full --phase P" in row["runs"] and "collect" in row["runs"]


def test_once_a_task_has_started_the_start_reason_is_gone_and_only_a_change_makes_it_weekly(repo):
    _seed(repo)
    _config(repo, "[roadmap]\nphase_review_every_days = 0\n")  # no weekly part
    assert "phase_review:P" in _due(repo)
    code, out, err = run_cli(repo, "claim", "A")
    assert code == 0, (out, err)
    assert _due(repo) == {}  # begun: not a start any more, and the weekly part is off
    _config(repo, "[roadmap]\nphase_review_every_days = 7\n")
    rows = _due(repo)
    assert (
        rows["phase_review:P"]["why"] == "it changed since the last review"
    )  # the claim is a change


def test_a_recorded_review_ends_the_start_reason_and_waits_out_the_period(repo):
    _seed(repo)
    EventLog(repo, "x").append(
        "cadence.ran", PS.cadence_name("P"), {"result": "r", "evidence": {"run": "r1"}}
    )
    assert _due(repo) == {}  # just reviewed: neither start nor weekly


def test_the_switches_turn_each_reason_off_and_the_cap_bounds_the_list(repo):
    _seed(repo)
    _config(repo, "[roadmap]\nphase_review_on_start = false\nphase_review_every_days = 0\n")
    assert _due(repo) == {}
    run_cli(repo, "phase", "add", "R", "--title", "third")
    run_cli(repo, "task", "add", "D", "--phase", "R", "--title", "task D", "--globs", "d.py")
    _config(repo, "[roadmap]\nphase_review_max_due = 1\n")
    assert list(_due(repo)) == ["phase_review:P"]  # the oldest first, the cap of one
    # the cap is a window, not a starvation bound: recording P's review lets the next one in
    EventLog(repo, "x").append(
        "cadence.ran", PS.cadence_name("P"), {"result": "r", "evidence": {"run": "r1"}}
    )
    assert list(_due(repo)) == ["phase_review:R"]
    _config(repo, "[roadmap]\nphase_review_max_due = 0\n")
    assert _due(repo) == {}
    _config(repo, '[roadmap]\nmode = "off"\n')
    assert _due(repo) == {}  # the kill switch of the whole review


def test_a_phase_with_no_open_task_or_already_done_is_never_due(repo):
    _seed(repo)
    from ddflow.infra.log import EventLog as EL

    for t in ("A", "B"):
        EL(repo, "x").append("item.completed", t, {"kind": "task"})
    assert "phase_review:P" not in _due(repo)


# -- the scoped run -----------------------------------------------------------------------------------


def _api(repo, op, **args):
    return R.review(repo, {"action": op, **args})


def test_a_phase_run_holds_only_that_phases_tasks_and_no_decisions_or_bugs(repo):
    _seed(repo)
    run_cli(repo, "decision", "add", "--id", "D-x", "--title", "x", "--decision", "y")
    out = _api(repo, "prepare", id="pr1", phase="P")
    assert out.exit == 0, out.reason
    root = Path(out.data["dir"])
    man = json.loads((root / "manifest.json").read_text())
    assert man["phase"] == "P" and [d["kind"] for d in man["domains"]] == ["tasks"]
    doc = json.loads((root / man["domains"][0]["data"]).read_text())
    assert sorted(t["id"] for t in doc["tasks"]) == ["A", "B"] and [
        p["id"] for p in doc["phases"]
    ] == ["P"]
    assert not (root / "decisions.json").exists() and not (root / "bugs.json").exists()


def test_a_phase_that_is_missing_settled_or_empty_is_refused_or_nothing(repo):
    _seed(repo)
    assert _api(repo, "prepare", id="x1", phase="NOPE").exit == 3
    assert _api(repo, "prepare", id="x2", phase="A").exit == 3  # a task is not a phase
    run_cli(repo, "phase", "add", "E", "--title", "empty")
    assert _api(repo, "prepare", id="x3", phase="E").exit == 2


def test_collect_of_a_phase_run_records_that_phases_cadence_and_not_the_full_pass(repo):
    _seed(repo)
    out = _api(repo, "prepare", id="pr2", phase="P")
    root = Path(out.data["dir"])
    finding = [{"kind": "missing_need", "class": "proposal", "ids": ["B", "A"], "detail": "B uses A",
                "evidence": "b.py", "op": None}]  # fmt: skip
    (root / "findings" / "d01.json").write_text(json.dumps(finding))
    got = _api(repo, "collect", id="pr2")
    assert got.exit == 0 and got.data["recorded"] is True, got.reason
    st = _state(repo)
    assert [r["evidence"]["run"] for r in st.cadences[PS.cadence_name("P")]] == ["pr2"]
    assert "roadmap_full_review" not in st.cadences  # the whole-queue pass is untouched
    assert _api(repo, "collect", id="pr2").exit == 2  # already collected
    assert _due(repo) == {}  # recorded: the start reason is gone


def test_the_review_is_reachable_through_the_view_family_with_its_phase(repo, monkeypatch):
    """No tool and no property of its own: `ddflow_view action=roadmap op=prepare phase=P` carries the
    phase to the operation."""
    from ddflow.core import outcome as O
    from ddflow.surfaces import mcp

    seen = {}
    from ddflow.api import roadmap_prepare as RP

    def spy(_repo, args, _agent=""):
        seen.update(args)
        return O.nothing("roadmap.review", "spy", action="prepare")

    monkeypatch.setattr(RP, "prepare", spy)
    run_cli(repo, "init")
    reply = mcp.Server(repo, called_from=repo).handle(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "ddflow_view", "arguments": {"action": "roadmap", "op": "prepare", "phase": "P"}}}
    )  # fmt: skip
    assert "spy" in json.dumps(reply), reply
    assert seen["phase"] == "P"


def test_the_knobs_are_declared_with_their_defaults(tmp_path):
    from ddflow.config import Config

    r = Config.load(tmp_path).roadmap
    assert (r.phase_review_every_days, r.phase_review_on_start, r.phase_review_max_due) == (
        7.0,
        True,
        10,
    )


def test_a_task_with_an_unreadable_or_missing_time_does_not_break_the_listing(repo):
    """Review findings: a missing completed_at or a leased task must not make the cadence raise."""
    from types import SimpleNamespace

    t = SimpleNamespace(created_at=None, completed_at=None, lease=SimpleNamespace(acquired_at=None))
    st = SimpleNamespace(tasks=lambda phase: [t])
    assert PS.activity(st, "P") == 0.0
    t2 = SimpleNamespace(
        created_at="not a time", completed_at="", lease=SimpleNamespace(acquired_at=12.5)
    )
    assert PS.activity(SimpleNamespace(tasks=lambda phase: [t2]), "P") == 12.5
