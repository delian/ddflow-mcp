"""The deferred run records the landing its request covered.

The tick integration case is regression coverage for B-deferred-tick-landed-untested: it drives
cirun.deferred through the in-memory DR.tick port, then reads the event-log projection.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).parent))

from conftest import run_cli
from test_deferred_remaining import _ci, _item

from ddflow.services import deferred as D


def test_the_settled_ci_scope_names_the_requests_sha_not_the_items_current_one(repo):
    from ddflow.api import cirun

    _item(repo)  # T1 is not merged: no merged_sha of its own to stamp
    cirun.record_deferred_outcome(repo, "T1", D.PASSED, NS(why="ok", failing=[]), sha="d" * 40)
    assert _ci(repo).evidence["ci_scope"]["sha"] == "d" * 40


def test_the_requests_sha_wins_over_a_later_landing_of_the_item(repo, monkeypatch):
    from ddflow.api import cirun

    _item(repo)
    real = cirun._load

    def relanded(*a, **k):
        out = real(*a, **k)
        out[2].items["T1"].merged_sha = "e" * 40  # the item re-landed while the run was going
        return out

    monkeypatch.setattr(cirun, "_load", relanded)
    cirun.record_deferred_outcome(repo, "T1", D.PASSED, NS(why="ok", failing=[]), sha="d" * 40)
    monkeypatch.undo()
    assert _ci(repo).evidence["ci_scope"]["sha"] == "d" * 40


def test_the_tick_passes_its_requests_landing_to_the_recorded_ci_scope(repo, monkeypatch):
    from ddflow.api import cirun
    from ddflow.services.ci import deferred_run as DR

    _item(repo)
    run_cli(repo, "config", "gate.unit_tests.command", "make check")
    sha = "d" * 40
    D.Store(repo / ".ddflow" / "local" / "deferred.json").add(D.Request("T1", sha, 1.0))

    def fake_tick(**ports):
        verdict = D.Verdict(D.PASSED, {"T1": D.PASSED}, why="ok")
        ports["record"]("T1", D.PASSED, verdict)
        return DR.Tick(True, "ok", verdict, ("T1",))

    monkeypatch.setattr(cirun.DR, "tick", fake_tick)
    out = cirun.deferred(repo, run=True)

    assert out.exit == 0, out
    rec = _ci(repo)
    assert rec.outcome == "passed"
    assert rec.evidence["ci_scope"]["sha"] == sha
