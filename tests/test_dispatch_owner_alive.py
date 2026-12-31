"""Dispatch offers to take over a lapsed lane only when its owner is proven dead
(B-dispatch-recover-owner-alive): a lease that ran out says nothing about the process.

Ports and adapters: none new. The repository is pytest's disposable fixture.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_recovery_owner_scope import _lapsed, _own_record

from ddflow.adapters import proc as P
from ddflow.api.dispatch import dispatch


def _rows(repo: Path) -> list[dict]:
    out = dispatch(repo, agent="controller")
    assert out.exit == 0, out.reason
    return [r for r in out.data["actions"] if r.get("item") == "T1"]


def _takes_over(row: dict) -> bool:
    """An action a controller would run by itself that takes the lane's claim over."""
    return row["state"] == "actionable" and "--adopt" in str(row.get("next_call"))


def test_a_lane_whose_owner_is_alive_is_not_offered_for_adoption(repo):
    log = _lapsed(repo)
    pid = P.current_pid()
    _own_record(log, pid=pid, start=P.proc_start(pid))
    rows = _rows(repo)
    assert rows and not [r for r in rows if _takes_over(r)], rows
    assert "not proven dead" in str(rows), rows


def test_a_lane_with_no_owner_on_record_is_not_taken_over_unasked(repo):
    _lapsed(repo)
    rows = _rows(repo)
    assert rows and not [r for r in rows if _takes_over(r)], rows


def test_a_dead_lane_is_still_offered(repo):
    log = _lapsed(repo, owners='"any"')  # whichever coding agent runs this test
    _own_record(log)
    rows = _rows(repo)
    assert [r for r in rows if _takes_over(r)], rows
