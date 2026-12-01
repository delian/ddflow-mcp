"""Planning estimates use one deterministic calibration or an explicit filer value."""

import ast
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import run_cli

from ddflow.core import clock
from ddflow.core.complexity import (
    CALIBRATION,
    Backtest,
    Estimate,
    backtest,
    bucket,
    estimate,
    valid_lines,
)
from ddflow.core.events import Event
from ddflow.core.model import State
from ddflow.core.records.items import Item
from ddflow.infra.log import EventLog
from ddflow.services.metrics import estimate as estimate_view


def test_filer_estimate_uses_the_common_size_bands():
    item = Item("EXAMPLE", "task", title="Add a metrics view")

    assert estimate(item, filer_lines=50) == Estimate(50, "XS", "filer")
    assert estimate(item, filer_lines=51) == Estimate(51, "S", "filer")
    assert estimate(item, filer_lines=1_001) == Estimate(1_001, "XL", "filer")
    assert not valid_lines(True) and not valid_lines(0) and not valid_lines("150")


def test_calibration_is_deterministic_for_an_existing_task():
    item = Item(
        "EXAMPLE",
        "task",
        title="Add a metrics view",
        body="Acceptance needs the view and a test.",
        globs=["views/*.py", "tests/test_views.py"],
        needs=["BASE"],
    )

    first = estimate(item)
    item.globs.reverse()
    assert estimate(item) == first
    assert first.lines > 0 and first.source == "calibrated"
    assert first.calibration == CALIBRATION
    assert [bucket(lines) for lines in (50, 150, 400, 1_000, 1_001)] == [0, 1, 2, 3, 4]


def test_filer_estimate_is_recorded_and_visible(repo):
    assert run_cli(repo, "init")[0] == 0
    code, out, err = run_cli(
        repo, "task", "add", "PLAN", "--title", "Plan a delivery", "--estimate-lines", "67"
    )
    assert code == 0, out + err

    events = [event for event in EventLog(repo).read_all() if event.subject == "PLAN"]
    added = next(event for event in events if event.kind == "task.added")
    assert added.data["estimate_lines"] == 67
    expected = {"lines": 67, "size": "S", "source": "filer", "calibration": ""}

    code, out, err = run_cli(repo, "--json", "show", "PLAN")
    assert code == 0, out + err
    shown = json.loads(out)
    assert shown["complexity_estimate"] == expected
    code, out, err = run_cli(repo, "--json", "list", "task")
    assert code == 0, out + err
    assert json.loads(out)["rows"][0]["complexity_estimate"] == expected
    code, out, err = run_cli(repo, "brief", "--item", "PLAN")
    assert code == 0, out + err
    assert "Planning estimate 67 changed lines (S, filer)" in out


def test_nonpositive_filer_estimate_is_refused(repo):
    assert run_cli(repo, "init")[0] == 0
    code, out, err = run_cli(
        repo, "task", "add", "PLAN", "--title", "Plan a delivery", "--estimate-lines", "0"
    )

    assert code != 0
    assert "positive integer" in (out + err)
    assert not [e for e in EventLog(repo).read_all() if e.kind == "task.added"]


def test_claim_records_the_estimate_on_the_lease(repo):
    assert run_cli(repo, "init")[0] == 0
    code, out, err = run_cli(
        repo, "task", "add", "PLAN", "--title", "Plan a delivery", "--estimate-lines", "67"
    )
    assert code == 0, out + err
    code, out, err = run_cli(repo, "claim", "PLAN")
    assert code == 0, out + err
    code, out, err = run_cli(repo, "heartbeat", "PLAN")
    assert code == 0, out + err

    expected = {"lines": 67, "size": "S", "source": "filer", "calibration": ""}
    events = [event for event in EventLog(repo).read_all() if event.subject == "PLAN"]
    acquired = [event for event in events if event.kind == "lease.acquired"]
    assert len(acquired) == 1
    assert acquired[0].data["complexity_estimate"] == expected
    assert any(event.kind == "lease.renewed" for event in events)
    code, out, err = run_cli(repo, "--json", "show", "PLAN")
    assert code == 0, out + err
    assert json.loads(out)["lease"]["complexity_estimate"] == expected


