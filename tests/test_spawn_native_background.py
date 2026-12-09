"""A same-harness background spawn prefers the caller's verified native tool."""

from test_spawn_plan import _inputs, _spec

from ddflow.config_sections.spawn import SpawnConfig
from ddflow.services.spawn import plan as P


def _approved_run() -> P.RunInfo:
    return P.RunInfo(
        enabled=True,
        approved=("claude-lane",),
        serves=(("claude-lane", "m", "lan"),),
    )


def test_default_native_route_precedes_an_approved_supervised_process():
    inp = _inputs("claude", master="claude", item=P.ItemInfo("X1"), run=_approved_run())

    plan = P.plan(_spec("claude"), inp)

    assert plan.route == "native"
    assert plan.instruct["native_call"]["arguments"]["run_in_background"] is True
    assert plan.agent_action is None


def test_explicit_process_first_keeps_the_approved_supervised_process():
    inp = _inputs(
        "claude",
        master="claude",
        item=P.ItemInfo("X1"),
        run=_approved_run(),
        spawn=SpawnConfig(route_order=["process", "native", "manual"]),
    )

    plan = P.plan(_spec("claude"), inp)

    assert plan.route == "run"


def test_explicit_model_route_keeps_the_approved_supervised_process():
    inp = _inputs(
        "claude",
        master="claude",
        item=P.ItemInfo("X1"),
        run=_approved_run(),
        route=P.RouteInfo("lan", "m"),
    )

    plan = P.plan(_spec("claude", route="lan"), inp)

    assert plan.route == "run"


def test_codex_collaboration_returns_a_background_call_without_a_toggle(repo):
    from ddflow.api import spawn as api

    out = api.spawn(
        repo,
        plan=True,
        worker="codex",
        master="codex",
        native_tool="collaboration.spawn_agent",
        model="gpt-6.2-sol",
        task="Do the task.",
    )

    assert out.exit == 0, out.reason
    plan = out.data["plan"]
    assert plan["route"] == "native"
    assert plan["agent_action"] is None
    call = plan["instruct"]["native_call"]
    assert call["tool"] == "collaboration.spawn_agent"
    assert call["tool"] in plan["instruct"]["how"]
    assert call["arguments"] == {
        "task_name": "codex_worker",
        "message": "Do the task.",
        "fork_turns": "none",
        "model": "gpt-6.2-sol",
    }
    assert "0.171.0" in call["source"]
    assert out.data["text"].count("Do the task.") == 1


def test_other_codex_protocol_is_not_treated_as_collaboration_spawn():
    plan = P.plan(
        _spec("codex", native_tool="multi_agent_v1.spawn_agent"),
        _inputs("codex", master="codex"),
    )

    assert plan.route == "process"
    assert plan.agent_action["background"] is True
    assert (
        "native.blocking=unknown"
        in next(c for c in plan.considered if c["route"] == "native")["why"]
    )


def test_intrinsic_background_requires_evidence_that_no_toggle_is_needed():
    from dataclasses import replace

    inp = _inputs("claude", master="claude")
    spawn = replace(
        inp.facts.spawn, values={**inp.facts.spawn.values, "native.background_arg": "none"}
    )
    inp = replace(inp, facts=replace(inp.facts, spawn=spawn))

    plan = P.plan(_spec("claude"), inp)

    assert plan.route == "process"


def test_explicit_supervised_wait_does_not_choose_native():
    inp = _inputs("claude", master="claude", item=P.ItemInfo("X1"), run=_approved_run())

    plan = P.plan(_spec("claude", blocking=True), inp)

    assert plan.route == "run"


def test_distinct_item_names_remain_distinct_in_native_tool():
    names = []
    for item in ("Task-a", "Task.a"):
        inp = _inputs("codex", master="codex", item=P.ItemInfo(item))
        plan = P.plan(_spec("codex", native_tool="collaboration.spawn_agent"), inp)
        names.append(plan.instruct["native_call"]["arguments"]["task_name"])
        identity = plan.identity["agent"]
        assert plan.claim["mcp"]["arguments"]["id"] == item
        assert plan.claim["mcp"]["arguments"]["as_agent"] == identity
        assert plan.identity["env"]["DDFLOW_AGENT"] == identity
    assert names[0] != names[1]


def test_native_table_requires_provenance_for_each_safety_fact():
    from ddflow.services.spawn import facts as F

    native = F._native(
        {
            "tool": "collaboration.spawn_agent",
            "status": "documented",
            "blocking": "no",
            "background": "yes",
            "background_status": "unverified",
            "background_arg": "none",
        }
    )

    assert native.blocking_status == "unverified"
    assert native.background_status == "unverified"
    assert native.background_arg_status == "unverified"


