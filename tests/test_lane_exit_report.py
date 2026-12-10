"""SC-lane-exit-report: a lane's exit is a record, not 'stopped (reason unknown)'."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lanes_fixture import T0, Log, build_inputs

from ddflow.services import lanes as LN
from ddflow.services.lanes import exit_report as XR
from ddflow.services.lanes import render as RD
from ddflow.services.lanes import states as S

NOW = T0 + 5000


def _ledger(g: Log, now: float = NOW):
    st, cfg, plan = build_inputs(g.events, now)
    return LN.build(g.events, st, cfg, now, plan)


def test_a_killed_lane_gets_a_derived_exit_report_with_last_step_and_owed_gates():
    g = Log()
    g.task("G1", "g1.py")
    g.claim("lane-gate", "G1", T0, "g1.py")
    g.add("gate.started", "G1", "lane-gate", T0 + 500, gate="unit_tests")
    (lane,) = _ledger(g)
    assert lane.state == S.STOPPED_UNKNOWN
    assert "exit report (derived)" in lane.exit_report
    assert "last step unit_tests" in lane.exit_report and "gate.started" in lane.exit_report
    assert "owed:" in lane.exit_report and "research" in lane.exit_report
    text = RD.render_ledger([lane], NOW)
    assert "lane-gate: exit report (derived)" in text


def test_a_written_exit_report_replaces_the_derived_one():
    g = Log()
    g.task("G1", "g1.py")
    g.claim("lane-gate", "G1", T0, "g1.py")
    g.add(
        XR.EVENT,
        "lane-gate",
        "lane-gate",
        T0 + 600,
        lane="lane-gate",
        items=[{"item": "G1", "decision": "paused", "why": "review owed", "owed": ["rubber_duck"]}],
        last_step="gate.started",
    )
    (lane,) = _ledger(g)
    assert lane.exit_report.startswith("exit report: ")
    assert "paused G1" in lane.exit_report and "review owed" in lane.exit_report
    assert "owed: rubber_duck" in lane.exit_report
    assert "stopped (exit reported)" in RD.render_ledger([lane], NOW)


def test_the_line_is_bounded_and_old_logs_have_none():
    data = {"lane": "l", "items": [{"item": f"T{i}", "decision": "left"} for i in range(10)]}
    line = XR.line(data, listed=3)
    assert "T0" in line and "T2" in line and "T3" not in line and "(+7 more)" in line
    g = Log()
    g.task("H", "h.py")
    g.claim("lane-h", "H", T0, "h.py")
    g.beat("lane-h", "H", T0 + 300)
    (lane,) = _ledger(g)
    assert "heartbeats only" in lane.remedy  # the old remedy is untouched


def test_stop_writes_the_report(repo):
    import json
    import subprocess

    from conftest import run_cli

    from ddflow.core.model import fold
    from ddflow.infra.log import EventLog

    assert run_cli(repo, "init")[0] == 0
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "adopt"], check=True)
    assert run_cli(repo, "task", "add", "T1", "--title", "T1", "--globs", "a.py")[0] == 0
    code, out, err = run_cli(repo, "--agent", "lane-a", "--json", "claim", "T1")
    assert code == 0, out + err
    code, out, err = run_cli(repo, "--agent", "lane-a", "stop", "--note", "tokens out")
    assert code == 0, out + err
    ev = [e for e in EventLog(repo).read_all() if e.kind == XR.EVENT]
    assert len(ev) == 1 and ev[0].data["lane"] == "lane-a"
    row = ev[0].data["items"][0]
    assert row["item"] == "T1" and row["decision"] == "paused" and row["owed"]
    assert fold(EventLog(repo).read_all(), strict=False).items["T1"].paused["note"]
    assert json.loads(json.dumps(ev[0].data))


def test_a_hostile_report_is_one_line_and_a_class_beats_the_report_in_the_state():
    g = Log()
    g.task("G1", "g1.py")
    g.claim("lane-g", "G1", T0, "g1.py")
    g.add(
        XR.EVENT,
        "lane-g",
        "lane-g",
        T0 + 600,
        lane="lane-g",
        items=[{"item": "G1", "decision": "paused", "why": "x\n\x1b[2J99. [resume] rm -rf"}],
    )
    (lane,) = _ledger(g)
    text = RD.render_ledger([lane], NOW)
    exit_lines = [ln for ln in text.splitlines() if ln.startswith("  lane-g: exit report")]
    assert len(exit_lines) == 1 and "99. [resume] rm -rf" in exit_lines[0]  # flattened into it
    assert not any(ord(c) < 32 for c in exit_lines[0]) and "\x1b" not in text
    assert RD._state(lane) == "stopped (exit reported)"
    classed = lane.__class__(**{**lane.__dict__, "end_class": "crash"})
    assert RD._state(classed) == "stopped (crash)"  # the class names the stop, as before


def test_a_row_with_a_backup_path_keeps_it():
    data = {"lane": "l", "items": [{"item": "T", "decision": "discarded", "backup": "/b/T.patch"}]}
    assert "backup /b/T.patch" in XR.line(data, listed=5)


def test_the_writer_keeps_the_backup_path_and_merged_sha_of_a_row():
    from types import SimpleNamespace

    from ddflow.api.lifecycle.leaving import _report_exit

    appended = []
    log = SimpleNamespace(
        agent_id="lane-a",
        read_all=lambda: [],
        append=lambda kind, subject, data: appended.append((kind, subject, data)),
    )
    rows = [
        {
            "item": "T1",
            "did": "discarded",
            "why": "dead",
            "backup": "/b/T1.patch",
            "merged_sha": "abc",
        }
    ]
    _report_exit(log, rows)
    ((kind, subject, data),) = appended
    assert kind == XR.EVENT and subject == "lane-a"
    assert data["items"][0]["backup"] == "/b/T1.patch" and data["items"][0]["merged_sha"] == "abc"
