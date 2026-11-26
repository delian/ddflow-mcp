"""XA-spawn-plan: `ddflow spawn --plan` returns a PLAN for starting a worker agent and runs nothing.

Regression on the item's falsifier: `ddflow spawn --plan --worker kilo --model m` was an argparse
"invalid choice: 'spawn'" and no planner existed. The pure planner is
`ddflow.services.spawn.plan`; the CLI and the MCP view action are one declaration over it.
No agent is started, no model is called: every test that could would fail on a patched Popen.
"""

from __future__ import annotations

import json
import re
import subprocess

import pytest
from conftest import run_cli
from helpers import rpc_call, tool_json

from ddflow.config_sections.spawn import SpawnConfig
from ddflow.services.spawn import facts as F
from ddflow.services.spawn import plan as P
from ddflow.surfaces.mcp import Server

WORKERS = {"claude", "kilo", "opencode", "codex"}


def _inputs(worker: str = "kilo", **over) -> P.Inputs:
    base = {
        "spawn": SpawnConfig(),
        "repo": "/work/proj",
        "master": "claude",
        "caller_agent": True,
        "remote": False,
        "facts": F.load(worker),
        "binary": "",
        "brief": "Do the task.",
        "item": None,
        "route": None,
        "budget_ceiling": 5.0,
        "master_run_with": "your shell tool, in the background",
    }
    base.update(over)
    return P.Inputs(**base)


def _spec(worker: str = "kilo", **over) -> P.Spec:
    base = {"worker": worker, "model": "m"}
    base.update(over)
    return P.Spec(**base)


@pytest.fixture
def no_worker_starts(monkeypatch):
    """Fail if anything starts a process whose command line names a worker binary, however it is
    spelled (an argv, a shell string, `sh -c`); git and the like may run."""
    real_popen = subprocess.Popen
    named = re.compile(r"(^|[\s/;&|(])(" + "|".join(sorted(WORKERS)) + r")($|[\s;&|)])")

    class Guard(real_popen):
        def __init__(self, args, *a, **k):
            line = args if isinstance(args, str) else " ".join(map(str, args))
            assert not named.search(line), f"a plan started a worker: {line}"
            super().__init__(args, *a, **k)

    monkeypatch.setattr(subprocess, "Popen", Guard)


def test_planning_starts_no_worker_process(repo, no_worker_starts):
    from ddflow.api import spawn as api

    out = api.spawn(repo, plan=True, worker="kilo", model="m", master="claude")
    assert out.exit == 0 and out.data["plan"]["route"] == "process"


def test_claude_master_kilo_worker_names_a_kilo_argv_with_the_model():
    plan = P.plan(_spec("kilo"), _inputs("kilo", master="claude"))
    assert plan.ready and plan.route == "process" and plan.refused == []
    argv = plan.agent_action["argv"]
    assert argv[0] == "kilo" and argv[1] == "run"
    assert argv[argv.index("--model") + 1] == "m"
    assert argv[argv.index("--format") + 1] == "json"
    assert plan.agent_action["cwd"] == "/work/proj"


def test_kilo_master_claude_worker_names_a_claude_p_argv():
    plan = P.plan(
        _spec("claude", effort="low", budget_usd=2.0, permissions="accept-edits"),
        _inputs("claude", master="kilo"),
    )
    argv = plan.agent_action["argv"]
    assert plan.route == "process" and argv[:2] == ["claude", "-p"]
    assert argv[argv.index("--model") + 1] == "m"
    assert argv[argv.index("--effort") + 1] == "low"
    assert argv[argv.index("--max-budget-usd") + 1] == "2"
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"


def test_same_harness_prefers_the_native_call_when_nothing_needs_a_process_flag():
    plan = P.plan(_spec("claude"), _inputs("claude", master="claude"))
    assert plan.route == "native"
    call = plan.instruct["native_call"]
    assert call["tool"] == "Agent"
    assert call["arguments"]["model"] == "m"
    assert call["arguments"]["isolation"] == "worktree"
    assert call["arguments"]["run_in_background"] is True


