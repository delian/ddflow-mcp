"""SU-upgrade-say: doctor, the session start and the tool results say what `ddflow upgrade` says of a
running MCP server. One judgement (`upgrade_live.servers`), so two surfaces cannot disagree."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from _cli_helpers import run_cli
from test_mcp_soft_upgrade_class import (
    HONOURS,
    IGNORES,
    added,
    kept,
    narrowed,
    proj,  # noqa: F401 -- a fixture
    removed,
    running,
)

from ddflow import api
from ddflow.api import upgrade_live as UL
from ddflow.api.setup import session as SE
from ddflow.mcpshim import stale as ST
from ddflow.surfaces import mcp_upgrade as MU
from ddflow.surfaces.mcp import Server

GOVERNS = ("ddflow/api/upgrade_live.py", "ddflow/surfaces/mcp_upgrade.py")


def record_of(repo):
    return repo / ST.REGISTRY / f"{os.getpid()}.json"


def patch(repo, **change):
    f = record_of(repo)
    f.write_text(json.dumps({**json.loads(f.read_text()), **change}))


def current(repo):
    running(repo, kept(repo, IGNORES))


def told(repo):
    running(repo, kept(repo, HONOURS, added))


def pending(repo):
    running(repo, kept(repo, IGNORES, added))


def broken_list(repo):
    running(repo, kept(repo, IGNORES, removed))


def swapping(repo):
    running(repo, kept(repo, IGNORES))
    patch(repo, stamp="older")


def swap_off(repo):
    running(repo, kept(repo, IGNORES))
    patch(repo, stamp="older", swap=False)


def old_shim(repo):
    running(repo, kept(repo, HONOURS))
    patch(repo, shim="older")


def damaged(repo):
    running(repo, None)
    patch(repo, stamp=7)


CASES = [current, told, pending, broken_list, swapping, swap_off, old_shim, damaged]


def footer(repo, connection="c-1"):
    MU._SAID.clear()
    srv = Server(repo)
    srv.connection = connection
    return MU.footer(srv, 0)


def start(repo):
    return SE._session_start(repo, "", "{}", dry_run=True).data["message"]


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.__name__)
def test_every_surface_gives_the_same_class_and_reason(proj, case):  # noqa: F811
    """The falsifier of the task."""
    case(proj)
    out = api.upgrade(proj, status=True)
    [row] = out.data["servers"]
    line = next(ln for ln in out.data["text"].splitlines() if ln.startswith("  [")).strip()
    notes = [n.strip() for n in api.doctor(proj).data["notes"]]
    begin, foot = start(proj), footer(proj)
    if row["class"] == UL.CURRENT:
        assert not any("running MCP server" in n for n in notes) and foot == ""
    else:
        assert line in notes, "doctor says the line of `ddflow upgrade`"
    restart = row["class"] == UL.HARD
    assert ("1 of 1 running MCP server" in begin) == (row["class"] in (UL.HARD, UL.UNKNOWN))
    assert (UL.TODO[UL.HARD] in foot) == restart
    if restart:
        assert row["why"] in foot and row["why"] in line


def test_the_footer_tells_of_tools_that_wait_for_a_restart(proj):  # noqa: F811
    pending(proj)
    got = footer(proj)
    assert "1 new" in got and "after its agent is restarted" in got


@pytest.mark.parametrize("case", [current, told, swapping, damaged])
def test_the_footer_is_silent_when_nothing_is_asked_of_the_agent(proj, case):  # noqa: F811
    case(proj)
    assert footer(proj) == ""


def test_the_footer_speaks_of_its_own_server_only(proj):  # noqa: F811
    broken_list(proj)
    assert footer(proj, "c-2") == "" and footer(proj, "") == ""
    assert footer(proj)


def test_the_footer_is_said_once_though_each_request_has_a_server_of_its_own(proj):  # noqa: F811
    run_cli(proj, "config", "mcp.stale_check_every_s", "0", "--local")
    broken_list(proj)
    assert footer(proj)
    again = Server(proj)
    again.connection = "c-1"
    assert MU.footer(again, 0) == ""
    running(proj, kept(proj, IGNORES, narrowed))  # another reason is news
    assert MU.footer(again, 0)


@pytest.mark.parametrize(("every", "looks"), [("60", 1), ("0", 4)])
def test_calls_at_the_same_moment_say_it_once(proj, monkeypatch, every, looks):  # noqa: F811
    """A shim's worker runs each request in a thread of its own."""
    run_cli(proj, "config", "mcp.stale_check_every_s", every, "--local")
    broken_list(proj)
    real, seen, gate = MU._server_row, [], threading.Barrier(4)

    def slow(srv):
        seen.append(1)
        time.sleep(0.2)
        return real(srv)

    monkeypatch.setattr(MU, "_server_row", slow)
    MU._SAID.clear()

    def call(_n):
        srv = Server(proj)
        srv.connection = "c-1"
        gate.wait(10)
        return MU.footer(srv, 0)

    with ThreadPoolExecutor(4) as pool:
        said = list(pool.map(call, range(4)))
    assert sum(bool(t) for t in said) == 1 and len(seen) == looks


