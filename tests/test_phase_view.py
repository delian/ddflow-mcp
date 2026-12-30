"""Phase progress ready counts, task expansion, and status through the existing views."""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from conftest import run_cli
from helpers import rpc_call, tool_json

OK = 0
NOTHING = 2
REFUSED = 3


def _phase(repo: Path, pid: str, title: str, *extra: str) -> None:
    assert run_cli(repo, "phase", "add", pid, "--title", title, *extra)[0] == OK


def _task(repo: Path, tid: str, phase: str, title: str, globs: str, *extra: str) -> None:
    code, out, err = run_cli(
        repo, "task", "add", tid, "--phase", phase, "--title", title, "--globs", globs, *extra
    )
    assert code == OK, out + err


def _json(code: int, out: str, err: str = "") -> dict:
    assert code == OK, out + err
    return json.loads(out)


def _phase_rows(repo: Path) -> dict[str, dict]:
    return {r["id"]: r for r in _json(*run_cli(repo, "phase", "list", "--json"))["rows"]}


def test_phase_list_ready_is_the_uncapped_runnable_count(repo: Path):
    run_cli(repo, "init")
    assert run_cli(repo, "config", "--set", "schedule.parallel", "fixed")[0] == OK
    assert run_cli(repo, "config", "--set", "schedule.max_parallel_tasks", "1")[0] == OK
    _phase(repo, "P1", "Core")
    _task(repo, "P1.T1", "P1", "one", "a/*")
    _task(repo, "P1.T2", "P1", "two", "b/*")

    row = _phase_rows(repo)["P1"]

    # One task is offered and the other is cap-held; both are ready work, neither blocked.
    assert (row["done"], row["ready"], row["total"]) == (0, 2, 2)
    code, out, err = run_cli(repo, "phase", "list")
    assert code == OK, err
    assert "0/2" in out and "ready 2" in out


def test_same_plan_overlap_is_a_blocked_conflict_not_uncapped_ready(repo: Path):
    from ddflow.api.viewers import phase_status

    run_cli(repo, "init")
    _phase(repo, "P1", "Core")
    _task(repo, "P1.T1", "P1", "offered", "shared/*")
    _task(repo, "P1.T2", "P1", "overlapped", "shared/*")

    offered = _json(*run_cli(repo, "next", "--phase", "P1", "--json"))
    assert len(offered["ready"]) == 1
    assert _phase_rows(repo)["P1"]["ready"] == 1
    row = phase_status(repo, "P1").data["phases"][0]
    # Unlike a cap, a same-plan glob conflict means the items are not independent ready work.
    assert (row["ready"], row["blocked"], row["next_blocking_dep"]) == (1, 1, "")


def test_phase_ready_and_blocked_counts_respect_inherited_phase_needs(repo: Path):
    run_cli(repo, "init")
    _phase(repo, "P1", "Upstream")
    _task(repo, "P1.T1", "P1", "prereq", "a/*")
    _phase(repo, "P2", "Downstream", "--needs", "P1", "--needs-apply", "tasks")
    _task(repo, "P2.T1", "P2", "child", "b/*")

    rows = _phase_rows(repo)

    assert rows["P1"]["ready"] == 1
    assert rows["P2"]["ready"] == 0


def test_phase_list_tasks_expands_only_one_phase_with_inline_needs(repo: Path):
    run_cli(repo, "init")
    _phase(repo, "P1", "Core")
    _phase(repo, "P2", "Other")
    _task(repo, "P1.T2", "P1", "free", "b/*")
    _task(repo, "P1.T1", "P1", "dep", "a/*", "--needs", "P1.T2")
    _task(repo, "P2.T1", "P2", "elsewhere", "c/*")

    body = _json(*run_cli(repo, "phase", "list", "--tasks", "P1", "--json"))
    by_id = {r["id"]: r for r in body["rows"]}
    assert set(by_id) == {"P1.T1", "P1.T2"}
    assert by_id["P1.T1"]["needs"] == ["P1.T2"]
    assert by_id["P1.T2"]["needs"] == []
    filtered = _json(*run_cli(repo, "phase", "list", "--tasks", "P1", "--match", "free", "--json"))
    assert [r["id"] for r in filtered["rows"]] == ["P1.T2"]

    code, out, err = run_cli(repo, "phase", "list", "--tasks", "P1")
    assert code == OK, err
    assert "P1.T1" in out and "needs: P1.T2" in out and "P2.T1" not in out