def test_native_cannot_set_a_budget_so_the_plan_falls_to_the_process_route():
    plan = P.plan(_spec("claude", budget_usd=1.0), _inputs("claude", master="claude"))
    assert plan.route == "process"
    native = next(c for c in plan.considered if c["route"] == "native")
    assert native["usable"] is False and "budget" in native["why"]


def test_an_agent_caller_gets_the_agent_action_envelope_with_the_record_call():
    plan = P.plan(_spec("kilo"), _inputs("kilo", item=P.ItemInfo(id="X1", worktree="")))
    assert plan.mode == "instruct" and plan.local is False
    env = plan.agent_action
    assert env["schema"] == "agent_action@1" and env["trust"] == "agent_reported"
    assert env["expect"] and env["argv"] and env["cwd"]
    rec = env["record"]
    assert rec["call"]["tool"] == "ddflow_session" and rec["call"]["arguments"]["action"] == "note"
    assert "agent_reported" in rec["call"]["arguments"]["text"]
    assert plan.identity["env"]["DDFLOW_AGENT"] == plan.identity["agent"]
    assert plan.claim["argv"][:3] == ["ddflow", "claim", "X1"]


def test_a_person_at_a_local_shell_with_the_binary_gets_a_launch_spec():
    plan = P.plan(
        _spec("kilo"),
        _inputs("kilo", master="", caller_agent=False, binary="/usr/bin/kilo"),
    )
    assert plan.mode == "spawn" and plan.local is True
    assert plan.launch["argv"][0] == "/usr/bin/kilo"
    assert plan.run["available"] is False
    assert "not shipped" not in plan.run["reason"]


def test_a_remote_server_only_instructs_even_for_a_person():
    plan = P.plan(
        _spec("kilo"),
        _inputs("kilo", master="", caller_agent=False, binary="/usr/bin/kilo", remote=True),
    )
    assert plan.mode == "instruct" and plan.local is False and plan.launch is None


def test_no_model_is_a_hidden_model_refusal_naming_the_next_call():
    plan = P.plan(P.Spec(worker="kilo"), _inputs("kilo"))
    assert not plan.ready
    r = plan.refused[0]
    assert r["code"] == "model_hidden" and "model" in r["next"]
    assert plan.agent_action is None


def test_require_model_false_runs_the_default_and_lists_it_unverified():
    cfg = SpawnConfig(require_model=False)
    plan = P.plan(P.Spec(worker="kilo"), _inputs("kilo", spawn=cfg))
    assert plan.ready and "--model" not in plan.agent_action["argv"]
    assert any("model" in u["fact"] for u in plan.unverified)


def test_a_budget_on_a_harness_with_no_budget_flag_is_refused_until_the_knob_says_otherwise():
    plan = P.plan(_spec("kilo", budget_usd=2.0), _inputs("kilo"))
    assert [r["code"] for r in plan.refused] == ["budget_not_enforced"]
    assert "spawn.require_budget_cap" in plan.refused[0]["next"]
    loose = P.plan(
        _spec("kilo", budget_usd=2.0), _inputs("kilo", spawn=SpawnConfig(require_budget_cap=False))
    )
    assert loose.ready and any("budget" in u["fact"] for u in loose.unverified)


def test_a_budget_over_the_launch_ceiling_is_refused():
    plan = P.plan(_spec("claude", budget_usd=9.0), _inputs("claude", budget_ceiling=5.0))
    assert [r["code"] for r in plan.refused] == ["budget_over_ceiling"]


def test_the_depth_cap_refuses_a_worker_that_would_spawn():
    plan = P.plan(_spec("kilo", depth=1), _inputs("kilo"))
    assert [r["code"] for r in plan.refused] == ["depth_cap"]
    assert plan.caps["max_depth"] == 1 and plan.caps["max_children"] == 3
    assert any("children" in u["fact"] for u in P.plan(_spec("kilo"), _inputs("kilo")).unverified)


def test_unknown_effort_and_permission_values_are_refused_with_the_choices():
    plan = P.plan(_spec("claude", effort="huge", permissions="yolo"), _inputs("claude"))
    codes = {r["code"]: r for r in plan.refused}
    assert set(codes) == {"effort_unknown", "permissions_unknown"}
    assert "low" in codes["effort_unknown"]["reason"]
    assert "accept-edits" in codes["permissions_unknown"]["reason"]


