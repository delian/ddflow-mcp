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


# -- the one MCP action ----------------------------------------------------------------------------------------------------


def _tool(repo: Path, **arguments):
    """(failed, body, text): `ddflow_task action=schedule`, as an MCP client calls it. A refusal or
    a failure comes back with its reason as a second text item (and a `refusal` key for exit 3)."""
    from ddflow.surfaces.mcp import Server

    reply = Server(repo).handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "ddflow_task", "arguments": {"action": "schedule", **arguments}},
        }
    )
    res = reply["result"]
    items = [c["text"] for c in res["content"]]
    body = json.loads(items[0])
    failed = bool(res.get("isError")) or "refusal" in body or len(items) > 1
    return failed, body, " ".join(items[1:])


def test_the_mcp_action_adds_as_an_agent_so_the_job_is_proposed_disabled(proj):
    err, body, text = _tool(
        proj, args=["add", "idea", "cron=0 9 * * mon", "tz=UTC", f"action={json.dumps(NOTE)}"]
    )
    assert not err, body
    assert body["proposed"] is True and body["enabled"] is False and len(body["next_fires"]) == 5
    assert _state(proj).schedules["idea"].enabled is False
    err, body, text = _tool(proj, args=["enable", "idea"])
    assert err, "an agent over MCP cannot enable"
    assert "a person does" in text


def test_the_mcp_action_reads_edits_and_removes_with_options(proj):
    assert SA.job_add(proj, "j", dict(DAILY)).exit == 0
    err, body, _ = _tool(proj, args=["list"])
    assert not err and "j" in [r["id"] for r in body["rows"]]
    err, body, _ = _tool(proj, args=["edit", "j", "title=tightened", "jitter=4"])
    assert not err and sorted(body["changed"]) == ["jitter", "title"]
    err, body, _ = _tool(proj, args=["disable", "j", "@reason=release week"])
    assert not err and _state(proj).schedules["j"].enabled is False
    err, body, _ = _tool(proj, args=["remove", "j"])
    assert err, "a reason is required"
    err, body, _ = _tool(proj, args=["remove", "j", "@reason=done"])
    assert not err and _state(proj).schedules["j"].removed == "done"


def test_the_mcp_action_previews_and_refuses_what_the_grammar_refuses(proj):
    err, body, text = _tool(
        proj, args=["preview", "calendar", "monthly 3rd fri 09:00", "@tz=UTC", "@count=3"]
    )
    assert not err and len(body["next_fires"]) == 3
    err, body, text = _tool(proj, args=["preview", "cron", "not a cron"])
    assert err
    err, body, text = _tool(proj, args=["fly"])
    assert err and "unknown schedule verb" in text
    err, body, text = _tool(proj, args=[])
    assert err


def test_the_mcp_action_is_a_member_of_an_existing_family_not_a_new_top_level_tool(proj):
    from ddflow.surfaces.tools import families

    assert families.FAMILIES["ddflow_task"].members["schedule"] == "ddflow_schedule"
    assert "ddflow_schedule" not in families.FAMILY_TOOLS
    assert "ddflow_schedule" not in families.HOT_SINGLES


def test_the_cli_only_exemptions_for_the_schedule_verbs_are_gone():
    from ddflow.surfaces import exemptions as X

    assert not [p for p in X.EXEMPT_PATHS if p and p[0] in ("schedule", "jobs")]
    assert not {"schedule", "jobs"} & set(X.EXEMPT_WORDS)
    assert X.ROUTED_PATHS[("schedule", "add")][0] == "ddflow_schedule"
    assert X.ROUTED_PATHS[("jobs", "trigger", "evaluate")][0] == "ddflow_schedule"


def test_the_flag_list_the_parser_takes_is_the_list_the_tool_exempts():
    from ddflow.surfaces import mcp
    from ddflow.surfaces.commands import schedule_args as SX
    from ddflow.surfaces.declared import schedule as D

    assert SX.FLAGS == D.FLAGS
    # and the parser really has each of them (a flag the tool exempts that no verb takes is a stale entry)
    import argparse

    from ddflow.surfaces import cli

    p = cli.build_parser()
    sub = next(a for a in p._actions if isinstance(a, argparse._SubParsersAction))
    seen: set[str] = set()

    def walk(parser):
        seen.update(o for a in parser._actions for o in a.option_strings)
        for a in parser._actions:
            if isinstance(a, argparse._SubParsersAction):
                for child in a.choices.values():
                    walk(child)

    walk(sub.choices["schedule"])
    assert set(SX.FLAGS) <= seen, sorted(set(SX.FLAGS) - seen)
    assert mcp.TOOLS["ddflow_schedule"]