def test_phase_task_expansion_keeps_the_generic_cut_notice(repo: Path):
    run_cli(repo, "init")
    _phase(repo, "P1", "Core")
    _task(repo, "P1.T1", "P1", "one", "a/*")
    _task(repo, "P1.T2", "P1", "two", "b/*")

    code, out, err = run_cli(repo, "phase", "list", "--tasks", "P1", "--limit", "1")
    assert code == OK, err
    assert "showing 1 of 2" in out
    body = _json(*run_cli(repo, "phase", "list", "--tasks", "P1", "--limit", "1", "--json"))
    assert (body["shown"], body["total"], body["next"]) == (1, 2, 1)


def test_empty_dependent_phase_still_names_its_ready_upstream(repo: Path):
    from ddflow.api.viewers import phase_status

    run_cli(repo, "init")
    _phase(repo, "P-up", "Upstream")
    _task(repo, "P-up.T1", "P-up", "prereq", "a/*")
    _phase(repo, "P-down", "Empty downstream", "--needs", "P-up")

    offered = _json(*run_cli(repo, "next", "--phase", "P-down", "--json"))["blocking_deps"]
    row = phase_status(repo, "P-down").data["phases"][0]
    assert [r["id"] for r in offered] == ["P-up.T1"]
    assert (row["ready"], row["total"], row["blocked"], row["next_blocking_dep"]) == (
        0,
        0,
        0,
        "P-up.T1",
    )


def test_phase_status_matches_next_for_a_blocked_phase(repo: Path):
    run_cli(repo, "init")
    _phase(repo, "P1", "Upstream")
    _task(repo, "P1.T1", "P1", "prereq", "a/*")
    _phase(repo, "P2", "Downstream", "--needs", "P1", "--needs-apply", "tasks")
    _task(repo, "P2.T1", "P2", "child", "b/*")

    row = _json(*run_cli(repo, "phase", "status", "P2", "--json"))["phases"][0]
    next_body = _json(*run_cli(repo, "next", "--phase", "P2", "--json"))

    assert {
        "id": "P2",
        "name": "Downstream",
        "state": "open",
        "done": 0,
        "ready": 0,
        "total": 1,
        "blocked": 1,
        "next_blocking_dep": "P1.T1",
    } == row
    assert [r["id"] for r in next_body["blocking_deps"]] == [row["next_blocking_dep"]]

    code, out, err = run_cli(repo, "phase", "status", "P2")
    assert code == OK, err
    assert "Downstream" in out and "blocked 1" in out and "next P1.T1" in out


def test_phase_status_all_and_selector_refusals(repo: Path):
    run_cli(repo, "init")
    code, out, err = run_cli(repo, "phase", "status", "--all", "--json")
    empty = json.loads(out)
    assert code == NOTHING, (out, err)
    assert empty["phases"] == [] and empty["total"] == 0 and empty["reason"]

    _phase(repo, "P1", "Core")
    _phase(repo, "P2", "Later")

    body = _json(*run_cli(repo, "phase", "status", "--all", "--json"))
    assert {r["id"] for r in body["phases"]} == {"P1", "P2"}
    assert body["total"] == 2
    for args in ((), ("P1", "--all"), ("NOPE",)):
        code, out, err = run_cli(repo, "phase", "status", *args, "--json")
        assert code == REFUSED, (args, out, err)
        assert json.loads(out)["reason"]


def test_phase_status_does_not_lose_an_older_phase_beyond_the_list_cap(repo: Path):
    from ddflow.api.viewers import phase_status
    from ddflow.infra.log import EventLog

    run_cli(repo, "init")
    log = EventLog(repo, "seed")
    for number in range(1001):
        pid = f"P{number:04}"
        log.append("phase.added", pid, {"title": f"Phase {number}"})

    out = phase_status(repo, "P0000")
    assert out.exit == OK
    assert out.data["phases"][0]["name"] == "Phase 0"


def test_mcp_expansion_reuses_list_and_status_is_only_a_view_action(repo: Path, monkeypatch):
    from ddflow.surfaces.mcp import Server
    from ddflow.surfaces.tools import TOOLS
    from ddflow.surfaces.tools.families import FAMILIES, HOT_SINGLES

    run_cli(repo, "init")
    _phase(repo, "P1", "Core")
    _task(repo, "P1.T2", "P1", "free", "b/*")
    _task(repo, "P1.T1", "P1", "dep", "a/*", "--needs", "P1.T2")

    expanded = tool_json(
        rpc_call(Server(repo), "ddflow_view", action="list", kind="task", phase="P1")
    )
    assert {r["id"] for r in expanded["rows"]} == {"P1.T1", "P1.T2"}
    assert next(r for r in expanded["rows"] if r["id"] == "P1.T1")["needs"] == ["P1.T2"]
    status = tool_json(rpc_call(Server(repo), "ddflow_view", action="phase_status", id="P1"))
    assert status["phases"][0]["id"] == "P1"
    assert status["phases"][0]["ready"] == 1

    for profile in ("lean", "families"):
        monkeypatch.setenv("DDFLOW_MCP_TOOLS", profile)
        listed = Server(repo).handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = {tool["name"] for tool in listed["result"]["tools"]}
        assert "ddflow_phase_status" not in names and "ddflow_view" in names
    assert FAMILIES["ddflow_view"].members["phase_status"] == "ddflow_phase_status"
    assert "ddflow_phase_status" not in HOT_SINGLES
    assert len(HOT_SINGLES) == 9  # main's count: this change adds no always-listed tool
    assert "ddflow_phase_status" not in {
        e["name"]
        for e in __import__(
            "ddflow.surfaces.tools.family_schema", fromlist=["family_listing"]
        ).family_listing()
    }
    assert "tasks" not in TOOLS["ddflow_list"]["properties"]


