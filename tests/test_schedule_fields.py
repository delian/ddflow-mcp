"""The job schema extension (SJ-fields): triggers, when, action kind, time zone and DST policy,
misfire, overlap, retry, timeout, expiry, limits and ownership.

The fold carries every field (an old definition folds with the defaults), the pure validation in
`core/schedule_fields` refuses a broken or unknown value before anything is written, and the
fields only a source can set (layer, locked, origin, definition_hash) are refused from an author.
"""

from __future__ import annotations

import copy
from dataclasses import asdict

import pytest

from ddflow.core import schedule_fields as SF
from ddflow.core.eventkinds import EVENT_KINDS
from ddflow.core.events import Event
from ddflow.core.model import SCHEDULE_FIELDS, Schedule, fold

OLD = {"title": "old", "cadence": {"every_days": 7}, "mode": "fix", "tags": ["x"], "jitter": 3}
NEW = {
    "title": "new",
    "triggers": [
        {"kind": "time", "cron": "0 9 * * 1"},
        {"kind": "event", "event": "gate.failed", "match": {"gate": "ci"}, "cooldown_s": 600},
        {"kind": "threshold", "metric": "open_bugs", "op": ">=", "value": 10},
    ],
    "when": {
        "all": [
            {"fact": "main_red", "op": "==", "value": False},
            {"not": {"fact": "queue_idle", "op": "==", "value": True}},
        ]
    },
    "action": {"kind": "command", "argv": ["ddflow", "cadence", "--ran", "lessons_pass"]},
    "tz": "Europe/Sofia",
    "on_gap": "shift",
    "on_fold": "first",
    "misfire": "coalesce",
    "grace_s": 900,
    "overlap": "skip",
    "retry": {"max": 2},
    "timeout_s": 900,
    "expires_at": "2027-01-01T00:00:00Z",
    "max_runs": 100,
    "limits": {
        "max_runs_per_window": 4,
        "window_s": 3600,
        "backoff_base_s": 30,
        "backoff_max_s": 600,
    },
    "owner": "alice",
}


def _ev(kind: str, subject: str, data: dict, lamport: int) -> Event:
    return Event(
        kind=kind, subject=subject, data=data, lamport=lamport, agent="a", ts=f"t{lamport}"
    )


def norm(spec, **kw):
    return SF.normalize(spec, **kw)


# -- the fold ------------------------------------------------------------------------------------


def test_an_old_definition_folds_unchanged_with_the_new_fields_at_their_defaults():
    st = fold([_ev("schedule.defined", "j", OLD, 1)], strict=True)
    job = st.schedules["j"]
    assert (job.title, job.cadence, job.mode, job.jitter) == ("old", {"every_days": 7}, "fix", 3)
    assert job.triggers == [] and job.when == {} and job.action == {}
    assert (job.tz, job.on_gap, job.on_fold, job.overlap) == ("", "shift", "first", "skip")
    assert (job.misfire, job.grace_s, job.retry, job.timeout_s) == ("", 0, {}, 0)
    assert (job.expires_at, job.max_runs, job.limits, job.owner) == ("", 0, {}, "")
    assert (job.layer, job.origin, job.locked, job.definition_hash) == ("project", "", False, "")


def test_a_new_definition_folds_every_field_and_round_trips_through_replay():
    events = [_ev("schedule.defined", "j", NEW, 1)]
    st = fold(events, strict=True)
    job = st.schedules["j"]
    for name, want in NEW.items():
        assert getattr(job, name) == want, name
    again = fold(copy.deepcopy(events), strict=True).schedules["j"]
    assert asdict(again) == asdict(job)  # replay is deterministic
    assert Schedule(**asdict(job)) == job  # the dataclass round-trips through its own dict