def test_permissions_unset_passes_no_flag_and_the_default_profile_knob_fills_it():
    plain = P.plan(_spec("claude"), _inputs("claude", master="kilo"))
    assert "--permission-mode" not in plain.agent_action["argv"]
    assert plain.permissions["profile"] == ""
    cfg = SpawnConfig(default_profile="accept-edits")
    filled = P.plan(_spec("claude"), _inputs("claude", master="kilo", spawn=cfg))
    argv = filled.agent_action["argv"]
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"


def test_a_harness_with_no_headless_facts_falls_to_a_manual_brief_and_lists_what_is_unknown():
    plan = P.plan(_spec("codex"), _inputs("codex", facts=None, master="claude"))
    assert plan.route == "manual" and plan.ready
    assert plan.instruct["manual_brief"] == "Do the task."
    assert any("headless" in u["fact"] for u in plan.unverified)
    assert plan.agent_action is None or plan.agent_action["argv"] == []


def test_route_order_knob_decides_the_route():
    cfg = SpawnConfig(route_order=["manual"])
    plan = P.plan(_spec("claude"), _inputs("claude", master="claude", spawn=cfg))
    assert plan.route == "manual"


def test_a_route_whose_key_is_unset_is_refused_by_name_only():
    route = P.RouteInfo(id="lan", model_arg="ddflow-lan/m1", key_env="LAN_KEY", key_ok=False)
    plan = P.plan(_spec("kilo", route="lan"), _inputs("kilo", route=route))
    r = plan.refused[0]
    assert r["code"] == "key_unset" and "LAN_KEY" in r["reason"]


def test_a_route_gives_the_provider_qualified_model_to_the_worker():
    route = P.RouteInfo(id="lan", model_arg="ddflow-lan/m1", key_env="", key_ok=True)
    plan = P.plan(_spec("kilo", route="lan", model=""), _inputs("kilo", route=route))
    argv = plan.agent_action["argv"]
    assert argv[argv.index("--model") + 1] == "ddflow-lan/m1"


def test_adopt_needs_an_existing_worktree():
    plan = P.plan(_spec("kilo", worktree="adopt"), _inputs("kilo", item=P.ItemInfo("X1", "")))
    assert [r["code"] for r in plan.refused] == ["worktree_missing"]
    ok = P.plan(
        _spec("kilo", worktree="adopt"), _inputs("kilo", item=P.ItemInfo("X1", "/work/wt/X1"))
    )
    assert ok.agent_action["cwd"] == "/work/wt/X1"


# --- the surfaces: CLI, MCP family action, config ---------------------------------------------


def test_cli_spawn_plan_returns_the_plan_as_json(repo):
    code, out, err = run_cli(
        repo, "spawn", "--plan", "--worker", "kilo", "--model", "m", "--master", "claude", "--json"
    )
    assert code == 0, err
    plan = json.loads(out)["plan"]
    assert plan["route"] == "process" and plan["ready"] is True
    assert plan["agent_action"]["argv"][plan["agent_action"]["argv"].index("--model") + 1] == "m"


def test_cli_without_plan_is_refused_naming_the_next_call(repo):
    code, out, err = run_cli(repo, "spawn", "--worker", "kilo", "--model", "m")
    assert code == 3
    assert "ddflow spawn --plan" in out + err


def test_cli_a_refused_plan_exits_3_and_names_the_next_call(repo):
    code, out, err = run_cli(repo, "spawn", "--plan", "--worker", "kilo")
    assert code == 3
    assert "model_hidden" in out + err and "--model" in out + err


def test_an_unknown_worker_is_refused_with_the_harness_list_call(repo):
    code, out, err = run_cli(repo, "spawn", "--plan", "--worker", "nosuch", "--model", "m")
    assert code == 3 and "worker_unknown" in out + err and "ddflow harness list" in out + err


def test_the_mcp_admin_family_action_gives_the_same_plan(repo):
    cli = json.loads(
        run_cli(
            repo, "spawn", "--plan", "--worker", "kilo", "--model", "m", "--master", "claude",
            "--remote", "--json",
        )[1]
    )["plan"]  # fmt: skip
    got = tool_json(
        rpc_call(
            Server(repo),
            "ddflow_admin",
            action="spawn",
            plan=True,
            worker="kilo",
            model="m",
            master="claude",
            remote=True,
        )
    )["plan"]
    assert got["agent_action"]["argv"] == cli["agent_action"]["argv"]
    assert got["mode"] == cli["mode"] == "instruct"


