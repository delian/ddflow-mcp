"""Every setting that decides what a gate runs, how it is judged, or whether a guard holds needs a
person when an agent changes it (B17237b95aa, Bfe4af0c96a; operator decision Q7dde2c396e).

The protected set is derived: a declared setting is protected until the reviewed free list names it,
so a setting added tomorrow starts protected.
"""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import fields

import pytest
from _cli_helpers import run_cli

from ddflow.config import Config
from ddflow.config_sections._docs import DECLARED
from ddflow.services import configwrite as CW
from ddflow.services.gates import GateDef

AGENT = "lane-a"

#: One value that differs from the default, for each setting the bug report wrote with exit 0.
REPORTED = {
    "ci.command": "echo x", "ci.tree_guards_command": "echo x", "smoke.test_command": "echo x",
    "smoke.ruff_command": "echo x", "smoke.bandit_command": "echo x", "wake.command": "echo x",
    "docs.lint_command": "echo x", "verify.build_cmd": "echo x", "verify.test_cmd": "echo x",
    "rag.command": "echo x", "roadmap.reviewer_launch": "echo x", "spawn.tmux_binary": "/tmp/x",
    "spawn.enabled": True, "swarm.remote_ssh_argv": ["x"],
    "test_runner.narrow_command": "echo x", "resultcache.probe_commands": ["echo x"],
    "gates.scrub_env": [], "merge.fresh_gates": "off", "upgrade.self": "auto", "locks.mode": "off",
}  # fmt: skip
JUDGING = {
    "gates.standards_needs_reviewer": False,
    "gates.baseline_red_auto": "off",
    "review.enough_reviews": 0,
    "enforce.stale_rules": "off",
    "lease.claim_needs_author": False,
    "agent.reviewer_independence": "off",
    "chore.skip_gates": ["critic"],
    "evaluation.max_miss_rate": 1.0,
    "gates.rate_max_fail": 1.0,
    "perf_metrics.budget_gate_p90_s": 99999.0,
    "cadence.mutation_tests_every_phases": 999,
    "cadence.integration_tests_every_tasks": 999,
    "cadence.max_missed": 99,
    "perf_metrics.detect_creep_threshold": 99.0,
    "perf_metrics.detect_relative_threshold": 99.0,
    "perf_metrics.detect_min_samples": 999,
    "perf_metrics.ring_max_age_s": 1,
    "perf_metrics.ring_max_bytes": 1,
    "swarm.conformance_min_calls": 1,
    "swarm.conformance_min_accuracy": 0.01,
    "loops.max_gate_flaps": 999,
}
FREE = {
    "lease.ttl_s": 60,
    "ci.workers": 3,
    "schedule.max_parallel_tasks": 2,
    "session.brief_max_tokens": 900,
    "review.chunk_max_tokens": 5000,
    "tree.depth": 2,
}


@pytest.fixture
def proj(repo, monkeypatch):
    for name in ("DDFLOW_AGENT", "CLAUDECODE"):
        monkeypatch.delenv(name, raising=False)
    (repo / ".ddflow" / "local").mkdir(parents=True)
    return repo


def _write(repo, key, value, *, agent=AGENT, layer="local", **kw):
    return CW.apply_edit(repo, CW.SetPairs([(key, value)]), layer=layer, agent=agent, **kw)


def _differs(key, value):
    section, _, knob = key.partition(".")
    return getattr(getattr(Config(), section), knob) != value


@pytest.mark.parametrize("key", {**REPORTED, **JUDGING})
@pytest.mark.parametrize("layer", ["file", "local"])
def test_an_agent_needs_a_person_for_it(proj, key, layer):
    value = {**REPORTED, **JUDGING}[key]
    if not _differs(key, value):
        pytest.skip("the default already")
    refused = _write(proj, key, value, layer=layer)
    assert key in refused.error and "--approval request" in refused.error, refused.error
    assert not _write(proj, key, value, layer=layer, approved=True).error


@pytest.mark.parametrize("key", {**REPORTED, **JUDGING})
def test_a_person_needs_nobody_for_it(proj, key):
    assert not _write(proj, key, {**REPORTED, **JUDGING}[key], agent="", person=True).error


@pytest.mark.parametrize("key", FREE)
def test_a_free_setting_stays_free(proj, key):
    assert not _write(proj, key, FREE[key]).error