def test_the_folded_job_shares_no_list_or_table_with_the_event():
    ev = _ev("schedule.defined", "j", copy.deepcopy(NEW), 1)
    job = fold([ev], strict=True).schedules["j"]
    ev.data["triggers"][0]["cron"] = "changed"
    ev.data["limits"]["window_s"] = 1
    ev.data["when"]["all"].clear()
    assert job.triggers[0]["cron"] == "0 9 * * 1"
    assert job.limits["window_s"] == 3600 and job.when["all"]


def test_an_update_changes_only_the_fields_it_carries_and_a_definition_replaces():
    st = fold(
        [
            _ev("schedule.defined", "j", NEW, 1),
            _ev("schedule.updated", "j", {"tz": "UTC", "overlap": "queue_one"}, 2),
        ],
        strict=True,
    )
    job = st.schedules["j"]
    assert (job.tz, job.overlap, job.owner, job.retry) == ("UTC", "queue_one", "alice", {"max": 2})
    st = fold(
        [_ev("schedule.defined", "j", NEW, 1), _ev("schedule.defined", "j", OLD, 2)], strict=True
    )
    job = st.schedules["j"]
    assert job.triggers == [] and job.tz == "" and job.owner == ""  # replaced, not merged


def test_an_event_cannot_carry_a_field_only_a_source_sets():
    data = {
        **NEW,
        "layer": "company",
        "locked": True,
        "origin": "policy",
        "definition_hash": "ab" * 32,
    }
    job = fold([_ev("schedule.defined", "j", data, 1)], strict=True).schedules["j"]
    assert (job.layer, job.locked, job.origin, job.definition_hash) == ("project", False, "", "")


def test_the_event_kind_declares_the_new_fields():
    declared = EVENT_KINDS["schedule.defined"].fields
    for name in NEW:
        assert name in declared, name
    assert not {"layer", "locked", "origin", "definition_hash"} & set(declared)
    assert set(SCHEDULE_FIELDS) >= set(NEW)


# -- a good definition ---------------------------------------------------------------------------


def test_a_full_new_definition_is_accepted_and_typed():
    out, errors = norm(dict(NEW))
    assert errors == []
    assert out["triggers"] == NEW["triggers"] and out["limits"] == NEW["limits"]
    assert out["action"]["argv"] == ["ddflow", "cadence", "--ran", "lessons_pass"]
    assert out["action"].get("mutating") is False  # read-only unless the definition says so


def test_a_legacy_cadence_only_definition_needs_nothing_new():
    out, errors = norm(dict(OLD))
    assert (
        errors == [] and out == {}
    )  # the legacy fields are services.schedule's; nothing new is added


def test_a_definition_needs_a_cadence_or_a_trigger_and_may_have_both():
    _, errors = norm({"title": "x"})
    assert any("cadence or a trigger" in e for e in errors)
    _, errors = norm({"triggers": [{"kind": "time", "every": "6h"}]})
    assert errors == []
    _, errors = norm(
        {"cadence": {"every_days": 1}, "triggers": [{"kind": "event", "event": "gate.failed"}]}
    )
    assert errors == []
    _, errors = norm({"title": "x"}, partial=True)  # an update names only what changes
    assert errors == []


# -- a broken one is refused before it is written ----------------------------------------------

