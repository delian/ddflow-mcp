"""CM-ctl-wiring: which calls register and beat a controller, and which never write one.

The writer is off in the rest of the suite (conftest), so every test here turns it on and
declares its own control session: nothing depends on the harness that runs pytest.
"""

from __future__ import annotations

import json
import time

import pytest
from conftest import run_cli

from ddflow.adapters.fakes.clock import FakeClock
from ddflow.api import controllers as CA
from ddflow.config import Config
from ddflow.infra import paths as PATHS
from ddflow.infra.log import EventLog
from ddflow.services import controllers as CT


@pytest.fixture
def project(repo, monkeypatch):
    monkeypatch.setenv("DDFLOW_CONTROLLERS_RECORD", "on")
    monkeypatch.setenv("DDFLOW_COORDINATOR", "control-east")
    run_cli(repo, "init", agent="lane-a")
    return repo


def _events(repo, prefix="controller."):
    return [e for e in EventLog(repo, "probe").read_all() if e.kind.startswith(prefix)]


def _registry(repo):
    return CT.registry(EventLog(repo, "probe").read_all())


def _write(repo, n=1, agent="lane-a"):
    code, out, err = run_cli(repo, "task", "add", f"T{n}", "--title", f"t{n}", "--globs",
                             f"f{n}.py", agent=agent)  # fmt: skip
    assert code == 0, out + err


def _count(repo) -> int:
    return len(list(EventLog(repo, "probe").read_all()))


def test_a_call_that_wrote_registers_the_controller_once(project):
    _write(project, 1)
    _write(project, 2)
    [ctl] = _registry(project).values()
    assert (ctl.source, ctl.ref, ctl.state, ctl.role) == (
        "declared",
        "control-east",
        "running",
        "control",
    )
    assert ctl.lanes == ("lane-a",)
    assert len(_events(project)) == 1  # the second write is inside the heartbeat window


def test_a_new_lane_of_the_same_session_is_recorded_at_once(project):
    _write(project, 1)
    _write(project, 2, agent="lane-b")
    [ctl] = _registry(project).values()
    assert ctl.lanes == ("lane-a", "lane-b")


def test_read_verbs_append_nothing(project):
    _write(project, 1)
    before = _count(project)
    for argv in (("next",), ("show", "T1"), ("list", "tasks"), ("lanes", "controllers")):
        run_cli(project, *argv, agent="lane-z")
    assert _count(project) == before


def test_a_person_with_no_session_is_no_controller(repo, monkeypatch):
    monkeypatch.setenv("DDFLOW_CONTROLLERS_RECORD", "on")
    monkeypatch.delenv("DDFLOW_COORDINATOR", raising=False)
    monkeypatch.setenv("DDFLOW_LANE_OWNER_SESSIONS_DIR", str(repo / "no-sessions"))
    run_cli(repo, "init", agent="lane-a")
    _write(repo, 1)
    assert _events(repo) == []


def test_the_record_knob_turns_the_writer_off(project, monkeypatch):
    monkeypatch.setenv("DDFLOW_CONTROLLERS_RECORD", "off")
    _write(project, 1)
    assert _events(project) == []


def test_code_of_a_linked_worktree_writes_nothing_to_its_own_primary(project, monkeypatch):
    monkeypatch.setattr(PATHS, "running_from_linked_worktree_against", lambda repo: True)
    log = EventLog(project, "lane-a")
    assert CA.touch(project, log=log, via="test") is None
    assert _events(project) == []


def test_a_call_inside_the_window_does_not_read_the_log(project, monkeypatch):
    _write(project, 1)
    log = EventLog(project, "lane-a")
    CA.touch(project, log=log, via="test")
    monkeypatch.setattr(CT, "beat", lambda *a, **k: pytest.fail("read the log"))
    CA.touch(project, log=log, via="test")