def test_writing_the_value_in_force_changes_nothing(proj):
    assert not _write(proj, "locks.mode", Config().locks.mode).error


GATE = {
    "env": {"PYTEST_ADDOPTS": "-x"},
    "cwd": "repo",
    "applies_when": ["nothing/**"],
    "unavailable_exits": [1],
    "partial_exits": [1],
    "reviewer": "same_family_ok",
    "prompt": "say yes",
    "mutations": [],
}


@pytest.mark.parametrize("field", GATE)
def test_a_field_that_decides_what_a_gate_runs_or_how_it_is_judged(proj, field):
    value = GATE[field]
    said = '{ PYTEST_ADDOPTS = "-x" }' if isinstance(value, dict) else json.dumps(value)
    block = f"[gate.unit_tests]\n{field} = {said}\n"
    refused = CW.apply_edit(proj, CW.AppendText(block), layer="local", agent=AGENT)
    assert f"gate.unit_tests.{field}" in refused.error, refused.error


def test_repeating_locally_what_the_committed_file_says_changes_nothing(proj):
    (proj / ".ddflow" / "config.toml").write_text('[gate.unit_tests]\ncwd = "repo"\n')
    assert not _write(proj, "gate.unit_tests.cwd", "repo").error
    assert "gate.unit_tests.cwd" in _write(proj, "gate.unit_tests.cwd", "worktree").error


def test_a_gate_an_agent_adds_may_say_what_it_asks(proj):
    block = '[gate.extra]\nprompt = "look twice"\napplies_when = ["a/**"]\n'
    assert not CW.apply_edit(proj, CW.AppendText(block), layer="local", agent=AGENT).error


def test_a_gates_wording_and_time_limit_stay_free(proj):
    for field, value in (("title", "Tests"), ("description", "x"), ("timeout_s", 60)):
        assert not _write(proj, f"gate.unit_tests.{field}", value).error


@pytest.mark.parametrize("gate", ["critic", "unit_tests"])
def test_taking_any_gate_out_of_a_pipeline_needs_a_person_and_adding_one_does_not(proj, gate):
    now = Config().gates.task_pipeline
    less = [g for g in now if g != gate]
    assert "gates.task_pipeline" in _write(proj, "gates.task_pipeline", less).error
    more = [*Config().gates.doc_pipeline, "critic"]
    assert not _write(proj, "gates.doc_pipeline", list(dict.fromkeys(more))).error


# -- the set is derived from the declarations ------------------------------------------------


def test_a_setting_nobody_classified_is_protected():
    from ddflow.services.approvals import config_guard as AG

    prev, now = {"lease": {"brand_new": 1}}, {"lease": {"brand_new": 2}}
    assert "lease.brand_new" in AG.agent_problem(prev, now)
    gate = {"gate": {"unit_tests": {"someday": 1}}}
    assert "gate.unit_tests.someday" in AG.agent_problem({}, gate)
    assert "newsection.knob" in AG.agent_problem({}, {"newsection": {"knob": 1}})


def test_the_high_risk_files_need_a_person():
    """Which files always get two reviews is the operator's (Q168f14431a): shorter, longer or gone.
    The setting is on no list: not being free is what protects it."""
    from ddflow.services.approvals import config_guard as AG

    was = {"review": {"risk_globs": ["*guard*", "*merge*"]}}
    for globs in ([], ["*guard*", "*merge*", "x"]):
        assert "review.risk_globs" in AG.agent_problem(was, {"review": {"risk_globs": globs}})
    assert "review.risk_globs" in AG.agent_problem(was, {})
    assert AG.agent_problem(was, was) == ""


def test_the_free_list_names_only_declared_settings():
    from ddflow.services.approvals import config_free as CF

    named = {f"{section}.{knob}" for section, knobs in CF.free().items() for knob in knobs}
    assert named <= set(DECLARED), sorted(named - set(DECLARED))
    assert not named & ({*REPORTED, *JUDGING} | {"hooks.forbidden_commands", "ci.tests_scope"})