BAD = [
    ("triggers", [{"kind": "cron"}], "kind"),
    ("triggers", [{"kind": "time"}], "exactly one"),
    ("triggers", [{"kind": "time", "at": "2026-12-01T09:00", "every": "1d"}], "exactly one"),
    ("triggers", [{"kind": "time", "cron": ""}], "cron"),
    ("triggers", [{"kind": "time", "cron": "x" * 500}], "cron"),
    ("triggers", [{"kind": "event"}], "event"),
    ("triggers", [{"kind": "event", "event": "gate.failed", "cooldown_s": -1}], "cooldown_s"),
    ("triggers", [{"kind": "event", "event": "gate.failed", "match": {"a b": 1}}], "match"),
    ("triggers", [{"kind": "event", "event": "e", "surprise": 1}], "surprise"),
    ("triggers", [{"kind": "threshold", "metric": "m", "op": "~", "value": 1}], "op"),
    ("triggers", [{"kind": "threshold", "metric": "m", "op": ">", "value": float("inf")}], "value"),
    ("triggers", "every day", "list"),
    ("triggers", [{"kind": "event", "event": "e"}] * (SF.MAX_TRIGGERS + 1), "at most"),
    ("when", {"all": []}, "all"),
    ("when", {"all": [{"fact": "f", "op": "~", "value": 1}]}, "op"),
    ("when", {"fact": "f", "op": "==", "value": {"nested": 1}}, "value"),
    ("when", {"all": [{"fact": "f", "op": "==", "value": 1}], "any": []}, "exactly one"),
    ("when", "main_green == true", "table"),
    ("action", {"kind": "shell", "argv": ["x"]}, "kind"),
    ("action", {"kind": "command", "argv": "ddflow status"}, "argv"),
    ("action", {"kind": "command", "argv": ["ddflow status"]}, "shell"),
    ("action", {"kind": "command", "argv": []}, "argv"),
    ("action", {"kind": "command", "argv": ["a"] * (SF.MAX_ARGV + 1)}, "at most"),
    ("action", {"kind": "command", "argv": ["ddflow\nrm"]}, "argv"),
    ("action", {"kind": "command", "argv": ["ddflow"], "surprise": 1}, "surprise"),
    ("action", {"kind": "prompt", "template": "t", "delivery": "teleport"}, "delivery"),
    ("action", {"kind": "prompt"}, "template"),
    ("action", {"kind": "file_item"}, "template"),
    ("action", {"kind": "notify", "text": "hi"}, "next_call"),
    ("action", {"kind": "note"}, "text"),
    ("tz", "+02:00", "tz"),
    ("tz", "Mars/Olympus Mons", "tz"),
    ("tz", 5, "tz"),
    ("on_gap", "explode", "on_gap"),
    ("on_fold", "twice", "on_fold"),
    ("misfire", "catch_up_all", "misfire"),
    ("grace_s", -1, "grace_s"),
    ("grace_s", True, "grace_s"),
    ("overlap", "stack", "overlap"),
    ("retry", {"max": 99}, "retry"),
    ("retry", {"max": 1, "forever": True}, "forever"),
    ("timeout_s", -5, "timeout_s"),
    ("timeout_s", SF.MAX_TIMEOUT_S + 1, "timeout_s"),
    ("expires_at", "next tuesday", "expires_at"),
    ("expires_at", "2027-01-01T00:00:00+02:00", "UTC"),
    ("max_runs", -1, "max_runs"),
    ("limits", {"max_runs_per_window": 4}, "window_s"),
    ("limits", {"backoff_base_s": 60, "backoff_max_s": 30}, "backoff_max_s"),
    ("limits", {"budget_usd": -1}, "budget_usd"),
    ("limits", {"mystery": 1}, "mystery"),
    ("owner", "a b", "owner"),
    ("owner", "x" * 200, "owner"),
]


@pytest.mark.parametrize(
    ("field", "value", "word"), BAD, ids=[f"{f}:{str(v)[:30]}" for f, v, _ in BAD]
)
def test_a_broken_field_is_refused_and_says_which(field, value, word):
    _, errors = norm({"cadence": {"every_days": 1}, field: value})
    assert errors, (field, value)
    assert any(word in e for e in errors), errors


def test_an_unknown_zone_name_is_refused_when_the_service_can_check_one():
    ok = lambda name: name in {"UTC", "Europe/Sofia"}  # noqa: E731 - the injected zone table
    assert norm({"cadence": {"every_days": 1}, "tz": "Europe/Sofia"}, zone_ok=ok)[1] == []
    _, errors = norm({"cadence": {"every_days": 1}, "tz": "Europe/Atlantis"}, zone_ok=ok)
    assert any("Europe/Atlantis" in e for e in errors)