def test_claim_calibrates_its_scope_and_keeps_that_snapshot(repo):
    assert run_cli(repo, "init")[0] == 0
    code, out, err = run_cli(repo, "task", "add", "PLAN", "--title", "Plan a delivery")
    assert code == 0, out + err
    code, out, err = run_cli(repo, "claim", "PLAN", "--globs", "docs/delivery.md")
    assert code == 0, out + err
    code, out, err = run_cli(repo, "--json", "show", "PLAN")
    assert code == 0, out + err
    shown = json.loads(out)
    planned = shown["complexity_estimate"]
    assert planned["source"] == "calibrated"
    assert shown["lease"]["complexity_estimate"] == planned

    code, out, err = run_cli(repo, "claim", "PLAN", "--globs", "ddflow/services/*.py")
    assert code == 0, out + err
    code, out, err = run_cli(repo, "--json", "show", "PLAN")
    assert code == 0, out + err
    renewed = json.loads(out)
    assert renewed["complexity_estimate"] != planned
    assert renewed["lease"]["complexity_estimate"] == planned


def test_backtest_uses_average_ranks_for_ties_and_preserves_unknowns():
    assert backtest([]) == Backtest(0)
    assert backtest([(800, 1_200)]) == Backtest(1, within_one=1.0)
    tied = backtest([(50, 40), (50, 100), (800, 1_200)])
    assert tied.rank_correlation == pytest.approx(0.8660254)
    assert tied.within_one == 1.0 and tied.small_samples == 2 and tied.small_over_400 == 0.0
    risky = backtest([(150, 401), (300, 440)])
    assert risky.within_one == 0.5 and risky.small_over_400 == 1.0


def test_estimate_metrics_compare_completed_landings_outside_calibration():
    events = [
        Event(kind="task.added", subject="EARLY", ts="2026-11-05T00:00:00Z"),
        Event(
            kind="task.added",
            subject="MEASURED",
            ts="2026-11-06T00:00:00Z",
            data={"estimate_lines": 100},
        ),
        Event(kind="task.added", subject="NO-GIT", ts="2026-11-07T00:00:00Z"),
        Event(
            kind="worktree.merged",
            subject="MEASURED",
            ts="2026-11-09T00:00:00Z",
            data={"landed_before": "aaa1111", "landed_after": "bbb2222"},
        ),
        Event(kind="item.completed", subject="EARLY", ts="2026-11-10T00:00:00Z"),
        Event(kind="item.completed", subject="MEASURED", ts="2026-11-10T00:00:00Z"),
        Event(kind="item.completed", subject="NO-GIT", ts="2026-11-10T00:00:00Z"),
    ]
    calls = []

    def landed_lines(before, after):
        calls.append((before, after))
        return 450

    data = estimate_view.build(
        events,
        State(),
        clock.epoch("2026-11-11T00:00:00Z"),
        "",
        None,
        SimpleNamespace(landed_lines=landed_lines),
        1,
    )

    assert calls == [("aaa1111", "bbb2222")]
    assert data["unmeasured"] == 1
    assert data["calibrated"]["samples"] == 0
    assert data["filer"]["samples"] == 1
    assert data["filer"]["small_over_400"] == 1.0
    assert data["filer"]["within_one"] == 0.0


def test_gates_and_fasttrack_never_consume_the_planning_estimate():
    root = Path(__file__).resolve().parents[1] / "ddflow"
    paths = [
        *(root / "api" / "gates").rglob("*.py"),
        *(root / "api" / "review").rglob("*.py"),
        *(root / "services" / "gates").rglob("*.py"),
        root / "services" / "metrics" / "tiny.py",
    ]
    assert len(paths) > 10
    fields = {"estimate_lines", "complexity_estimate"}
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                assert not module.endswith("core.complexity"), path
                if module.endswith("core"):
                    assert all(name.name != "complexity" for name in node.names), path
            if isinstance(node, ast.Attribute):
                assert node.attr not in fields, path
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert node.value not in fields, path