def test_a_call_that_waited_for_its_turn_still_looks(proj, monkeypatch):  # noqa: F811
    """B73de495eef: the turn is timed when it is taken. A call that read the clock and was then
    overtaken had a time before the other's look, which is less than 0 s ago: it did not look."""
    run_cli(proj, "config", "mcp.stale_check_every_s", "0", "--local")
    seen, turn = [], threading.Lock()
    monkeypatch.setattr(MU, "_server_row", seen.append)
    MU._SAID.clear()
    first, other = Server(proj), Server(proj)
    first.connection = other.connection = "c-1"

    class Overtaken:
        def __enter__(self):
            monkeypatch.setattr(MU, "_SAYING", turn)
            MU.footer(other, 0)
            turn.acquire()

        def __exit__(self, *_exc):
            turn.release()

    monkeypatch.setattr(MU, "_SAYING", Overtaken())
    MU.footer(first, 0)
    assert seen == [other, first]


def test_a_call_run_in_a_process_of_its_own_leaves_the_footer_to_the_next_one(proj):  # noqa: F811
    """A long tool runs in a new process, which cannot know what this connection was told."""
    broken_list(proj)
    msg = {"id": 7, "method": "tools/call", "params": {"name": "ddflow_help", "arguments": {}}}
    job = {"repo": str(proj), "called_from": str(proj), "agent": "", "connection": "c-1"}
    job |= {"controller_client": IGNORES, "msg": msg}
    got = subprocess.run(
        [sys.executable, "-c", "from ddflow.surfaces.mcp import _worker_main as m; m()"],
        input=json.dumps(job), capture_output=True, text=True, timeout=120,
    )  # fmt: skip
    assert '"id": 7' in got.stdout or '"id":7' in got.stdout, got.stderr[-500:]
    assert "ddflow_gone" not in got.stdout
    assert "ddflow_gone" in footer(proj)


def test_the_session_start_tells_of_servers_nobody_looked_at():
    fine = {"pid": 1, "class": UL.CURRENT, "why": "it runs the code on disk"}
    rest = {"pid": 0, "class": UL.UNKNOWN, "why": "3 more running server(s) were not looked at"}
    assert UL.start_line([fine]) == ""
    assert "3 more running server(s) were not looked at" in UL.start_line([fine, rest])
    hard = {"pid": 2, "class": UL.HARD, "why": "old"}
    got = UL.start_line([fine, hard, rest])
    assert "1 of 2" in got and "3 more" in got