def test_native_table_normalizes_invalid_safety_values():
    from ddflow.services.spawn import facts as F

    native = F._native({"tool": "spawn_agent", "blocking": True, "background": "maybe"})

    assert native.blocking == "unknown"
    assert native.background == "unknown"


def test_supervised_wait_is_reflected_in_plan_only_mode(repo, monkeypatch):
    from ddflow.api import spawn as api

    inp = _inputs("claude", master="claude", item=P.ItemInfo("X1"), run=_approved_run())
    monkeypatch.setattr(api, "_inputs", lambda *_args: inp)

    default = api.spawn(repo, plan=True, worker="claude", model="m", item="X1")
    out = api.spawn(repo, plan=True, worker="claude", model="m", item="X1", blocking=True)

    assert default.data["plan"]["route"] == "native"
    assert out.exit == 0, out.reason
    assert out.data["plan"]["route"] == "run"


def test_long_native_task_name_fits_the_planner_name_budget():
    inp = _inputs("codex", master="codex", item=P.ItemInfo("Long.Item" * 12))

    plan = P.plan(_spec("codex", native_tool="collaboration.spawn_agent"), inp)

    assert len(plan.instruct["native_call"]["arguments"]["task_name"]) <= 48


def test_a_named_supervised_model_can_fill_a_missing_model():
    inp = _inputs("claude", master="claude", item=P.ItemInfo("X1"), run=_approved_run())

    plan = P.plan(_spec("claude", model=""), inp)

    assert plan.route == "run"


def test_intrinsic_background_does_not_ignore_a_recorded_toggle_name():
    from dataclasses import replace

    inp = _inputs("codex", master="codex")
    spawn = replace(
        inp.facts.spawn, values={**inp.facts.spawn.values, "native.background_arg": "notify"}
    )
    inp = replace(inp, facts=replace(inp.facts, spawn=spawn))

    plan = P.plan(_spec("codex", native_tool="collaboration.spawn_agent"), inp)

    assert plan.route == "process"


def test_plan_retry_keeps_explicit_supervised_wait():
    plan = P.plan(_spec("claude", model="", blocking=True), _inputs("claude", master="claude"))

    retry = next(row["next"] for row in plan.refused if row["code"] == "model_hidden")
    assert "--blocking" in retry


def test_native_tool_name_uses_its_recorded_character_and_length_constraints():
    from dataclasses import replace

    inp = _inputs("codex", master="codex", item=P.ItemInfo("Long.Item" * 12))
    native = replace(
        inp.facts.native, name_disallowed="[^a-z0-9-]", name_separator="-", name_max_chars=32
    )
    inp = replace(inp, facts=replace(inp.facts, native=native))

    plan = P.plan(_spec("codex", native_tool="collaboration.spawn_agent"), inp)

    name = plan.instruct["native_call"]["arguments"]["task_name"]
    assert len(name) == 32 and "-" in name and "_" not in name


def test_native_tool_name_applies_case_and_length_without_a_character_pattern():
    from dataclasses import replace

    inp = _inputs("codex", master="codex", item=P.ItemInfo("LONG_ID_WITH_OTHER_WORDS"))
    native = replace(inp.facts.native, name_disallowed="", name_lowercase=True, name_max_chars=20)
    inp = replace(inp, facts=replace(inp.facts, native=native))

    plan = P.plan(_spec("codex", native_tool="collaboration.spawn_agent"), inp)

    name = plan.instruct["native_call"]["arguments"]["task_name"]
    assert len(name) == 20 and name == name.lower()
    assert name.startswith("codex_l_")


def test_native_tool_with_alphanumeric_grammar_drops_an_invalid_default_separator():
    from dataclasses import replace

    inp = _inputs("codex", master="codex", item=P.ItemInfo("fix"))
    native = replace(inp.facts.native, name_disallowed="[^a-z0-9]", name_separator=None)
    inp = replace(inp, facts=replace(inp.facts, native=native))

    plan = P.plan(_spec("codex", native_tool="collaboration.spawn_agent"), inp)

    assert plan.instruct["native_call"]["arguments"]["task_name"] == "codexfix"


def test_plan_retry_can_set_and_drop_supervised_wait():
    import shlex

    with_wait = shlex.split(P._again(_spec("claude"), blocking=True))
    without_wait = shlex.split(P._again(_spec("claude", blocking=True), **{"-blocking": True}))

    assert with_wait.count("--blocking") == 1 and "True" not in with_wait
    with_wait.remove("--blocking")
    assert with_wait == without_wait
