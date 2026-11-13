"""Phase needs bind the phase only unless a task opts in (D-phase-needs-scope-accepted-2026-11-11)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

OK, REFUSED = 0, 3


def _ready(repo):
    _c, out, _e = run_cli(repo, "--json", "next")
    return [r["id"] for r in json.loads(out)["ready"]], json.loads(out)


def _project(repo, *p2_args):
    run_cli(repo, "init")
    run_cli(repo, "phase", "add", "P1", "--title", "core", "--globs", "core/**")
    run_cli(
        repo, "phase", "add", "P2", "--title", "api", "--needs", "P1", "--globs", "api/**", *p2_args
    )
    run_cli(repo, "task", "add", "P1.T1", "--title", "t1", "--phase", "P1", "--globs", "core/a.py")
    run_cli(repo, "task", "add", "P2.T1", "--title", "t2", "--phase", "P2", "--globs", "api/a.py")


def test_default_new_phase_tasks_do_not_inherit(repo):
    _project(repo)
    ready, _ = _ready(repo)
    assert "P2.T1" in ready, ready


def test_opt_in_phase_tasks_inherit(repo):
    _project(repo, "--needs-apply", "tasks")
    ready, plan = _ready(repo)
    assert "P2.T1" not in ready
    b = {x["item"]: x for x in plan["blocked"]}["P2.T1"]
    assert "P1" in b["waiting_on"] and "inherited from P2" in b["detail"], b


def test_task_inherit_flag_opts_in(repo):
    _project(repo)
    code, out, err = run_cli(repo, "update", "P2.T1", "--set", "inherit=true")
    assert code == OK, out + err
    ready, _ = _ready(repo)
    assert "P2.T1" not in ready


def test_historical_phase_unchanged_until_migrated(repo):
    _project(repo)
    # a phase written before the flag: no needs_apply in its event
    p = next(Path(repo, ".ddflow", "events").glob("*.jsonl"))
    lines = [json.loads(x) for x in p.read_text().splitlines() if x.strip()]
    for ev in lines:
        ev.get("data", {}).pop("needs_apply", None)
    p.write_text("".join(json.dumps(e) + "\n" for e in lines))
    ready, _ = _ready(repo)
    assert "P2.T1" not in ready, "historical behaviour: tasks inherit"
    _c, out, _ = run_cli(repo, "doctor")
    assert "P2" in out and "needs_apply" in out, out
    run_cli(repo, "update", "P2", "--set", "needs_apply=phase")
    ready, _ = _ready(repo)
    assert "P2.T1" in ready


def test_lift_requires_reason(repo):
    _project(repo, "--needs-apply", "tasks")
    code, out, err = run_cli(repo, "phase", "lift", "P2", "--need", "P1")
    assert code == REFUSED, out + err


def test_lift_is_logged_listed_and_undoable(repo):
    _project(repo, "--needs-apply", "tasks")
    code, out, err = run_cli(repo, "phase", "lift", "P2", "--need", "P1", "--reason", "docs wave")
    assert code == OK, out + err
    assert "P2.T1" in _ready(repo)[0]
    _, doc, _ = run_cli(repo, "doctor")
    assert "lifted" in doc and "docs wave" in doc, doc
    code, out, err = run_cli(
        repo, "phase", "lift", "P2", "--need", "P1", "--reason", "back", "--undo"
    )
    assert code == OK, out + err
    assert "P2.T1" not in _ready(repo)[0]


def test_floor_edge_cannot_be_lifted(repo):
    _project(repo, "--needs-apply", "tasks")
    run_cli(repo, "config", "--set", "phases.locked_needs", '["P2:P1"]')
    code, out, err = run_cli(repo, "phase", "lift", "P2", "--need", "P1", "--reason", "x")
    assert code == REFUSED, out + err
    assert "locked_needs" in out + err