# -- B5380d7a672: the MCP action keeps tz= on add and edit ------------------------------------------------


def _job(repo: Path, jid: str):
    return fold(EventLog(repo, "r").read_all(), strict=False).schedules[jid]


def test_the_mcp_add_and_edit_keep_the_tz_word_and_preview_still_takes_it(proj):
    from ddflow.surfaces.commands import schedule_args as SXA

    note = 'action={"kind":"note","text":"nightly audit"}'
    out = SXA.run_args(proj, ["add", "nightly", "cron=30 2 * * *", "tz=UTC", note], agent="a")
    assert out.exit == 0, out.reason
    assert _job(proj, "nightly").tz == "UTC"
    out = SXA.run_args(proj, ["edit", "nightly", "tz=Europe/Sofia"], agent="a")
    assert out.exit == 0, out.reason
    assert _job(proj, "nightly").tz == "Europe/Sofia"
    shown = SXA.run_args(proj, ["preview", "cron", "0 9 * * mon", "tz=Europe/Sofia"], agent="a")
    assert shown.exit == 0, shown.reason
    assert shown.data["next_fires"][0]["local"].endswith(("+02:00", "+03:00"))  # Sofia, not UTC


def test_the_help_pages_mcp_add_example_saves_its_zone(proj):
    from ddflow.surfaces.commands import schedule_args as SXA

    help_text = (
        Path(__file__).resolve().parents[1] / "ddflow/templates/prompts/help/schedule.md"
    ).read_text(encoding="utf-8")
    examples = [json.loads(m) for m in __import__("re").findall(r"`(\[\"add\"[^`]*\])`", help_text)]
    assert examples
    for args in examples:
        assert SXA.run_args(proj, args, agent="a").exit == 0
        zone = next((w.split("=", 1)[1] for w in args if w.startswith("tz=")), "")
        if zone:
            assert _job(proj, args[1]).tz == zone, args


def test_the_mcp_tz_word_wins_over_a_definition_files_zone_like_the_cli(proj):
    from ddflow.surfaces.commands import schedule_args as SXA

    tmpl = proj / "tmpl.json"
    tmpl.write_text(
        json.dumps(
            {
                "triggers": [{"kind": "time", "cron": "0 9 * * mon"}],
                "tz": "UTC",
                "action": {"kind": "note", "text": "from a file"},
            }
        )
    )
    out = SXA.run_args(proj, ["add", "filed", f"@from_file={tmpl}", "tz=Europe/Sofia"], agent="a")
    assert out.exit == 0, out.reason
    assert _job(proj, "filed").tz == "Europe/Sofia"
    code, _o, err = run_cli(
        proj,
        "schedule",
        "add",
        "filed-cli",
        "--from-file",
        str(tmpl),
        "--tz",
        "Europe/Sofia",
        "--allow-duplicate",
    )
    assert code == 0, err
    assert _job(proj, "filed-cli").tz == "Europe/Sofia"


def test_an_empty_or_null_mcp_tz_word_behaves_as_the_cli_pair(proj):
    from ddflow.surfaces.commands import schedule_args as SXA

    note = 'action={"kind":"note","text":"z"}'
    assert (
        SXA.run_args(proj, ["add", "z", "cron=0 9 * * *", "tz=Europe/Sofia", note], agent="a").exit
        == 0
    )
    assert _job(proj, "z").tz == "Europe/Sofia"  # the zone the add was given is the one saved
    emptied = SXA.run_args(proj, ["edit", "z", "tz="], agent="a")
    assert emptied.exit == 0, emptied.reason
    assert _job(proj, "z").tz == ""  # the machine's zone again, as `--tz ""` does
    refused = SXA.run_args(proj, ["edit", "z", "title=renamed", "tz=null"], agent="a")
    assert refused.exit == 1 and "tz" in refused.reason
    assert _job(proj, "z").title != "renamed"  # nothing written