def test_phase_view_adds_no_always_listed_tool_and_stays_within_measured_budget():
    import ddflow.surfaces.mcp  # noqa: F401  # it adds arguments: without it the list is too short
    from ddflow.surfaces.registry import properties_schema
    from ddflow.surfaces.tools import TOOLS
    from ddflow.surfaces.tools import family_schema as FS
    from ddflow.surfaces.tools.families import HOT_SINGLES

    def flat(tool):
        return {
            "name": tool,
            "description": TOOLS[tool]["description"],
            "inputSchema": properties_schema(FS.member_props(tool)),
        }

    listing = FS.family_listing()
    view = next(e for e in listing if e["name"] == "ddflow_view")
    assert "severity" in view["inputSchema"]["properties"], "not the list of a real server"
    families = sum(len(json.dumps(e, separators=(",", ":")).encode()) for e in listing)
    singles = sum(len(json.dumps(flat(t), separators=(",", ":")).encode()) for t in HOT_SINGLES)
    # Main measured 59,047 before this action; 353 bytes covered its listing delta and slack.
    # Raised 59,400 -> 59,700 when main measured 59,624 (D-phase-view-budget-59700), and to 60,000
    # when the list of a real server was measured, 59,917 (operator, Q644707281c).
    assert families + singles <= 60_000
    assert "ddflow_phase_status" not in HOT_SINGLES
    assert len(HOT_SINGLES) == 9  # main's count: this change adds no always-listed tool


def test_phase_status_all_computes_blocking_dependencies_in_one_batch(repo: Path, monkeypatch):
    from ddflow.api.viewers import phase_status
    from ddflow.core import schedule as S

    run_cli(repo, "init")
    _phase(repo, "P-up", "Upstream")
    _task(repo, "P-up.T1", "P-up", "prereq", "a/*")
    for name in ("P1", "P2", "P3"):
        _phase(repo, name, name, "--needs", "P-up", "--needs-apply", "tasks")
        _task(repo, f"{name}.T1", name, "blocked", f"{name}/*")
    calls = []

    def counted(*args, **kwargs):
        calls.append((args, kwargs))
        return S.blocking_dependencies(*args, **kwargs)

    monkeypatch.setattr("ddflow.api.viewers.blocking_dependencies", counted, raising=False)
    out = phase_status(repo, all_phases=True)
    assert out.exit == OK

    assert len(calls) == 1
    blocked = [row for row in out.data["phases"] if row["id"] != "P-up"]
    assert [row["next_blocking_dep"] for row in blocked] == ["P-up.T1"] * 3


def test_phase_list_loads_one_snapshot_with_agent(repo: Path, monkeypatch):
    from ddflow.api import viewers as AV

    run_cli(repo, "init")
    _phase(repo, "P1", "Core")
    _task(repo, "P1.T1", "P1", "one", "a/*")
    calls = 0
    seen: list[tuple] = []
    real_load = AV._load

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        seen.append((args, kwargs))
        return real_load(*args, **kwargs)

    monkeypatch.setattr(AV, "_load", counted)
    out = AV.view_read(repo, "phase", requested_agent="holder")
    assert out.exit == OK
    assert calls == 1
    args, kwargs = seen[0]
    assert "holder" in args[1:] or "holder" in kwargs.values(), seen