def test_the_knobs_are_declared_and_a_file_override_reaches_the_plan(repo):
    (repo / ".ddflow").mkdir(exist_ok=True)
    (repo / ".ddflow" / "config.toml").write_text('[spawn]\nroute_order = ["manual"]\n')
    code, out, err = run_cli(
        repo,
        "spawn",
        "--plan",
        "--worker",
        "claude",
        "--model",
        "m",
        "--master",
        "claude",
        "--json",
    )
    assert code == 0, err
    assert json.loads(out)["plan"]["route"] == "manual"
    code, out, _ = run_cli(repo, "config", "--explain")
    assert "spawn.max_children" in out and "spawn.route_order" in out


def _local_route(repo, key_env):
    d = repo / ".ddflow" / "local"
    d.mkdir(parents=True, exist_ok=True)
    (d / "models.toml").write_text(
        '[sources]\nprobe = { path = "x", note = "x" }\n'
        '[route.lan-test]\nclass = "local"\n'
        'endpoint = { v = { kind = "openai", base_url = "http://h:8000/v1", '
        f'api_key_env = "{key_env}", model = "served-1" }}, s = "unverified", src = "probe", d = "2026-11-14" }}\n'
    )


def test_a_route_with_an_unset_key_is_refused_by_name_and_a_set_one_plans(repo, monkeypatch):
    from ddflow.api import spawn as api

    _local_route(repo, "XA_SPAWN_TEST_KEY")
    monkeypatch.delenv("XA_SPAWN_TEST_KEY", raising=False)
    args = {"plan": True, "worker": "kilo", "master": "claude", "route": "lan-test"}
    out = api.spawn(repo, **args)
    assert out.exit == 3
    assert [r["code"] for r in out.data["plan"]["refused"]] == ["key_unset"]
    assert "XA_SPAWN_TEST_KEY" in out.reason
    monkeypatch.setenv("XA_SPAWN_TEST_KEY", "k-not-printed")
    ok = api.spawn(repo, **args)
    assert ok.exit == 0, ok.reason
    argv = ok.data["plan"]["agent_action"]["argv"]
    assert argv[argv.index("--model") + 1].endswith("/served-1")
    assert "k-not-printed" not in json.dumps(ok.data)


def test_a_descriptor_facts_are_topped_up_from_the_table():
    """A descriptor with [headless] wins, but a fact it lacks still comes from the table."""
    from types import SimpleNamespace as NS

    h = NS(
        id="claude",
        headless=NS(
            none=False,
            argv=("claude", "-p"),
            model_flag="--model",
            effort_flag="",
            output_flag="",
            output_format="",
        ),
        autonomy=None,
        facts={},
    )
    got = F._from_descriptor(h)
    assert got.where == "descriptor" and got.model_flag == "--model"
    assert got.budget_flag == "--max-budget-usd" and got.effort_flag == "--effort"
    assert "plan" in got.permissions and got.native is not None


# --- critic findings ---------------------------------------------------------------------------


def test_the_budget_ceiling_and_cap_hold_for_a_worker_with_no_facts():
    plan = P.plan(
        _spec("codex", budget_usd=100.0),
        _inputs("codex", facts=None, spawn=SpawnConfig(route_order=["manual"])),
    )
    assert {r["code"] for r in plan.refused} == {"budget_over_ceiling", "budget_not_enforced"}


def test_a_bad_default_profile_names_the_knob_not_a_call_that_cannot_work():
    plan = P.plan(_spec("claude"), _inputs("claude", spawn=SpawnConfig(default_profile="bad")))
    r = plan.refused[0]
    assert r["code"] == "permissions_unknown" and "spawn.default_profile" in r["next"]


def test_the_record_names_the_model_the_plan_resolved():
    route = P.RouteInfo(id="fast", model_arg="prov/new-model", key_ok=True)
    plan = P.plan(_spec("kilo", model="", route="fast"), _inputs("kilo", route=route))
    assert "model=prov/new-model" in plan.record["call"]["arguments"]["text"]