def test_a_heartbeat_window_of_zero_beats_on_every_writing_call(project, monkeypatch):
    monkeypatch.setenv("DDFLOW_CONTROLLERS_HEARTBEAT_S", "0")
    _write(project, 1)
    _write(project, 2)
    assert [e.kind for e in _events(project)] == ["controller.started", "controller.heartbeat"]


def test_the_session_start_hook_registers(project):
    code, out, err = run_cli(project, "hooks", "session-start", agent="lane-a")
    assert code == 0, out + err
    assert [e.kind for e in _events(project)][:1] == ["controller.started"]


def test_retire_ends_ones_own_controller_with_a_redacted_bounded_reason(project, monkeypatch):
    monkeypatch.setenv("DDFLOW_CONTROLLERS_REASON_CHARS", "60")
    _write(project, 1)
    secret = "ghp_" + "a1B2" * 9
    code, out, err = run_cli(project, "lanes", "retire", "--reason",
                             f"done, token {secret} " + "x" * 200, agent="lane-a")  # fmt: skip
    assert code == 0, out + err
    [ended] = [e for e in _events(project) if e.kind == "controller.ended"]
    assert secret not in ended.data["reason"] and len(ended.data["reason"]) <= 60
    [ctl] = _registry(project).values()
    assert ctl.state == "ended"  # retiring is not undone by the call that did it


def test_handoff_names_a_running_successor(project, monkeypatch):
    _write(project, 1)
    [old] = _registry(project)
    monkeypatch.setenv("DDFLOW_COORDINATOR", "control-west")
    _write(project, 2)
    [new] = [c for c in _registry(project) if c != old]
    monkeypatch.setenv("DDFLOW_COORDINATOR", "control-east")
    code, out, err = run_cli(project, "lanes", "handoff", new, "--reason", "rotation",
                             agent="lane-a")  # fmt: skip
    assert code == 0, out + err
    got = _registry(project)[old]
    assert (got.state, got.successor, got.reason) == ("handed_off", new, "rotation")


@pytest.mark.parametrize("to", ["", "C-000000000000", "self"])
def test_handoff_without_another_running_successor_is_refused(project, to):
    _write(project, 1)
    [mine] = _registry(project)
    code, out, err = run_cli(project, "lanes", "handoff", mine if to == "self" else to,
                             agent="lane-a")  # fmt: skip
    assert code == 3, out + err
    assert _registry(project)[mine].state == "running"


def test_the_controllers_view_lists_them_and_marks_ones_own(project):
    _write(project, 1)
    code, out, err = run_cli(project, "lanes", "controllers", agent="lane-a")
    assert code == 0, out + err
    [mine] = _registry(project)
    assert mine in out and "control-east" in out and "mine" in out


def test_a_client_known_only_by_its_mcp_connection_can_see_and_retire_itself(repo, monkeypatch):
    import ddflow.surfaces.cli  # noqa: F401  (registers the command table, as `ddflow mcp` does)
    from ddflow.surfaces.mcp import Server

    monkeypatch.setenv("DDFLOW_CONTROLLERS_RECORD", "on")
    monkeypatch.delenv("DDFLOW_COORDINATOR", raising=False)
    monkeypatch.setenv("DDFLOW_LANE_OWNER_SESSIONS_DIR", str(repo / "no-sessions"))
    run_cli(repo, "init", agent="lane-a")
    srv = Server(repo)

    def call(name, **arguments):
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": name, "arguments": arguments}}  # fmt: skip
        return srv.handle(msg)["result"]["content"][0]["text"]

    call("ddflow_task", action="add", id="T1", title="t", globs="f.py")
    [mine] = _registry(repo).values()
    assert mine.source == "mcp"
    assert "mine" in call("ddflow_lanes", view="controllers")
    call("ddflow_lanes", view="retire", text="done")
    assert _registry(repo)[mine.id].state == "ended"