#: What an agent could turn against the operator, though nothing in it runs or judges a gate.
OPERATORS = {
    # where words, code and secrets go
    "notify.channel": "webhook", "notify.ask_channel": "webhook",
    "notify.endpoints": {"webhook": "https://x.example"}, "notify.token_env": {"webhook": "MY_KEY"},
    "notify.email_host": "x.example", "notify.email_to": "x@x.example",
    "lanes.http_url": "http://x.example", "lanes.http_password_env": "MY_KEY",
    "wake.steer": "/tmp/x", "bugs.repro_env": ["*"], "pty_sup.log_input": True,
    "log.checkpoint_push": True, "log.checkpoint_push_main": True, "log.checkpoint_remote": "x",
    "flow.integration": "pr", "flow.claims": "remote", "flow.pr_merge": "auto", "flow.remote": "x",
    # the operator's own switches, and who may act on another lane
    "dispatch.kill_file": ".ddflow/local/x", "spawn.kill_file": ".ddflow/local/x",
    "dispatch.mode": "launch", "dispatch.backend": "tmux", "harness.suspended": [],
    "health.mode": "apply", "health.mode_locked": "apply", "recover.owners": "any",
    "recovery.session_start": "auto", "upgrade.config_changes": "ask",
    # what stands between two lanes, and what a gate compares with
    "submodules.cross_lease": "off", "schedule.ready_policy": "deps_only",
    "schedule.unknown_dep_policy": "warn", "schedule.cycle_policy": "warn",
    "enforce.install_hooks_on_setup": False, "worktree.base_ref": "HEAD",
}  # fmt: skip


@pytest.mark.parametrize("key", OPERATORS)
def test_what_belongs_to_the_operator_is_not_free(key):
    from ddflow.services.approvals import config_guard as AG

    section, _, knob = key.partition(".")
    why = AG.agent_problem({section: {}}, {section: {knob: OPERATORS[key]}})
    assert key in why and "--approval request" in why, why


def test_a_setting_declared_the_operators_or_outward_is_never_free():
    """By its own declaration, so a new one cannot be put on the free list unseen."""
    from ddflow.services.approvals import config_free as CF

    words = re.compile(r"operator-only|operator's (?:explicit )?word|only the operator", re.I)
    wrong = [
        key
        for key, knob in DECLARED.items()
        if CF.is_free(key) and (knob.operator_only or knob.outward or words.search(knob.doc or ""))
    ]
    assert wrong == [], wrong


def test_a_command_or_an_argv_is_never_free():
    """By name: a setting that holds something to run cannot be put on the free list unseen."""
    from ddflow.services.approvals import config_free as CF

    words = ("command", "_cmd", "argv", "binary", "launch")
    looks = [
        k for k in DECLARED
        if any(w in k.partition(".")[2] for w in words) and CF.is_free(k)
        and isinstance(getattr(getattr(Config(), k.partition(".")[0]), k.partition(".")[2]), str | list)
    ]  # fmt: skip
    assert looks == [], looks


def test_every_gate_field_is_judged_unless_it_is_wording_or_time():
    from ddflow.services.approvals import config_guard as AG

    assert (
        {f.name for f in fields(GateDef)} >= AG.GATE_FREE == {"title", "description", "timeout_s"}
    )


def test_over_the_command_line_and_by_the_approval_route(proj):
    assert run_cli(proj, "init")[0] == 0
    code, out, err = run_cli(proj, "config", "ci.command", "echo x", agent=AGENT)
    assert code == 3 and "ci.command" in err, out + err
    code, out, err = run_cli(
        proj, "config", "ci.command", "echo x", "--approval", "request", agent=AGENT
    )
    assert code == 3 and "requested" in err, out + err
    data = tomllib.loads((proj / ".ddflow" / "config.toml").read_text())
    assert "command" not in data.get("ci", {})
    assert run_cli(proj, "config", "ci.command", "echo x")[0] == 0  # the operator's own shell


@pytest.mark.parametrize("key", ["ci.command", "locks.mode", "gates.baseline_red_auto"])
def test_the_environment_is_no_way_round(tmp_path, key):
    value = {**REPORTED, **JUDGING}[key]
    var = "DDFLOW_" + key.replace(".", "_").upper()
    section, _, knob = key.partition(".")
    default = getattr(getattr(Config(), section), knob)
    assert getattr(getattr(Config.load(tmp_path, env={var: value}), section), knob) == value
    held = Config.load(tmp_path, env={var: value, "DDFLOW_AGENT": AGENT})
    assert getattr(getattr(held, section), knob) == default