def test_a_remote_plan_lists_the_route_key_as_unverified_instead_of_silence():
    route = P.RouteInfo(id="x", model_arg="p/m", key_env="FOO_KEY", key_ok=False)
    plan = P.plan(_spec("kilo", route="x"), _inputs("kilo", route=route, remote=True))
    assert plan.ready and any("FOO_KEY" in u["fact"] for u in plan.unverified)


def test_the_manual_text_prints_the_brief_it_asks_you_to_carry():
    from ddflow.services.spawn import render as R

    plan = P.plan(_spec("codex"), _inputs("codex", facts=None, brief="CARRY THIS BRIEF"))
    assert "CARRY THIS BRIEF" in R.text(plan.to_dict())


def test_a_wrapped_descriptor_argv_keeps_the_worker_binary_not_the_wrapper():
    from types import SimpleNamespace as NS

    h = NS(
        id="claude",
        headless=NS(
            none=False,
            argv=("env", "{binary}", "-p"),
            model_flag="",
            effort_flag="",
            output_flag="",
            output_format="",
        ),
        autonomy=None,
        facts={},
    )
    got = F._from_descriptor(h)
    assert got.binary == "claude" and got.argv[:2] == ("env", "{binary}")


def test_the_unverified_budget_line_follows_the_budget_flag_not_the_table_text():
    from types import SimpleNamespace as NS

    h = NS(
        id="claude",
        headless=NS(
            none=False,
            argv=("claude", "-p"),
            model_flag="",
            effort_flag="",
            output_flag="",
            output_format="",
        ),
        autonomy=None,
        facts={},
    )
    got = F._from_descriptor(h)  # the table knows claude's budget flag
    assert got.budget_flag and not any("no budget flag" in u for u in got.unverified)


def test_the_remote_key_is_unverified_for_a_worker_with_facts():
    route = P.RouteInfo(id="x", model_arg="p/m", key_env="FOO_KEY", key_ok=False)
    plan = P.plan(
        _spec("codex", route="x"),
        _inputs(
            "codex", facts=None, route=route, remote=True, spawn=SpawnConfig(route_order=["manual"])
        ),
    )
    assert any("FOO_KEY" in u["fact"] for u in plan.unverified)


def test_the_worker_guard_sees_a_binary_followed_by_a_shell_metacharacter():
    named = re.compile(r"(^|[\s/;&|(])(" + "|".join(sorted(WORKERS)) + r")($|[\s;&|)])")
    assert (
        named.search("kilo; true") and named.search("sh -c (claude)") and not named.search("kilox")
    )


def test_a_failed_lane_brief_is_a_refusal_with_its_reason_not_an_empty_brief():
    plan = P.plan(
        _spec("kilo"),
        _inputs("kilo", item=P.ItemInfo("X1", ""), brief="", brief_problem="the renderer refused"),
    )
    r = plan.refused[0]
    assert r["code"] == "brief_failed" and "the renderer refused" in r["reason"]


def test_the_next_call_keeps_an_explicit_master():
    plan = P.plan(_spec("claude", master="claude", permissions="bad"), _inputs("claude"))
    assert "--master claude" in plan.refused[0]["next"]


def test_an_unknown_route_order_entry_is_never_chosen():
    cfg = SpawnConfig(route_order=["other", "manual"])
    plan = P.plan(_spec("claude"), _inputs("claude", master="kilo", spawn=cfg))
    assert plan.route == "manual"


def test_a_no_facts_plan_lists_the_model_and_the_budget_it_cannot_pass():
    cfg = SpawnConfig(route_order=["manual"], require_budget_cap=False)
    plan = P.plan(_spec("codex", budget_usd=1.0), _inputs("codex", facts=None, spawn=cfg))
    facts = " ".join(u["fact"] for u in plan.unverified)
    assert "model" in facts and "budget cap" in facts


def test_the_cut_reports_what_it_really_hid():
    from ddflow.services.spawn import render as R

    assert R._cut("a  b", 2) == "a ... [3 more]"


# --- AA-spawn-plan-fixes: placeholders, the real run availability, the run route, the cwd -------