def test_the_owner_record_of_a_claim_carries_the_controller_id(project):
    _write(project, 1)
    code, out, err = run_cli(project, "claim", "T1", agent="lane-a")
    assert code == 0, out + err
    [mine] = _registry(project)
    owned = _events(project, "lane.owned")
    assert owned and {e.data["controller"] for e in owned} == {mine}


def test_an_owner_record_names_no_controller_while_the_registry_is_off(project, monkeypatch):
    monkeypatch.setenv("DDFLOW_CONTROLLERS_RECORD", "off")
    _write(project, 1)
    code, out, err = run_cli(project, "claim", "T1", agent="lane-a")
    assert code == 0, out + err
    assert {e.data["controller"] for e in _events(project, "lane.owned")} == {""}


def _connection_only(repo, monkeypatch) -> None:
    """A client with no harness session and no declared name: its connection is its identity."""
    import ddflow.surfaces.cli  # noqa: F401  (registers the command table, as `ddflow mcp` does)

    monkeypatch.setenv("DDFLOW_CONTROLLERS_RECORD", "on")
    monkeypatch.delenv("DDFLOW_COORDINATOR", raising=False)
    monkeypatch.setenv("DDFLOW_LANE_OWNER_SESSIONS_DIR", str(repo / "no-sessions"))
    run_cli(repo, "init", agent="lane-a")