def test_status_shares_one_supplied_clock_for_tally_and_upstream(repo: Path, monkeypatch):
    from ddflow.api import viewers as AV

    run_cli(repo, "init")
    _phase(repo, "P-up", "Upstream")
    _task(repo, "P-up.T1", "P-up", "prereq", "a/*")
    _phase(repo, "P1", "Downstream", "--needs", "P-up", "--needs-apply", "tasks")
    _task(repo, "P1.T1", "P1", "blocked", "b/*")
    seen = {}
    real_tally = AV.V.phase_view_tally
    real_upstream = AV.blocking_dependencies

    def tally(*args, **kwargs):
        seen["tally"] = kwargs["now"]
        return real_tally(*args, **kwargs)

    def upstream(*args, **kwargs):
        seen["upstream"] = kwargs["now"]
        return real_upstream(*args, **kwargs)

    monkeypatch.setattr(AV.V, "phase_view_tally", tally)
    monkeypatch.setattr(AV, "blocking_dependencies", upstream)
    out = AV.phase_status(repo, all_phases=True, now=123456.0)
    assert out.exit == OK
    assert seen == {"tally": 123456.0, "upstream": 123456.0}


def test_declared_lease_alias_uses_canonical_identity_everywhere(repo: Path):
    from ddflow.api.viewers import phase_status
    from ddflow.surfaces.tools import TOOLS

    run_cli(repo, "init")
    _phase(repo, "P1", "Core")
    _task(repo, "P1.T1", "P1", "held", "shared/*")
    _task(repo, "P1.T2", "P1", "free for the holder", "shared/*")
    assert run_cli(repo, "claim", "P1.T1", "--no-worktree", agent="lane-a")[0] == OK
    code, out, err = run_cli(
        repo, "identify", "--alias", "shell-a", "--item", "P1.T1", agent="lane-a"
    )
    assert code == OK, out + err

    offered = _json(*run_cli(repo, "next", "--phase", "P1", "--json", agent="shell-a"))
    assert [r["id"] for r in offered["ready"]] == ["P1.T2"]
    listed = _json(*run_cli(repo, "phase", "list", "--json", agent="shell-a"))["rows"][0]
    mcp = TOOLS["ddflow_list"]["api"](repo, {"kind": "phase"}, "shell-a").data["rows"][0]
    status = phase_status(repo, "P1", agent="shell-a").data["phases"][0]

    assert listed["ready"] == mcp["ready"] == status["ready"] == 1


def test_ready_count_uses_the_callers_agent_on_cli_and_mcp(repo: Path):
    from ddflow.surfaces.tools import TOOLS

    run_cli(repo, "init")
    _phase(repo, "P1", "Core")
    _task(repo, "P1.T1", "P1", "held", "shared/*")
    _task(repo, "P1.T2", "P1", "free for the holder", "shared/*")
    assert run_cli(repo, "claim", "P1.T1", "--no-worktree", agent="holder")[0] == OK
    offered = _json(*run_cli(repo, "next", "--phase", "P1", "--json", agent="holder"))
    assert [r["id"] for r in offered["ready"]] == ["P1.T2"]

    listed = _json(*run_cli(repo, "phase", "list", "--json", agent="holder"))["rows"][0]
    status = TOOLS["ddflow_phase_status"]["api"](repo, {"id": "P1"}, "holder").data["phases"][0]
    mcp = TOOLS["ddflow_list"]["api"](repo, {"kind": "phase"}, "holder").data["rows"][0]

    # The holder's own overlapping lease does not block T2; an anonymous tally wrongly does.
    assert listed["ready"] == status["ready"] == mcp["ready"] == 1


def test_phase_list_plans_each_listed_phase_once(repo: Path, monkeypatch):
    from ddflow.api import view_read
    from ddflow.services import viewers as V

    run_cli(repo, "init")
    _phase(repo, "P1", "Core")
    _phase(repo, "P2", "Other")
    _task(repo, "P1.T1", "P1", "one", "a/*")
    _task(repo, "P2.T1", "P2", "two", "b/*")
    calls = 0
    real_plan = V.plan

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_plan(*args, **kwargs)

    monkeypatch.setattr(V, "plan", counted)
    out = view_read(repo, "phase")
    assert out.exit == OK
    assert calls == 2  # one `next --phase` style plan per listed phase, no more


def test_phase_ready_agrees_with_next_phase_across_phases(repo: Path):
    """Operator decision 2026-12-10: a glob conflict with ANOTHER phase's task does not hide
    ready work; each phase reads as `ddflow next --phase P` plans it."""
    run_cli(repo, "init")
    _phase(repo, "P1", "one")
    _phase(repo, "P2", "two")
    _task(repo, "A", "P1", "alpha thing", "shared/*")
    _task(repo, "B", "P2", "omega widget", "shared/*")

    rows = _phase_rows(repo)
    for pid in ("P1", "P2"):
        offered = _json(*run_cli(repo, "next", "--phase", pid, "--json"))["ready"]
        assert rows[pid]["ready"] == len(offered) == 1, (pid, rows[pid], offered)