def test_a_notify_action_needs_an_owner_a_next_call_and_names_them():
    spec = {
        "cadence": {"every_days": 1},
        "action": {"kind": "notify", "text": "red", "next_call": "ddflow brief"},
    }
    _, errors = norm(dict(spec))
    assert any("owner" in e for e in errors)  # r-alert-owner-next-call
    _, errors = norm({**spec, "owner": "alice"})
    assert errors == []


# -- what only a source may set ------------------------------------------------------------------


@pytest.mark.parametrize("name", ["layer", "locked", "origin", "definition_hash"])
def test_a_derived_field_cannot_be_set_by_an_author(name):
    _, errors = norm({"cadence": {"every_days": 1}, name: "company" if name == "layer" else True})
    assert any(name in e and "derived" in e for e in errors), errors


def test_an_agent_cannot_enable_a_job_and_its_definitions_start_disabled():
    _, errors = norm({"cadence": {"every_days": 1}, "enabled": True}, author="agent")
    assert any("agent" in e and "enable" in e for e in errors)
    out, errors = norm({"cadence": {"every_days": 1}}, author="agent")
    assert errors == [] and out["enabled"] is False
    out, errors = norm({"cadence": {"every_days": 1}, "enabled": False}, author="agent")
    assert errors == [] and out["enabled"] is False
    out, errors = norm({"cadence": {"every_days": 1}, "enabled": True}, author="person")
    assert (
        errors == [] and "enabled" not in out
    )  # a person's own value stands (the legacy checker's)


def test_an_agent_cannot_make_a_mutating_command_job():
    spec = {
        "cadence": {"every_days": 1},
        "action": {"kind": "command", "argv": ["ddflow", "gate", "run"], "mutating": True},
    }
    _, errors = norm(dict(spec), author="agent")
    assert any("mutating" in e and "person" in e for e in errors)
    _, errors = norm(dict(spec), author="person")
    assert errors == []


def test_the_layer_of_a_definition_comes_from_where_it_lives():
    assert SF.layer_of_source("log") == "project"
    assert SF.layer_of_source("file:.ddflow/schedules/j.toml") == "project"
    assert SF.layer_of_source("cadence") == "default"
    assert SF.layer_of_source("file:/etc/ddflow/policy.d/j.toml") == "company"
    assert SF.layer_of_source("file:/home/u/.config/ddflow/schedules/j.toml") == "user"
    assert SF.layer_of_source("anything else") == "project"
    assert set(SF.LAYERS) == {"default", "company", "user", "project", "local", "lane"}


# -- the misfire default depends on what the job does --------------------------------------------


@pytest.mark.parametrize(
    ("job", "want"),
    [
        (
            {
                "action": {"kind": "prompt", "template": "t"},
                "triggers": [{"kind": "time", "every": "1d"}],
            },
            "skip",
        ),
        (
            {
                "action": {"kind": "command", "argv": ["ddflow"]},
                "triggers": [{"kind": "time", "every": "1d"}],
            },
            "coalesce",
        ),
        (
            {
                "action": {"kind": "check", "argv": ["ddflow"]},
                "triggers": [{"kind": "time", "cron": "0 9 * * *"}],
            },
            "coalesce",
        ),
        (
            {
                "action": {"kind": "notify", "text": "t", "next_call": "n"},
                "triggers": [{"kind": "time", "at": "2026-12-01T09:00"}],
            },
            "run_once",
        ),
        (
            {
                "action": {"kind": "prompt", "template": "t"},
                "triggers": [{"kind": "time", "in": "5m"}],
            },
            "run_once",
        ),
        (
            {
                "action": {"kind": "command", "argv": ["x"]},
                "misfire": "skip",
                "triggers": [{"kind": "time", "every": "1d"}],
            },
            "skip",
        ),
        ({"cadence": {"every_days": 7}}, "skip"),
    ],
)
def test_the_effective_misfire_policy(job, want):
    assert SF.effective_misfire(Schedule(id="j", **job)) == want


