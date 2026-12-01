"""Ownership falls back to the declared coordinator for either claim surface."""

from __future__ import annotations

import json

import pytest
from _cli_helpers import run_cli
from helpers import rpc_call

from ddflow.adapters import proc as P
from ddflow.api import doctor
from ddflow.infra import procowner as PO
from ddflow.infra.log import EventLog
from ddflow.services import harnessreg as HR
from ddflow.services.lanes import owner as OW
from ddflow.surfaces.mcp import Server


@pytest.fixture
def undiscoverable_harness(monkeypatch, tmp_path):
    monkeypatch.setenv("DDFLOW_LANE_OWNER_SESSIONS_DIR", str(tmp_path / "empty-sessions"))
    monkeypatch.delenv("DDFLOW_COORDINATOR", raising=False)
    for name in (*HR.session_pid_vars(), *HR.session_env_vars()):
        monkeypatch.delenv(name, raising=False)


def _add_task(repo):
    assert run_cli(repo, "init")[0] == 0
    assert run_cli(repo, "task", "add", "T1", "--title", "fixture", "--globs", "work.py")[0] == 0


def _row(repo, lane):
    code, out, err = run_cli(repo, "--json", "lanes", "owners")
    assert code == 0, out + err
    return next(row for row in json.loads(out)["owners"]["rows"] if row["lane"] == lane)


def test_a_claim_uses_its_declared_coordinator_and_launch_parent(
    repo, monkeypatch, undiscoverable_harness
):
    pid = P.current_pid()
    start = PO.proc_start(pid)
    if not start:
        pytest.skip("requires observable process start times")
    _add_task(repo)
    monkeypatch.setenv("DDFLOW_COORDINATOR", "control-east")

    code, out, err = run_cli(repo, "claim", "T1", "--no-worktree", agent="delivery-lane")

    assert code == 0, out + err
    owner = OW.latest(EventLog(repo).read_all())["delivery-lane"]
    assert (owner.session, owner.pid, owner.start, owner.epoch) == ("control-east", pid, start, 1)
    assert _row(repo, "delivery-lane")["class"] == "mine"
    monkeypatch.setenv("DDFLOW_COORDINATOR", "control-west")
    assert _row(repo, "delivery-lane")["class"] == "peer"


def test_as_agent_records_the_subagent_lane_under_the_server_coordinator(
    repo, monkeypatch, undiscoverable_harness
):
    pid = P.current_pid()
    if not PO.proc_start(pid):
        pytest.skip("requires observable process start times")
    _add_task(repo)
    monkeypatch.setattr(P, "parent_pid", lambda: pid)
    monkeypatch.setenv("DDFLOW_COORDINATOR", "controller")
    server = Server(repo, agent="server-agent")

    result = rpc_call(server, "ddflow_claim", id="T1", as_agent="worker-agent", no_worktree=True)

    assert result["_meta"]["exit"] == 0, result
    events = EventLog(repo).read_all()
    owners = OW.latest(events)
    assert set(owners) == {"worker-agent"}
    assert (owners["worker-agent"].session, owners["worker-agent"].pid) == ("controller", pid)
    lease = next(event for event in events if event.kind == "lease.acquired")
    assert (lease.data["holder"], lease.data["session"]) == ("worker-agent", "controller")
    assert server.agent == "server-agent"


def test_doctor_names_unowned_lanes_with_unfinished_leases(repo, undiscoverable_harness):
    _add_task(repo)
    code, out, err = run_cli(repo, "claim", "T1", "--no-worktree", agent="unparented-lane")
    assert code == 0, out + err

    notes = doctor(repo).data["notes"]

    assert any("unparented-lane" in note and "DDFLOW_COORDINATOR" in note for note in notes)
    assert OW.latest(EventLog(repo).read_all()) == {}