BRIEF_FILE = "/work/proj/.ddflow/local/spawn/briefs/hermes-worker.md"


def test_hermes_prompt_file_is_rendered_and_the_brief_is_not_a_stray_positional():
    """Probe 2026-11-26: the argv was `--query-file {prompt_file} 'say hi'`."""
    assert F.BRIEF not in F.load("hermes").argv
    plan = P.plan(_spec("hermes"), _inputs("hermes", brief_file=BRIEF_FILE, brief_written=True))
    argv = plan.agent_action["argv"]
    assert plan.route == "process"
    assert not [w for w in argv if "{" in w], argv
    assert argv[argv.index("--query-file") + 1] == BRIEF_FILE
    assert "Do the task." not in argv
    files = plan.agent_action["files"]
    assert files == [{"path": BRIEF_FILE, "holds": "brief", "written": True}]


def test_a_prompt_file_nobody_wrote_tells_the_caller_to_write_it_first():
    plan = P.plan(_spec("hermes"), _inputs("hermes", brief_file="rel/brief.md", remote=True))
    f = plan.agent_action["files"][0]
    assert f["written"] is False and f["path"] == "rel/brief.md"
    assert "write" in plan.agent_action["expect"] or "write" in plan.instruct["how"]


def test_a_prompt_file_with_no_path_makes_the_process_route_unusable():
    plan = P.plan(_spec("hermes"), _inputs("hermes"))
    proc = next(c for c in plan.considered if c["route"] == "process")
    assert proc["usable"] is False and "{prompt_file}" in proc["why"]
    assert plan.route == "manual"


def test_a_placeholder_only_a_supervised_lane_renders_refuses_the_process_route_with_the_next_call():
    from dataclasses import replace

    f = replace(F.load("kilo"), argv=("{binary}", "run", "--mcp", "{mcp_config}", "{brief}"))
    plan = P.plan(_spec("kilo"), _inputs("kilo", facts=f))
    proc = next(c for c in plan.considered if c["route"] == "process")
    assert proc["usable"] is False and "{mcp_config}" in proc["why"]
    assert "spawn --run" in proc["why"]
    assert plan.route == "manual"


def _run(**over) -> P.RunInfo:
    base = {"enabled": True, "kill_file": ".ddflow/local/spawn.off", "approved": ("kilo-lan",)}
    base.update(over)
    return P.RunInfo(**base)


def test_run_availability_says_why_from_the_knob_not_a_stale_item():
    plan = P.plan(_spec("kilo"), _inputs("kilo"))
    assert plan.run["available"] is False
    assert "spawn.enabled" in plan.run["reason"] and "XA-spawn-run" not in plan.run["reason"]


def test_the_kill_file_and_an_unapproved_template_are_named_in_the_run_field():
    killed = P.plan(_spec("kilo"), _inputs("kilo", run=_run(kill_file_present=True)))
    assert killed.run["available"] is False and "spawn.off" in killed.run["reason"]
    pending = P.plan(
        _spec("kilo"),
        _inputs("kilo", run=_run(approved=(), unapproved=(("kilo-new", "not approved"),))),
    )
    assert pending.run["available"] is False
    assert (
        "kilo-new" in pending.run["reason"]
        and "ddflow lanes approve kilo-new" in pending.run["reason"]
    )


def test_an_approved_template_makes_run_the_first_route_with_the_exact_call():
    item = P.ItemInfo("X1", "")
    plan = P.plan(_spec("kilo"), _inputs("kilo", run=_run(), item=item))
    assert plan.run["available"] is True and plan.run["templates"] == ["kilo-lan"]
    assert plan.considered[0]["route"] == "run" and plan.considered[0]["usable"] is True
    assert plan.route == "run" and plan.ready
    call = plan.instruct["spawn_run"]
    assert call["argv"] == ["ddflow", "spawn", "--run", "--template", "kilo-lan", "--item", "X1"]
    assert call["mcp"] == {
        "tool": "ddflow_spawn",
        "arguments": {"run": True, "template": "kilo-lan", "item": "X1"},
    }
    assert plan.claim is None and plan.agent_action is None  # the run claims for its own lane


