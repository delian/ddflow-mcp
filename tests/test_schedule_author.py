"""Manage scheduled jobs like everything else (B-sched-author): add, edit, remove, enable, disable,
pause, append and run now, over the API, the CLI (`ddflow schedule ...`, alias `jobs`) and the one MCP
action (`ddflow_task action=schedule`). The rules: validation from SJ-fields and the time grammar,
the add-time duplicate and conflict check, an agent proposes (disabled) and a person enables, history
stays in the log, bindings answer `unavailable` behind a seam."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.api import schedule as A
from ddflow.api import schedule_author as SA
from ddflow.core.model import fold
from ddflow.infra.log import EventLog

NOTE = {"kind": "note", "text": "audit the queue"}
DAILY = {"cadence": {"every_days": 1}, "action": NOTE}


@pytest.fixture
def proj(repo: Path) -> Path:
    assert run_cli(repo, "init")[0] == 0
    return repo


def _state(repo: Path):
    return fold(EventLog(repo, "reader").read_all(), strict=False)


# -- add -------------------------------------------------------------------------------------------------------


def test_a_person_adds_a_job_and_it_is_enabled_with_the_next_fire_times_echoed(proj):
    spec = {"triggers": [{"kind": "time", "cron": "0 9 * * mon"}], "tz": "UTC", "action": NOTE}
    out = SA.job_add(proj, "mondays", spec)
    assert out.exit == 0, out.reason
    assert out.data["enabled"] is True and out.data["proposed"] is False
    assert len(out.data["next_fires"]) == 5
    assert _state(proj).schedules["mondays"].enabled is True


def test_an_agent_over_mcp_proposes_a_job_that_starts_disabled(proj):
    out = SA.job_add(proj, "idea", dict(DAILY), agent="worker-1", via_mcp=True)
    assert out.exit == 0, out.reason
    assert out.data["proposed"] is True and out.data["enabled"] is False
    assert "disabled until a person enables" in out.data["note"]
    assert _state(proj).schedules["idea"].enabled is False
    # an agent that asks for enabled=true is refused, not silently disabled
    again = SA.job_add(proj, "idea2", {**DAILY, "enabled": True}, agent="worker-1", via_mcp=True)
    assert again.exit != 0 and "cannot enable" in again.reason


def test_an_id_in_use_is_refused_and_so_is_an_identical_twin_unless_said_otherwise(proj):
    assert SA.job_add(proj, "a", dict(DAILY)).exit == 0
    dup_id = SA.job_add(proj, "a", {**DAILY, "title": "x"})
    assert dup_id.exit != 0 and "already exists" in dup_id.reason
    twin = SA.job_add(proj, "b", dict(DAILY))
    assert twin.exit == 3 and twin.data["duplicate_of"] == "a", "same cadence, action and scope"
    ok = SA.job_add(proj, "b", dict(DAILY), allow_duplicate=True)
    assert ok.exit == 0
    other = SA.job_add(proj, "c", {**DAILY, "cadence": {"every_days": 2}})
    assert other.exit == 0, "a different schedule is a different job"


def test_jobs_that_may_not_run_beside_each_other_are_named_not_refused(proj):
    one = {**DAILY, "scope_globs": ["src/**"], "concurrency_group": "g"}
    assert SA.job_add(proj, "w1", one).exit == 0
    out = SA.job_add(proj, "w2", {**one, "cadence": {"every_days": 3}})
    assert out.exit == 0
    assert [c["id"] for c in out.data["conflicts"]] == ["w1"]


def test_text_outside_the_time_grammar_or_the_schema_is_refused_and_nothing_is_written(proj):
    before = len(EventLog(proj, "reader").read_all())
    for spec in (
        {"triggers": [{"kind": "time", "cron": "not a cron"}], "action": NOTE},
        {"cadence": {"every_days": -1}, "action": NOTE},
        {"cadence": {"every_days": 1}, "wat": 1},
    ):
        out = SA.job_add(proj, "bad", spec)
        assert out.exit != 0, spec
    assert len(EventLog(proj, "reader").read_all()) == before


# -- edit, enable, disable, append, remove ---------------------------------------------------------------------------


def test_edit_changes_fields_validates_first_and_keeps_history(proj):
    assert SA.job_add(proj, "j", dict(DAILY)).exit == 0
    out = SA.job_edit(proj, "j", {"title": "tightened", "jitter": 5})
    assert out.exit == 0 and sorted(out.data["changed"]) == ["jitter", "title"]
    assert _state(proj).schedules["j"].title == "tightened"
    bad = SA.job_edit(proj, "j", {"cadence": {"every_days": 0}})
    assert bad.exit != 0 and _state(proj).schedules["j"].cadence == {"every_days": 1}
    kinds = [e.kind for e in EventLog(proj, "reader").read_all() if e.subject == "j"]
    assert kinds == ["schedule.defined", "schedule.updated"], (
        "the amendment is an event, not a rewrite"
    )
    assert SA.job_edit(proj, "j", {"enabled": False}).exit != 0, (
        "enable/disable have their own verbs"
    )
    assert SA.job_edit(proj, "nope", {"title": "x"}).exit != 0


def test_only_a_person_enables_and_anyone_may_disable_with_a_reason(proj):
    assert SA.job_add(proj, "idea", dict(DAILY), agent="w", via_mcp=True).exit == 0
    refused = SA.set_enabled(proj, "idea", True, agent="w", via_mcp=True)
    assert refused.exit == 3 and "a person does" in refused.reason
    on = SA.set_enabled(proj, "idea", True)
    assert on.exit == 0 and _state(proj).schedules["idea"].enabled is True
    assert "next_fires" in on.data
    off = SA.set_enabled(
        proj, "idea", False, reason="paused for the release", agent="w", via_mcp=True
    )
    assert off.exit == 0 and _state(proj).schedules["idea"].enabled is False
    events = [e for e in EventLog(proj, "reader").read_all() if e.kind == "schedule.updated"]
    assert events[-1].data["reason"] == "paused for the release", "the why stays in the log"
    assert SA.set_enabled(proj, "idea", False).exit == 2, "already disabled: nothing to do, said so"


def test_append_adds_one_entry_to_a_list_and_keeps_the_rest(proj):
    spec = {"triggers": [{"kind": "time", "cron": "0 9 * * *"}], "tz": "UTC", "action": NOTE}
    assert SA.job_add(proj, "j", spec).exit == 0
    extra = {"kind": "time", "at": "2030-01-01T00:00:00Z"}
    out = SA.job_append(proj, "j", "triggers", extra)
    assert out.exit == 0
    assert [t.get("cron") or t.get("at") for t in _state(proj).schedules["j"].triggers] == [
        "0 9 * * *",
        "2030-01-01T00:00:00Z",
    ]
    assert SA.job_append(proj, "j", "triggers", extra).exit == 2, "already there"
    assert SA.job_append(proj, "j", "tags", "nightly").exit == 0
    assert SA.job_append(proj, "j", "title", "x").exit != 0, "only list fields append"


def test_remove_needs_a_reason_keeps_history_and_frees_the_id_for_a_new_job(proj):
    assert SA.job_add(proj, "j", dict(DAILY)).exit == 0
    assert SA.job_remove(proj, "j", reason="").exit != 0
    assert SA.job_remove(proj, "j", reason="replaced by k").exit == 0
    assert _state(proj).schedules["j"].removed == "replaced by k"
    assert [e.kind for e in EventLog(proj, "reader").read_all() if e.subject == "j"][
        -1
    ] == "schedule.removed"


def test_a_job_defined_in_a_file_is_changed_where_it_lives(proj):
    d = proj / ".ddflow" / "schedules"
    d.mkdir(parents=True, exist_ok=True)
    (d / "filed.toml").write_text(
        'cadence = { every_days = 3 }\naction = { kind = "note", text = "x" }\n'
    )
    for out in (
        SA.job_edit(proj, "filed", {"title": "t"}),
        SA.set_enabled(proj, "filed", False),
        SA.job_append(proj, "filed", "tags", "x"),
    ):
        assert out.exit != 0 and "defined by file:" in out.reason, out.reason


# -- run now -----------------------------------------------------------------------------------------------------------


def test_run_now_runs_one_job_through_its_runner_and_dry_run_writes_nothing(proj):
    from ddflow.core import schedule_fire as SF
    from ddflow.services import schedule_tick as ST

    seen: list[str] = []

    def runner(ctx: ST.FireCtx) -> ST.FireResult:
        seen.append(ctx.key)
        return ST.FireResult(SF.RAN, "did it")

    ST.RUNNERS.register(runner, "note")
    try:
        assert SA.job_add(proj, "j", {**DAILY, "cadence": {"every_days": 30}}).exit == 0
        n = len(EventLog(proj, "reader").read_all())
        dry = SA.run_now(proj, "j", dry_run=True)
        assert dry.exit == 0 and dry.data["state"] == "would-fire" and not seen
        assert len(EventLog(proj, "reader").read_all()) == n, "a dry run writes nothing"
        out = SA.run_now(proj, "j")
        assert out.exit == 0 and out.data["state"] == "ran" and len(seen) == 1
        assert seen[0].startswith("j@manual-"), (
            "its own key: the next scheduled occurrence is not made done"
        )
        # an agent cannot run a job that is not enabled
        assert (
            SA.job_add(
                proj, "idea", {**DAILY, "cadence": {"every_days": 9}}, agent="w", via_mcp=True
            ).exit
            == 0
        )
        refused = SA.run_now(proj, "idea", agent="w", via_mcp=True)
        assert refused.exit == 3
    finally:
        ST.RUNNERS.unregister("note")


def test_run_now_with_no_runner_says_nothing_ran(proj):
    assert SA.job_add(proj, "j", dict(DAILY)).exit == 0
    out = SA.run_now(proj, "j")
    assert out.exit == 2 and "no runner" in out.reason


# -- bindings: the seam ----------------------------------------------------------------------------------------------


def test_bindings_answer_unavailable_until_sj_moments_registers_the_kind(proj):
    out = SA.binding(proj, "list")
    assert out.exit == 2 and out.data["unavailable"] is True and "SJ-moments" in out.reason
    SA.KINDS.register(lambda repo, verb, agent="": A.O.ok("schedule.binding", seen=verb), "binding")
    try:
        assert SA.binding(proj, "list").data["seen"] == "list"
    finally:
        SA.KINDS.unregister("binding")


# -- the CLI and the alias -----------------------------------------------------------------------------------------------


def test_the_cli_adds_edits_disables_and_removes_with_json_and_the_jobs_alias(proj):
    code, out, err = run_cli(
        proj, "--json", "schedule", "add", "nightly", "--cron", "30 2 * * *", "--tz", "UTC",
        "--action", json.dumps(NOTE), "--title", "nightly audit",
    )  # fmt: skip
    assert code == 0, (out, err)
    body = json.loads(out)
    assert body["enabled"] is True and len(body["next_fires"]) == 5
    code, out, _ = run_cli(proj, "--json", "jobs", "show", "nightly")
    assert code == 0 and json.loads(out)["title"] == "nightly audit"
    assert run_cli(proj, "schedule", "edit", "nightly", "--set", "jitter=3")[0] == 0
    assert _state(proj).schedules["nightly"].jitter == 3
    assert run_cli(proj, "schedule", "pause", "nightly", "--reason", "release week")[0] == 0
    assert _state(proj).schedules["nightly"].enabled is False
    assert run_cli(proj, "schedule", "enable", "nightly")[0] == 0
    assert run_cli(proj, "schedule", "append", "nightly", "tags", "ops")[0] == 0
    assert _state(proj).schedules["nightly"].tags == ["ops"]
    assert run_cli(proj, "schedule", "remove", "nightly")[0] != 0, "a reason is needed"
    assert run_cli(proj, "schedule", "remove", "nightly", "--reason", "done")[0] == 0
    code, out, _ = run_cli(proj, "schedule", "binding", "list")
    assert code == 2 and "SJ-moments" in out + _


def test_the_cli_refuses_a_duplicate_with_exit_3_and_a_bad_spec_with_exit_1(proj):
    base = ["schedule", "add", "a", "--every-days", "1", "--action", json.dumps(NOTE)]
    assert run_cli(proj, *base)[0] == 0
    assert run_cli(proj, *[*base[:2], "b", *base[3:]])[0] == 3
    assert run_cli(proj, *[*base[:2], "b", *base[3:], "--allow-duplicate"])[0] == 0
    assert (
        run_cli(proj, "schedule", "add", "c", "--cron", "nope", "--action", json.dumps(NOTE))[0]
        == 1
    )


def test_an_agent_identity_on_the_cli_proposes_and_cannot_enable(proj):
    code, out, err = run_cli(
        proj, "--json", "--agent", "worker-9", "schedule", "add", "idea", "--every-days", "2",
        "--action", json.dumps(NOTE),
    )  # fmt: skip
    assert code == 0, (out, err)
    assert json.loads(out)["proposed"] is True and _state(proj).schedules["idea"].enabled is False
    assert run_cli(proj, "--agent", "worker-9", "schedule", "enable", "idea")[0] == 3