def test_a_comparison_that_cannot_be_loaded_breaks_no_surface(proj, monkeypatch):  # noqa: F811
    swapping(proj)

    def broken(_repo):
        raise OSError("no")

    monkeypatch.setattr(UL, "_FACTORY", [broken])
    [row] = UL.servers(proj)
    assert row["class"] == UL.SOFT and "not compared" in row["why"]


def test_what_was_said_is_kept_for_the_connection_served_now_only(proj):  # noqa: F811
    broken_list(proj)
    assert footer(proj)
    other = Server(proj)
    other.connection = "c-2"
    MU.footer(other, 0)
    assert list(MU._SAID) == ["c-2"]


def test_the_session_start_line_has_a_bound_whatever_the_rows():
    rest = [{"pid": 0, "class": UL.UNKNOWN, "why": f"reason {n} " + "x" * 90} for n in range(300)]
    hard = [{"pid": n, "class": UL.HARD, "why": "old"} for n in range(1, 300)]
    assert len(UL.start_line(hard + rest)) < 400


def test_the_footer_looks_at_most_every_so_often(proj, monkeypatch):  # noqa: F811
    broken_list(proj)
    looks = []
    monkeypatch.setattr(MU, "_server_row", lambda srv: looks.append(1))
    MU._SAID.clear()
    for _ in range(5):
        srv = Server(proj)
        srv.connection = "c-1"
        MU.footer(srv, 3600)
    assert len(looks) == 1


def test_with_on_upgrade_off_the_tool_results_say_nothing(proj):  # noqa: F811
    broken_list(proj)
    run_cli(proj, "config", "mcp.on_upgrade", "off", "--local")
    assert footer(proj) == ""


def test_a_real_tool_call_carries_it(proj):  # noqa: F811
    broken_list(proj)
    run_cli(proj, "config", "mcp.stale_check_every_s", "0", "--local")
    MU._SAID.clear()
    srv = Server(proj)
    srv.connection = "c-1"
    out = srv.handle(
        {"id": 1, "method": "tools/call", "params": {"name": "ddflow_help", "arguments": {}}}
    )
    texts = [c["text"] for c in out["result"]["content"]]
    assert sum("ddflow_gone" in t for t in texts) == 1 and "ddflow_gone" in texts[-1]


def test_the_session_start_line_is_one_short_line(proj):  # noqa: F811
    broken_list(proj)
    [line] = [ln for ln in start(proj).splitlines() if "running MCP server" in ln]
    assert len(line) < 220 and "ddflow upgrade --status" in line


def test_a_registry_that_cannot_be_read_fails_no_surface(proj):  # noqa: F811
    (proj / ST.REGISTRY).parent.mkdir(parents=True, exist_ok=True)
    (proj / ST.REGISTRY).write_text("a file where the directory goes")
    assert "could not be read" in "\n".join(api.doctor(proj).data["notes"])
    assert "running MCP server" in start(proj) and footer(proj) == ""


def test_both_doors_hand_the_comparison_in(proj):  # noqa: F811
    broken_list(proj)
    _code, out, _err = run_cli(proj, "doctor")
    assert "ddflow_gone" in out
    call = {"name": "ddflow_doctor", "arguments": {}}
    got = Server(proj).handle({"id": 1, "method": "tools/call", "params": call})
    assert "ddflow_gone" in json.dumps(got)


def test_an_mcp_server_process_hands_the_comparison_in_by_itself(proj):  # noqa: F811
    """A fresh process, as a worker is one: no command line and no test has registered anything."""
    broken_list(proj)
    code = (
        "import sys; from pathlib import Path; from ddflow.surfaces.mcp import Server;"
        "s = Server(Path(sys.argv[1])); s.connection = 'c-1';"
        "print(s.handle({'id': 1, 'method': 'tools/call',"
        " 'params': {'name': 'ddflow_help', 'arguments': {}}}))"
    )
    got = subprocess.run(
        [sys.executable, "-c", code, str(proj)], capture_output=True, text=True, timeout=120
    )
    assert "ddflow_gone" in got.stdout, got.stderr[-500:]
