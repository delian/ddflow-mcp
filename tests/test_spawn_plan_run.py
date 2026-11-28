"""AA-spawn-plan-fixes: `spawn --plan` renders every argv placeholder, reports the real `spawn --run`
availability (knob, kill file, templates judged by the run's own refusals), offers the supervised
run first, and runs a process worker in the item's worktree. Fakes only: no agent is started.
"""

from __future__ import annotations

from conftest import run_cli
from test_spawn_plan import _inputs, _spec

from ddflow.config_sections.spawn import SpawnConfig
from ddflow.services.spawn import facts as F
from ddflow.services.spawn import plan as P
from ddflow.services.swarm import lanehooks as LH
from ddflow.services.swarm import lanehooks_plugin as PL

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
    base = {
        "enabled": True,
        "kill_file": ".ddflow/local/spawn.off",
        "approved": ("kilo-lan",),
        "serves": (("kilo-lan", "m", "lan"),),
    }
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
    assert "once a minute" in how and "at most 60 reads" in how and "lanes.run_wall_s" in how
    walled = P.plan(
        _spec("kilo"), _inputs("kilo", run=_run(wait_max_s=630), item=P.ItemInfo("X1", ""))
    )
    assert "at most 630s" in walled.instruct["how"]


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
    EventLog(repo, "operator").append(
        "approval.granted", LH.consent_subject(t.harness),
        {"subject": LH.consent_subject(t.harness), "digest": PL.digest(), "human": True,
         "user": "op", "host": "h", "token_hash": "", "note": ""},
    )  # fmt: skip
    from ddflow.infra import paths

    example = paths.package_dir() / "models" / "routes" / "local.example.toml"
    (local / "models.toml").write_text(
        example.read_text().replace('s = "unverified"', 's = "verified"')
    )
    monkeypatch.setenv("LAN_ENDPOINT_KEY", "not-a-real-key-value")
    monkeypatch.setattr(T, "problems", lambda t, root=None: [])
    out = api.spawn(repo, plan=True, worker="kilo", master="claude", item="X-1")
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


# --- roborev 5203 findings ----------------------------------------------------------------------


def test_the_run_call_carries_the_callers_depth():
    cfg = SpawnConfig(max_depth=2)
    plan = P.plan(
        _spec("kilo", depth=1), _inputs("kilo", spawn=cfg, run=_run(), item=P.ItemInfo("X1", ""))
    )
    call = plan.instruct["spawn_run"]
    assert call["argv"][-2:] == ["--depth", "1"] and call["mcp"]["arguments"]["depth"] == 1
    assert call["family"]["arguments"]["depth"] == 1


def test_an_explicit_budget_keeps_the_process_route_not_the_template_run():
    cfg = SpawnConfig(require_budget_cap=False)
    plan = P.plan(
        _spec("kilo", budget_usd=1.0),
        _inputs("kilo", spawn=cfg, run=_run(), item=P.ItemInfo("X1", "")),
    )
    run = plan.considered[0]
    assert run["route"] == "run" and run["usable"] is False and "budget" in run["why"]
    assert plan.route == "process"


def test_a_pre_start_claim_names_the_release_for_a_launch_that_never_started():
    plan = P.plan(_spec("kilo"), _inputs("kilo", item=P.ItemInfo("X1", "")))
    fail = plan.agent_action["on_launch_failure"]
    assert fail["argv"][:3] == ["ddflow", "release", "X1"]
    assert fail["mcp"]["tool"] == "ddflow_release" and fail["mcp"]["arguments"]["id"] == "X1"
    assert P.plan(_spec("kilo"), _inputs("kilo")).agent_action["on_launch_failure"] is None


def test_a_model_free_run_lists_no_harness_default_model():
    cfg = SpawnConfig(require_model=False)
    plan = P.plan(
        P.Spec(worker="kilo"), _inputs("kilo", spawn=cfg, run=_run(), item=P.ItemInfo("X1", ""))
    )
    assert plan.route == "run"
    assert not any("spawn.require_model" in u["why"] for u in plan.unverified)


def test_a_brace_token_outside_the_known_spelling_fails_closed():
    """review #8: `{prompt-file}` or `{promptFile}` must not reach the harness as a literal."""
    from dataclasses import replace

    for word in ("{prompt-file}", "--query-file={promptFile}", "{prompt_file:}"):
        f = replace(F.load("hermes"), argv=("{binary}", "chat", "--query-file", word))
        plan = P.plan(_spec("hermes"), _inputs("hermes", facts=f, brief_file="/b.md"))
        proc = next(c for c in plan.considered if c["route"] == "process")
        assert proc["usable"] is False, word


def test_inline_json_in_an_argv_is_not_mistaken_for_a_placeholder():
    """critic #6: only a name in braces is a placeholder; `{"model":"x"}` is an argument."""
    from dataclasses import replace

    f = replace(
        F.load("kilo"), argv=("{binary}", "run", "--settings", '{"model":"x"}', "{}", "{brief}")
    )
    plan = P.plan(_spec("kilo"), _inputs("kilo", facts=f))
    assert plan.route == "process" and '{"model":"x"}' in plan.agent_action["argv"]


# --- roborev 5214 findings ----------------------------------------------------------------------


