"""Dispatch offers to take over a lapsed lane only when its owner is proven dead
(B-dispatch-recover-owner-alive): a lease that ran out says nothing about the process.

Ports and adapters: none new. The repository is pytest's disposable fixture.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_recovery_owner_scope import LANE, _lapsed, _own_record

from ddflow.adapters import proc as P
from ddflow.api import lifecycle as LC
from ddflow.api.dispatch import dispatch
from ddflow.services import recovery_trigger as RTR


def _rows(repo: Path) -> list[dict]:
    out = dispatch(repo, agent="controller")
    assert out.exit == 0, out.reason
    return [r for r in out.data["actions"] if r.get("item") == "T1"]


def _takes_over(row: dict) -> bool:
    """A row a controller would run by itself."""
    return row["state"] == "actionable"


def _adopt_call(row: dict) -> bool:
    return "--adopt" in str(row.get("next_call")) or "'adopt': True" in str(row.get("next_call"))


def _lane(repo: Path, case: str) -> None:
    """T1 with a lapsed lease whose owner record says ``case``; any coding agent may take a
    dead one over, so that the test does not depend on the agent that runs it."""
    log = _lapsed(repo, owners='"any"')
    if case == "live":
        pid = P.current_pid()
        _own_record(log, pid=pid, start=P.proc_start(pid))
    elif case == "unknown":
        _own_record(log, host="another-host")
    elif case == "older than the claim":
        _own_record(log)
        assert LC.release(repo, "T1", agent=LANE).exit == 0
        assert LC.claim(repo, "T1", agent=LANE).exit == 0
        time.sleep(2.2)
    else:
        _own_record(log)


@pytest.mark.parametrize("case", ["live", "unknown", "older than the claim", "dead"])
def test_dispatch_and_the_recovery_pass_give_the_same_verdict(repo, case):
    _lane(repo, case)
    rows = _rows(repo)
    takes = [r for r in rows if _takes_over(r)]
    assert rows
    if case == "dead":
        assert [r for r in takes if _adopt_call(r)], rows
    else:
        assert not takes and not [r for r in rows if _adopt_call(r)], rows
        reason = {
            "live": "not proven dead",
            "unknown": "not proven dead",
            "older than the claim": "older than the claim",
        }[case]
        assert reason in str(rows), rows
    report = RTR.run_pass(repo, agent="op")
    assert (report["planned"] == ["expire:T1"]) == bool(takes), (report, rows)


def test_a_lane_with_no_owner_on_record_is_not_taken_over_unasked(repo):
    _lapsed(repo)
    rows = _rows(repo)
    assert rows and not [r for r in rows if _takes_over(r) or _adopt_call(r)], rows
