"""Ownership falls back to the declared coordinator for either claim surface."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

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
    sessions = tmp_path / "empty-sessions"
    sessions.mkdir()
    monkeypatch.setenv("DDFLOW_LANE_OWNER_SESSIONS_DIR", str(sessions))
    monkeypatch.delenv("DDFLOW_COORDINATOR", raising=False)
    for name in (*HR.session_pid_vars(), *HR.session_env_vars()):
        monkeypatch.delenv(name, raising=False)
    return sessions


def _add_task(repo):
    assert run_cli(repo, "init")[0] == 0
    assert run_cli(repo, "task", "add", "T1", "--title", "fixture", "--globs", "work.py")[0] == 0


def _row(repo, lane):
    code, out, err = run_cli(repo, "--json", "lanes", "owners")
    assert code == 0, out + err
    return next(row for row in json.loads(out)["owners"]["rows"] if row["lane"] == lane)


def test_pid_one_launcher_uses_declaring_process_evidence(monkeypatch):
    """Bc4d38c8ead: a PID-1 launcher must not erase the declaration's owner."""
    monkeypatch.setattr(P, "parent_pid", lambda: 1)

    instance = PO.declared_parent("control-east")

    assert isinstance(instance, PO.DeclaredParent)
    assert instance.session == "control-east"
    assert instance.pid == P.current_pid()
    assert instance.start == PO.proc_start(instance.pid)
    assert instance.start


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


def test_repeated_adoption_by_the_same_declared_owner_writes_nothing(
    repo, monkeypatch, undiscoverable_harness
):
    if not (PO.proc_start(P.current_pid()) and PO.pid_namespace()):
        pytest.skip("requires observable process start time and namespace")
    _add_task(repo)
    monkeypatch.setenv("DDFLOW_COORDINATOR", "control-east")
    code, out, err = run_cli(repo, "claim", "T1", "--no-worktree", agent="delivery-lane")
    assert code == 0, out + err

    code, out, err = run_cli(repo, "lanes", "adopt", "delivery-lane", "--epoch", "1")

    assert code == 0, out + err
    records = [event.data for event in EventLog(repo).read_all() if event.kind == "lane.owned"]
    assert [record["epoch"] for record in records] == [1]
    assert records[0]["pidns"] == ""
    assert records[0]["launch_parent_pidns"] == PO.pid_namespace()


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


def test_an_exited_claim_launcher_does_not_make_live_work_adoptable(
    repo, monkeypatch, undiscoverable_harness
):
    if not PO.proc_start(P.current_pid()):
        pytest.skip("requires observable process start times")
    _add_task(repo)
    monkeypatch.setenv("DDFLOW_COORDINATOR", "control-east")
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])}
    launcher = "import subprocess\nimport sys\nraise SystemExit(subprocess.call(sys.argv[1:]))"
    command = [
        sys.executable,
        "-c",
        launcher,
        sys.executable,
        "-m",
        "ddflow",
        "--repo",
        str(repo),
        "--agent",
        "delivery-lane",
        "claim",
        "T1",
        "--no-worktree",
    ]
    claimed = subprocess.run(
        command, cwd=repo, env=env, capture_output=True, text=True, timeout=120
    )
    assert claimed.returncode == 0, claimed.stdout + claimed.stderr
    assert run_cli(repo, "heartbeat", "T1", agent="delivery-lane")[0] == 0

    monkeypatch.setenv("DDFLOW_COORDINATOR", "control-west")
    row = _row(repo, "delivery-lane")
    assert (row["class"], row["decided"]) == ("peer", False)
    code, out, err = run_cli(repo, "lanes", "adopt", "delivery-lane", "--epoch", "1")
    assert code == 3 and "launch parent" in out + err
    owner = OW.latest(EventLog(repo).read_all())["delivery-lane"]
    assert (owner.epoch, owner.launch_parent, owner.pidns) == (1, True, "")


def test_late_discovery_keeps_the_declared_coordinator_for_the_same_process(
    repo, monkeypatch, undiscoverable_harness
):
    pid = P.current_pid()
    start = PO.proc_start(pid)
    if not start:
        pytest.skip("requires observable process start times")
    _add_task(repo)
    monkeypatch.setenv("DDFLOW_COORDINATOR", "control-east")
    assert run_cli(repo, "claim", "T1", "--no-worktree", agent="delivery-lane")[0] == 0
    session = undiscoverable_harness / f"{pid}.json"
    session.write_text(
        json.dumps({"sessionId": "native-session", "procStart": start}), encoding="utf-8"
    )

    row = _row(repo, "delivery-lane")

    assert (row["class"], row["epoch"], row["session"]) == ("mine", 1, "control-east")
    assert run_cli(repo, "claim", "T1", "--no-worktree", agent="delivery-lane")[0] == 0
    owner = OW.latest(EventLog(repo).read_all())["delivery-lane"]
    assert (owner.epoch, owner.session, owner.launch_parent) == (1, "control-east", False)


def test_lost_discovery_does_not_downgrade_verified_owner(
    repo, monkeypatch, undiscoverable_harness
):
    """B3724a49b86: transient discovery loss must not weaken verified ownership."""
    pid = P.current_pid()
    start = PO.proc_start(pid)
    if not start:
        pytest.skip("requires observable process start times")
    _add_task(repo)
    monkeypatch.setenv("DDFLOW_COORDINATOR", "control-east")
    assert run_cli(repo, "claim", "T1", "--no-worktree", agent="delivery-lane")[0] == 0
    native = undiscoverable_harness / f"{pid}.json"
    native.write_text(
        json.dumps({"sessionId": "native-session", "procStart": start}), encoding="utf-8"
    )
    assert run_cli(repo, "claim", "T1", "--no-worktree", agent="delivery-lane")[0] == 0
    before = [event.data for event in EventLog(repo).read_all() if event.kind == "lane.owned"]
    assert before[-1]["session"] == "control-east"
    assert before[-1]["pidns"] == PO.pid_namespace()
    assert not before[-1].get("launch_parent", False)

    native.unlink()
    # Bd11bad4fe7: a granted dated claim must retain the stronger native process proof.
    code, out, err = run_cli(repo, "claim", "T1", "--no-worktree", agent="delivery-lane")
    assert code == 0, out + err
    records = [event.data for event in EventLog(repo).read_all() if event.kind == "lane.owned"]
    assert len(records) == len(before) + 1
    verified = records[-1]
    for field in ("session", "boot_id", "pidns", "host", "pid", "start", "epoch"):
        assert verified[field] == before[-1][field]
    assert not verified.get("launch_parent", False)

    code, out, err = run_cli(repo, "lanes", "adopt", "delivery-lane", "--epoch", "1")

    assert code == 0, out + err
    records = [event.data for event in EventLog(repo).read_all() if event.kind == "lane.owned"]
    assert records == [*before, verified]


@pytest.mark.parametrize("record_on_claim", [True, False])
def test_doctor_names_unowned_lanes_with_unfinished_leases(
    repo, undiscoverable_harness, record_on_claim
):
    _add_task(repo)
    if not record_on_claim:
        cfgfile = repo / ".ddflow" / "config.toml"
        cfgfile.write_text(cfgfile.read_text() + "\n[lane_owner]\nrecord_on_claim = false\n")
    code, out, err = run_cli(repo, "claim", "T1", "--no-worktree", agent="unparented-lane")
    assert code == 0, out + err

    notes = doctor(repo).data["notes"]

    assert any("unparented-lane" in note and "DDFLOW_COORDINATOR" in note for note in notes)
    assert OW.latest(EventLog(repo).read_all()) == {}