def test_run_needs_an_item_and_says_so_then_the_process_route_answers():
    plan = P.plan(_spec("kilo"), _inputs("kilo", run=_run()))
    run = plan.considered[0]
    assert run["route"] == "run" and run["usable"] is False and "--item" in run["why"]
    assert plan.route == "process"


def test_a_remote_server_still_offers_the_run_call_and_says_where_the_lane_runs():
    plan = P.plan(
        _spec("kilo"), _inputs("kilo", run=_run(), item=P.ItemInfo("X1", ""), remote=True)
    )
    assert plan.route == "run" and plan.mode == "run"
    assert plan.instruct["spawn_run"]["argv"][-4:] == ["--template", "kilo-lan", "--item", "X1"]
    assert "ddflow host" in plan.run["reason"]


def test_a_placeholder_glued_inside_an_argv_word_makes_the_process_route_unusable():
    from dataclasses import replace

    f = replace(F.load("hermes"), argv=("{binary}", "chat", "--query-file={prompt_file}"))
    plan = P.plan(_spec("hermes"), _inputs("hermes", facts=f, brief_file=BRIEF_FILE))
    proc = next(c for c in plan.considered if c["route"] == "process")
    assert proc["usable"] is False and "whole argv element" in proc["why"]
    assert plan.route == "manual"


def test_the_claim_explains_itself_for_worktree_none():
    item = P.ItemInfo("X1", "", planned="/work/proj/.ddflow/worktrees/X1")
    plan = P.plan(_spec("kilo", worktree="none"), _inputs("kilo", item=item))
    assert "no worktree" in plan.claim["by"] and plan.claim["mcp"]["arguments"]["no_worktree"]


def test_the_run_call_bounds_how_the_caller_waits():
    plan = P.plan(_spec("kilo"), _inputs("kilo", run=_run(), item=P.ItemInfo("X1", "")))
    how = plan.instruct["how"]
    assert "once a minute" in how and "lanes.run_wall_s" in how


def test_the_instruct_argv_runs_in_the_item_worktree_the_printed_claim_creates():
    item = P.ItemInfo("X1", "", planned="/work/proj/.ddflow/worktrees/X1")
    plan = P.plan(_spec("kilo"), _inputs("kilo", item=item))
    assert plan.agent_action["cwd"] == "/work/proj/.ddflow/worktrees/X1"
    assert plan.claim["argv"][:3] == ["ddflow", "claim", "X1"]
    assert "before" in plan.claim["by"]
    flat = P.plan(_spec("kilo", worktree="none"), _inputs("kilo", item=item))
    assert flat.agent_action["cwd"] == "/work/proj"


def test_api_writes_the_brief_file_and_reads_the_switch_and_the_worktree(repo):
    from ddflow.api import spawn as api

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "X-1", "--title", "work", "--globs", "src/x/*.py")
    out = api.spawn(repo, plan=True, worker="hermes", model="m", master="claude", item="X-1")
    assert out.exit == 0, out.reason
    plan = out.data["plan"]
    act = plan["agent_action"]
    path = act["argv"][act["argv"].index("--query-file") + 1]
    assert ".ddflow/local/" in path and act["files"][0]["written"] is True
    from pathlib import Path

    assert Path(path).read_text() == plan["brief"] and plan["brief"]
    assert act["cwd"].endswith("X-1") and act["cwd"] != str(repo.resolve())
    assert plan["run"]["available"] is False and "spawn.enabled" in plan["run"]["reason"]