def test_a_run_honours_the_model_and_route_or_is_not_offered():
    item = P.ItemInfo("X1", "")
    other = P.plan(_spec("kilo", model="other"), _inputs("kilo", run=_run(), item=item))
    run = other.considered[0]
    assert run["usable"] is False and "no approved template runs model 'other'" in run["why"]
    assert other.route == "process"
    two = _run(approved=("a", "b"), serves=(("a", "m1", "lan"), ("b", "m2", "lan")))
    picked = P.plan(_spec("kilo", model="m2"), _inputs("kilo", run=two, item=item))
    assert picked.route == "run" and picked.instruct["spawn_run"]["template"] == "b"


def test_effort_or_permissions_keep_the_process_route():
    item = P.ItemInfo("X1", "")
    plan = P.plan(_spec("claude", effort="low"), _inputs("claude", run=_run(), item=item))
    assert plan.considered[0]["usable"] is False and "effort" in plan.considered[0]["why"]


def test_the_text_puts_the_callers_claim_before_the_argv_and_prints_the_release():
    from ddflow.services.spawn import render as R

    text = R.text(P.plan(_spec("kilo"), _inputs("kilo", item=P.ItemInfo("X1", ""))).to_dict())
    assert text.index("claim first") < text.index("argv:")
    assert "if it never starts: ddflow release X1" in text


# --- roborev 5216 findings ----------------------------------------------------------------------


def test_an_explicit_model_never_picks_a_template_that_names_none():
    blank = _run(serves=(("kilo-lan", "", "lan"),))
    item = P.ItemInfo("X1", "")
    named = P.plan(_spec("kilo", model="m"), _inputs("kilo", run=blank, item=item))
    assert named.route == "process" and "no approved template" in named.considered[0]["why"]
    free = P.plan(P.Spec(worker="kilo"), _inputs("kilo", run=blank, item=item))
    assert free.route == "run"


def test_a_treeless_claim_runs_the_worker_in_the_checkout():
    item = P.ItemInfo("X1", "", planned="", tree=False)
    plan = P.plan(_spec("kilo"), _inputs("kilo", item=item))
    assert plan.agent_action["cwd"] == "/work/proj" and "no worktree" in plan.claim["by"]


def test_a_remote_plan_gives_a_cwd_relative_to_the_callers_own_claim():
    item = P.ItemInfo("X1", "", planned="/work/proj/.ddflow/worktrees/X1")
    plan = P.plan(_spec("kilo"), _inputs("kilo", item=item, remote=True))
    assert plan.agent_action["cwd"] == ".ddflow/worktrees/X1"
    assert "where the worker runs" in plan.claim["by"]


def test_api_a_no_worktree_item_plans_the_checkout_as_cwd(repo):
    from ddflow.api import spawn as api

    run_cli(repo, "init")
    run_cli(
        repo, "task", "add", "X-2", "--title", "w", "--globs", "src/y/*.py", "--tags", "no-worktree"
    )
    out = api.spawn(repo, plan=True, worker="kilo", model="m", master="claude", item="X-2")
    act = out.data["plan"]["agent_action"]
    assert act["cwd"] == str(repo.resolve()), act["cwd"]


# --- roborev 5218 findings ----------------------------------------------------------------------


def test_no_run_call_is_published_when_the_spec_rules_the_run_out():
    item = P.ItemInfo("X1", "")
    for spec in (_spec("kilo", budget_usd=1.0), _spec("kilo", worktree="none")):
        cfg = SpawnConfig(require_budget_cap=False)
        plan = P.plan(spec, _inputs("kilo", spawn=cfg, run=_run(), item=item))
        assert plan.route != "run" and plan.run["call"] is None
        assert plan.run["not_for_this_plan"]


def test_a_broken_templates_file_is_named_in_the_run_reason():
    plan = P.plan(_spec("kilo"), _inputs("kilo", run=_run(approved=(), notes=("cannot parse x",))))
    assert "templates file: cannot parse x" in plan.run["reason"]


def test_no_run_call_whatever_the_route_order():
    cfg = SpawnConfig(route_order=["manual"], require_budget_cap=False)
    plan = P.plan(
        _spec("kilo", budget_usd=1.0),
        _inputs("kilo", spawn=cfg, run=_run(), item=P.ItemInfo("X1", "")),
    )
    assert plan.run["call"] is None and "budget" in plan.run["not_for_this_plan"]


def test_a_task_note_keeps_the_process_route_and_the_cwd_follows_the_claim():
    item = P.ItemInfo("X1", "")
    plan = P.plan(_spec("kilo", task="also do Y"), _inputs("kilo", run=_run(), item=item))
    assert plan.route == "process" and plan.run["call"] is None
    assert "task" in plan.run["not_for_this_plan"]
    assert "claim's result" in plan.agent_action["cwd_from"]


def test_the_default_profile_keeps_the_process_route():
    cfg = SpawnConfig(default_profile="auto")
    plan = P.plan(_spec("kilo"), _inputs("kilo", spawn=cfg, run=_run(), item=P.ItemInfo("X1", "")))
    assert plan.route != "run" and "default_profile" in plan.run["not_for_this_plan"]


def test_a_remote_checkout_cwd_is_relative_too():
    item = P.ItemInfo("X1", "", tree=False)
    plan = P.plan(_spec("kilo"), _inputs("kilo", item=item, remote=True))
    assert plan.agent_action["cwd"] == "."


def test_a_remote_treeless_claim_says_no_worktree():
    item = P.ItemInfo("X1", "", tree=False)
    plan = P.plan(_spec("kilo"), _inputs("kilo", item=item, remote=True))
    assert "no worktree" in plan.claim["by"] and "where the worker runs" in plan.claim["by"]