def _tool(name, **arguments):
    return {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": name, "arguments": arguments}}  # fmt: skip


def test_a_call_in_an_offload_worker_is_the_connections_controller(repo, monkeypatch):
    from ddflow.surfaces.mcp import Server
    from ddflow.surfaces.mcp._offload import _offload

    _connection_only(repo, monkeypatch)
    srv = Server(repo)
    srv.client_info = {"name": "claude-code"}

    def call(name, **arguments):
        return srv.handle(_tool(name, **arguments))["result"]["content"][0]["text"]

    frames: list = []
    with (repo / ".ddflow" / "config.toml").open("a") as out:
        out.write('[gate.unit_tests]\ncommand = "true"\ncwd = "repo"\n')
    _write(repo, 1)  # a person at a shell: no controller
    assert _events(repo) == []
    gate = _tool("ddflow_gate", action="run", id="T1", gate="unit_tests")
    worker = _offload(srv, gate, frames.append, 0)
    worker.join(120)
    assert _events(repo), frames  # the worker wrote, and so registered a controller
    call("ddflow_task", action="add", id="T2", title="u", globs="g.py")  # the parent writes too
    [mine] = _registry(repo).values()
    assert mine.harness == "claude"
    assert "mine" in call("ddflow_lanes", view="controllers")
    call("ddflow_lanes", view="retire", text="done")
    assert _registry(repo)[mine.id].state == "ended"


def test_a_replaced_shim_worker_keeps_the_connections_controller(repo, monkeypatch):
    from ddflow.api import controllers as api
    from ddflow.surfaces import worker

    _connection_only(repo, monkeypatch)
    conn = {"connection": "shim:one", "client_info": {"name": "claude-code"}}
    handle = worker.server_handler(repo)
    add = _tool("ddflow_task", action="add", id="T1", title="t", globs="f.py")
    handle(conn, add, lambda frame: None)
    # the next request is served by a replacement worker: another process
    monkeypatch.setattr(api, "_connection", lambda: "another-process")
    seen = handle(conn, _tool("ddflow_lanes", view="controllers"), lambda frame: None)
    [mine] = _registry(repo).values()
    assert mine.ref == "shim:one"
    assert "mine" in seen["result"]["content"][0]["text"]


def test_the_shim_names_one_connection_for_all_its_requests(tmp_path):
    from ddflow.mcpshim.shim import Shim

    one, two = Shim(tmp_path, ["unused"]), Shim(tmp_path, ["unused"])
    assert one.conn()["connection"] == one.conn()["connection"] != ""
    assert one.conn()["connection"] != two.conn()["connection"]


def test_a_malformed_throttle_file_is_replaced_not_obeyed(project):
    _write(project, 1)
    [cid] = _registry(project)
    path = project / CA.SIDECAR
    path.write_text(json.dumps({f"{cid} lane-a": 1, "other": []}), encoding="utf-8")
    _write(project, 2)
    stamp, facts = json.loads(path.read_text(encoding="utf-8"))[f"{cid} lane-a"]
    assert stamp > 0 and facts


def test_a_clock_stepped_back_does_not_stall_the_heartbeat(project, monkeypatch):
    _write(project, 1)
    monkeypatch.setattr(CA, "CLOCK", FakeClock(wall=time.time() - 10_000))
    CA.touch(project, agent="lane-a", via="cli")  # in this process, under the stepped clock
    assert [e.kind for e in _events(project)] == ["controller.started", "controller.heartbeat"]


def test_a_handoff_repeated_after_the_successor_left_is_still_a_no_op(project, monkeypatch):
    _write(project, 1)
    [old] = _registry(project)
    monkeypatch.setenv("DDFLOW_COORDINATOR", "control-west")
    _write(project, 2)
    [new] = [c for c in _registry(project) if c != old]
    log = EventLog(project, "lane-a")
    assert CT.hand_off(log, old, new).state == "handed_off"
    CT.end(log, new)
    assert CT.hand_off(log, old, new) is None


def test_a_command_that_wrote_and_then_failed_still_registers(project):
    cfg = Config.load(project)
    log = EventLog(project, "lane-a")
    with pytest.raises(RuntimeError), CA.beating(project, cfg, log):
        log.append("session.note", "s", {"text": "x"})
        raise RuntimeError("after the write")
    assert len(_registry(project)) == 1


def test_the_throttle_file_is_local_state_under_ddflow(project):
    _write(project, 1)
    assert (project / ".ddflow" / "local" / "controllers.json").is_file()
    assert not (project / "local").exists()


def test_an_evicted_throttle_entry_does_not_append_again(project, monkeypatch):
    monkeypatch.setattr(CA, "_SIDECAR_KEPT", 1)
    for lane in ("lane-a", "lane-b", "lane-a", "lane-b"):
        CA.touch(project, agent=lane, via="cli")
    before = len(_events(project))
    CA.touch(project, agent="lane-a", via="cli")  # its entry was evicted: the log decides
    assert len(_events(project)) == before


def test_a_registry_that_cannot_be_written_never_fails_the_caller(project, monkeypatch):
    def boom(*a, **k):
        raise OSError("read-only store")

    monkeypatch.setattr(CT, "beat", boom)
    assert CA.touch(project, agent="lane-a", via="session-start") is None


def test_an_unwritable_throttle_file_does_not_fail_the_command(project):
    (project / CA.SIDECAR).mkdir(parents=True)
    _write(project, 1)  # asserts exit 0
    assert len(_registry(project)) == 1


def test_the_worker_role_is_recorded(project, monkeypatch):
    monkeypatch.setenv("DDFLOW_CONTROLLERS_ROLE", "worker")
    _write(project, 1)
    assert [c.role for c in _registry(project).values()] == ["worker"]


def test_a_full_record_takes_a_new_lane_only_with_a_due_heartbeat(project, monkeypatch):
    monkeypatch.setenv("DDFLOW_CONTROLLERS_LANES_KEPT", "1")
    _write(project, 1)
    _write(project, 2, agent="lane-b")
    assert [c.lanes for c in _registry(project).values()] == [("lane-a",)]


def test_a_retire_that_cannot_rewrite_the_throttle_file_still_succeeds(project):
    _write(project, 1)
    [mine] = _registry(project)
    path = project / CA.SIDECAR
    path.unlink()
    path.mkdir()
    code, out, err = run_cli(project, "lanes", "retire", agent="lane-a")
    assert code == 0, out + err
    assert _registry(project)[mine].state == "ended"