def test_the_effective_grace_is_a_default_unless_the_job_sets_one():
    assert SF.effective_grace_s(Schedule(id="j", grace_s=120)) == 120
    one_shot = Schedule(id="j", triggers=[{"kind": "time", "at": "2026-12-01T09:00"}])
    assert SF.effective_grace_s(one_shot) == SF.ONE_SHOT_GRACE_S
    assert SF.effective_grace_s(Schedule(id="j", cadence={"every_days": 1})) == SF.DEFAULT_GRACE_S


# -- the core stays pure -------------------------------------------------------------------------


def test_the_validation_module_does_no_io_and_imports_no_zone_database():
    import inspect

    src = inspect.getsource(SF)
    for banned in ("import os", "import zoneinfo", "open(", "import socket", "subprocess", "Path("):
        assert banned not in src, banned


# -- through the service: the legacy fields and the new ones, merged ---------------------------------


def test_the_service_accepts_old_and_new_definitions_and_refuses_an_unknown_field():
    from ddflow.services import schedule as SV

    job, errors = SV.build("old", dict(OLD))
    assert errors == [] and job is not None and job.triggers == []
    job, errors = SV.build("new", dict(NEW))
    assert errors == [] and job is not None
    assert (
        job.tz == "Europe/Sofia"
        and job.limits["window_s"] == 3600
        and job.action["mutating"] is False
    )
    _, errors = SV.build("bad", {"cadence": {"every_days": 1}, "scope_glob": ["**"]})
    assert any("scope_glob" in e for e in errors)  # a misspelling cannot widen a job
    _, errors = SV.build("bad", {"cadence": {"every_days": 1}, "layer": "company"})
    assert any("layer" in e and "derived" in e for e in errors)
    _, errors = SV.build("bad", {"cadence": {"every_days": 1}, "tz": "Europe/Atlantis"})
    assert any("Europe/Atlantis" in e for e in errors)  # the service checks the zone database


def test_the_service_decides_the_author_an_agent_cannot_enable_and_starts_disabled():
    from ddflow.services import schedule as SV

    job, errors = SV.build("a", {"cadence": {"every_days": 1}}, author="agent")
    assert errors == [] and job is not None and job.enabled is False
    _, errors = SV.build("a", {"cadence": {"every_days": 1}, "enabled": True}, author="agent")
    assert any("enable" in e for e in errors)
    job, errors = SV.build("a", {"cadence": {"every_days": 1}, "enabled": True})
    assert errors == [] and job is not None and job.enabled is True
    _, errors = SV.normalize({"tz": "UTC", "limits": {"window_s": 0}}, partial=True)
    assert any("window_s" in e for e in errors)  # an update is checked too


def test_a_job_file_carries_the_new_fields_and_its_layer_comes_from_where_it_lives(tmp_path):
    from ddflow.services import schedule as SV

    d = tmp_path / ".ddflow" / "schedules"
    d.mkdir(parents=True)
    (d / "weekly.toml").write_text(
        'title = "weekly"\ntz = "UTC"\n[[triggers]]\nkind = "time"\ncron = "0 9 * * 1"\n'
        '[action]\nkind = "command"\nargv = ["ddflow", "cadence"]\n'
    )
    jobs, errors = SV.load_files(tmp_path)
    assert errors == [] and len(jobs) == 1
    job, source = jobs[0]
    assert job.triggers == [{"kind": "time", "cron": "0 9 * * 1"}] and job.tz == "UTC"
    assert SF.layer_of_source(source) == "project"


def test_an_oversize_when_is_refused_once_not_once_per_node():
    leaf = {"fact": "f", "op": "==", "value": 1}
    _, errors = norm(
        {"cadence": {"every_days": 1}, "when": {"all": [leaf] * 30 + [{"all": [leaf] * 30}]}}
    )
    assert len([e for e in errors if "deep and" in e]) == 1
    deep: dict = leaf
    for _ in range(SF.MAX_WHEN_DEPTH + 2):
        deep = {"not": deep}
    _, errors = norm({"cadence": {"every_days": 1}, "when": deep})
    assert len([e for e in errors if "deep and" in e]) == 1
