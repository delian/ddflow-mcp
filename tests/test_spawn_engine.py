"""P-spawn.engine: ONE call that dispatches a worker: `ddflow spawn --worker W --item I [--task T]`.

No `--plan` and no `--run`: ddflow plans the worker (services.spawn.plan) and ACTS on the plan's
first usable route (services.spawn.choose). The supervised `run` route is started at once (claim,
worktree, lane, detached supervisor) and the lane id returned; any other route returns the plan's
exact instruction for the caller (nothing started, said so). `--blocking` waits for the lane (only
when spawn.allow_blocking is on). Only the FAKE agent runs: no real agent, no model, no network.
"""

from __future__ import annotations

# ruff: noqa: F811  (proj is the fixture imported from test_spawn_run)
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _cli_helpers import run_cli
from _wait import scaled, wait_until
from test_spawn_run import _cfg, _clean_env, _stop_all, proj  # noqa: F401  (proj: the approved-template project)

from ddflow.services.lanes import registry as REG
from ddflow.services.spawn import choose as CH


def spawn(repo: Path, *argv: str):
    code, out, err = run_cli(repo, "--json", "spawn", *argv)
    return code, (json.loads(out) if out.strip().startswith("{") else {}), out + err


# --- the pure choice --------------------------------------------------------------------------


def test_the_choice_runs_a_run_route_and_instructs_every_other():
    run = {"route": "run", "ready": True, "refused": [], "run": {"call": {"argv": ["x"]}}}
    assert CH.choose(run).action == CH.START
    for route in ("process", "native", "manual"):
        got = CH.choose({"route": route, "ready": True, "refused": [], "run": {"call": None}})
        assert got.action == CH.INSTRUCT and route in got.why
    refused = CH.choose({"route": "", "ready": False, "refused": [{"code": "x"}], "run": {}})
    assert refused.action == CH.REFUSE


def test_blocking_is_refused_unless_the_knob_allows_it():
    got = CH.choose(
        {"route": "run", "ready": True, "refused": [], "run": {"call": {"argv": ["x"]}}},
        blocking=True,
        allow_blocking=False,
    )
    assert got.action == CH.REFUSE and "spawn.allow_blocking" in got.why


# --- the surfaces, with the fake agent --------------------------------------------------------


def test_one_call_starts_the_supervised_lane_and_returns_its_id(proj):
    code, got, raw = spawn(proj, "--worker", "claude", "--master", "kilo", "--item", "X-1")
    assert code == 0, raw
    lane = got["lane"]["id"]
    assert lane and REG.read(proj, lane) is not None
    assert got["plan"]["route"] == "run" and got["engine"]["action"] == "start"
    assert REG.read(proj, lane).master  # the parent the ledger records


def test_without_spawn_enabled_the_call_instructs_and_starts_nothing(proj):
    _cfg(proj, enabled=False)
    code, got, raw = spawn(
        proj, "--worker", "claude", "--master", "kilo", "--model", "m", "--item", "X-1"
    )
    assert code == 0, raw
    assert got["engine"]["action"] == "instruct" and got["plan"]["route"] == "process"
    assert REG.entries(proj) == [] and "nothing was started" in got["text"]


def test_a_refused_plan_is_refused_with_its_next_calls(proj):
    _cfg(proj, enabled=False)
    code, _got, raw = spawn(proj, "--worker", "claude", "--master", "kilo", "--item", "X-1")
    assert code == 3 and "model_hidden" in raw
    assert _got["engine"]["action"] == "refuse" and _got["engine"]["why"]
    assert REG.entries(proj) == []


def test_blocking_waits_for_the_lane_when_allowed(proj):
    _cfg(proj, allow_blocking=True, wait_timeout_s=60)
    code, got, raw = spawn(
        proj,
        "--worker",
        "claude",
        "--master",
        "kilo",
        "--item",
        "X-1",
        "--blocking",
        "--timeout",
        "2",
    )
    assert code == 2, raw  # the fake hangs on purpose: the bounded wait times out
    assert got["lane"]["timed_out"] is True
    assert got["lane"]["result"]["lane"] == got["lane"]["id"]
    _stop_all(proj)


def test_the_mcp_family_action_is_the_same_engine(proj):
    from helpers import rpc_call, tool_json

    from ddflow.surfaces.mcp import Server

    got = tool_json(
        rpc_call(
            Server(proj), "ddflow_admin", action="spawn", worker="claude", master="kilo", item="X-1"
        )
    )
    assert got["engine"]["action"] == "start" and got["lane"]["id"]
    wait_until(lambda: REG.read(proj, got["lane"]["id"]) is not None, scaled(10))


def test_an_invalid_blocking_timeout_is_refused_before_anything_starts(proj):
    _cfg(proj, allow_blocking=True)
    code, _got, raw = spawn(
        proj,
        "--worker",
        "claude",
        "--master",
        "kilo",
        "--item",
        "X-1",
        "--blocking",
        "--timeout",
        "nan",
    )
    assert code == 3 and "finite" in raw and "next: repeat with --timeout" in raw
    assert REG.entries(proj) == []