def test_api_offers_run_for_an_approved_template(repo, monkeypatch):
    from ddflow.api import spawn as api
    from ddflow.infra.log import EventLog
    from ddflow.services.lanes import launch_template as T

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "X-1", "--title", "work", "--globs", "src/x/*.py")
    local = repo / ".ddflow" / "local"
    local.mkdir(parents=True, exist_ok=True)
    (local / "lane-templates.toml").write_text(
        '[template.kl]\nharness = "kilo"\nroute = "lan-vllm"\nfamily = "deepseek"\nbudget_usd = 1.0\n'
    )
    with (repo / ".ddflow" / "config.toml").open("a") as fh:
        fh.write("\n[spawn]\nenabled = true\n")
    tpl, _ = T.load(local / "lane-templates.toml", repo)
    t = tpl["kl"]
    EventLog(repo, "operator").append(
        "approval.granted", t.subject,
        {"subject": t.subject, "digest": t.digest(), "human": True, "user": "op", "host": "h",
         "token_hash": "", "note": ""},
    )  # fmt: skip
    from ddflow.infra import paths

    example = paths.package_dir() / "models" / "routes" / "local.example.toml"
    (local / "models.toml").write_text(
        example.read_text().replace('s = "unverified"', 's = "verified"')
    )
    monkeypatch.setenv("LAN_ENDPOINT_KEY", "not-a-real-key-value")
    monkeypatch.setattr(T, "problems", lambda t, root=None: [])
    out = api.spawn(repo, plan=True, worker="kilo", model="m", master="claude", item="X-1")
    plan = out.data["plan"]
    assert plan["run"]["available"] is True, plan["run"]
    assert plan["route"] == "run"
    assert plan["instruct"]["spawn_run"]["argv"][-4:] == ["--template", "kl", "--item", "X-1"]


def test_the_text_prints_the_run_call_and_why_run_is_not_available():
    from ddflow.services.spawn import render as R

    item = P.ItemInfo("X1", "")
    ran = R.text(P.plan(_spec("kilo"), _inputs("kilo", run=_run(), item=item)).to_dict())
    assert "ddflow spawn --run --template kilo-lan --item X1" in ran
    assert "run (available)" in ran
    off = R.text(P.plan(_spec("kilo"), _inputs("kilo")).to_dict())
    assert "run (not available): spawn.enabled is false" in off
    unwritten = P.plan(_spec("hermes"), _inputs("hermes", brief_file="rel/b.md", remote=True))
    assert "write first: rel/b.md" in R.text(unwritten.to_dict())


def test_two_plans_with_different_briefs_never_share_a_brief_file(repo):
    from ddflow.api import spawn as api

    run_cli(repo, "init")
    a = api.spawn(repo, plan=True, worker="hermes", model="m", master="claude", task="brief A")
    b = api.spawn(repo, plan=True, worker="hermes", model="m", master="claude", task="brief B")
    pa, pb = (o.data["plan"]["agent_action"]["files"][0]["path"] for o in (a, b))
    from pathlib import Path

    assert pa != pb and Path(pa).read_text() == "brief A" and Path(pb).read_text() == "brief B"
    assert oct(Path(pa).stat().st_mode & 0o777) == "0o600"


def test_a_run_needs_no_plan_model_the_template_names_it():
    """roborev 5201 #2: model_hidden refused a run whose template fixes the model."""
    plan = P.plan(P.Spec(worker="kilo"), _inputs("kilo", run=_run(), item=P.ItemInfo("X1", "")))
    assert plan.ready and plan.route == "run", plan.refused
    off = P.plan(P.Spec(worker="kilo"), _inputs("kilo", item=P.ItemInfo("X1", "")))
    assert [r["code"] for r in off.refused] == ["model_hidden"]


def test_api_a_template_whose_route_key_is_unset_is_not_offered_as_a_run(repo, monkeypatch):
    """roborev 5201 #1: the plan judges a template with the refusals spawn --run applies."""
    from ddflow.api import spawn as api
    from ddflow.services.spawn import run as RUN

    run_cli(repo, "init")
    run_cli(repo, "task", "add", "X-1", "--title", "work", "--globs", "src/x/*.py")
    local = repo / ".ddflow" / "local"
    local.mkdir(parents=True, exist_ok=True)
    (local / "lane-templates.toml").write_text(
        '[template.kl]\nharness = "kilo"\nroute = "lan-vllm"\nfamily = "deepseek"\nbudget_usd = 1.0\n'
    )
    with (repo / ".ddflow" / "config.toml").open("a") as fh:
        fh.write("\n[spawn]\nenabled = true\n")
    real = RUN.refusals

    def with_key(inp):
        return [*real(inp), RUN.Refusal("key_unset", "the route's key variable K is not set", "x")]

    monkeypatch.setattr(RUN, "refusals", with_key)
    out = api.spawn(repo, plan=True, worker="kilo", model="m", master="claude", item="X-1")
    plan = out.data["plan"]
    assert plan["run"]["available"] is False and plan["route"] != "run"
    assert "key_unset" in plan["run"]["reason"]
