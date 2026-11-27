"""DM-record: daemon declarations use the shared data-kind/event-record engine.

No test in this module starts, stops, attaches to or inspects a real helper process.
"""

from __future__ import annotations

import json

import pytest
from conftest import run_cli

import ddflow.api.record_kind_data as KDA
from ddflow.api import _base
from ddflow.api import record_lifecycle as LC
from ddflow.api import records as R
from ddflow.api.records import _verbs as RV
from ddflow.core import daemons as D
from ddflow.core import outcome as O
from ddflow.core.model import fold
from ddflow.surfaces.mcp import Server


def _fields(**overrides):
    fields = {
        "kind": "scheduler",
        "command": "ddflow schedule tick",
        "owner": "owner-a",
        "started_by": "ddflow",
        "supervisor": "detached-child",
        "scope": "project",
        "policy": "off",
    }
    fields.update(overrides)
    return fields


def test_shipped_daemon_kind_declares_safe_record_defaults():
    kind = R.KINDS["daemon"]

    assert kind.def_kind == "daemon"
    assert kind.surfaced is False
    fields = {f.name: f for f in kind.fields}
    assert fields["state"].default is None  # lifecycle.initial applies only to new records
    assert fields["enabled"].default is False
    assert fields["started_by"].choices == ("ddflow", "operator")
    assert fields["native_attach"].default == "unsupported"
    assert fields["subscription"].default == "unsupported"
    assert fields["checkpoint"].default == "unsupported"
    assert "enabled" not in kind.filters  # generic where values are text, not typed booleans
    assert kind.rules is not None
    assert kind.rules.lifecycle is not None
    assert kind.rules.lifecycle.initial == "stopped"


def test_lifecycle_sensitive_verbs_are_explicitly_supported_or_declined():
    kind = R.KINDS["daemon"]
    assert "independent lifecycle histories" in kind.declined["merge"]
    assert "causal owner/state history" in kind.declined["split"]
    assert "revise" in kind.verbs
    assert "revise" not in kind.declined


def _add_running(repo):
    kind = R.KINDS["daemon"]
    added = R.record_add(
        repo, kind, "tick", _fields(findings=["declaration only"]), agent="agent-a"
    )
    assert added.exit == O.OK, added.reason
    assert R.record_edit(repo, kind, "tick", {"state": "starting"}).exit == 0
    assert R.record_edit(repo, kind, "tick", {"state": "running"}).exit == 0
    return kind


def test_record_create_read_and_repeated_update_are_durable_and_idempotent(repo):
    kind = _add_running(repo)

    shown = R.record_show(repo, kind, "tick")
    assert shown.data["fields"]["state"] == "running"
    assert shown.data["fields"]["enabled"] is False
    assert shown.data["fields"]["findings"] == ["declaration only"]
    assert shown.data["by"] == "agent-a"

    repeated = R.record_edit(repo, kind, "tick", {"state": "running"})
    assert repeated.exit == O.NOTHING
    assert R.record_show(repo, kind, "tick").data["history_total"] == 3


def test_merge_declines_lifecycle_bypass_without_writes(repo):
    kind = R.KINDS["daemon"]
    assert R.record_add(repo, kind, "a", _fields()).exit == O.OK
    assert R.record_add(repo, kind, "b", _fields()).exit == O.OK
    assert R.record_edit(repo, kind, "b", {"state": "starting"}).exit == O.OK
    assert R.record_edit(repo, kind, "b", {"state": "running"}).exit == O.OK
    before = len(_base._load(repo)[0].read_all())

    out = LC.record_merge(repo, kind, ["b"], into="a", take=["state=b"], reason="test")

    assert out.exit == O.REFUSED
    assert "independent lifecycle histories" in out.reason
    assert len(_base._load(repo)[0].read_all()) == before
    assert R.record_show(repo, kind, "a").data["fields"]["state"] == "stopped"
    assert R.record_show(repo, kind, "b").data["fields"]["state"] == "running"
    assert R.record_edit(repo, kind, "a", {"state": "starting"}).exit == O.OK
    assert R.record_edit(repo, kind, "a", {"state": "running"}).exit == O.OK


def test_split_declines_initial_state_bypass_without_writes(repo):
    kind = R.KINDS["daemon"]
    assert R.record_add(repo, kind, "live", _fields()).exit == O.OK
    assert R.record_edit(repo, kind, "live", {"state": "starting"}).exit == O.OK
    assert R.record_edit(repo, kind, "live", {"state": "running"}).exit == O.OK
    before = len(_base._load(repo)[0].read_all())
    parts = [
        "one:kind=scheduler,owner=operator,command=first,state=running",
        "two:kind=scheduler,owner=operator,command=second,state=running",
    ]

    out = LC.record_split(repo, kind, "live", parts=parts, reason="test")

    assert out.exit == O.REFUSED
    assert "causal owner/state history" in out.reason
    assert len(_base._load(repo)[0].read_all()) == before
    assert R.record_show(repo, kind, "live").data["fields"]["state"] == "running"


def test_revise_preserves_omitted_state_and_checks_explicit_transitions(repo):
    kind = R.KINDS["daemon"]
    assert R.record_add(repo, kind, "detached", _fields()).exit == O.OK
    detached = R.record_edit(repo, kind, "detached", {"state": "detached"})
    assert detached.exit == O.OK

    out = R.record_revise(repo, kind, "detached", _fields(owner="new-owner"), reason="new owner")

    assert out.exit == O.OK, out.reason
    fields = R.record_show(repo, kind, "detached").data["fields"]
    assert fields["state"] == "detached" and fields["owner"] == "new-owner"
    assert R.record_edit(repo, kind, "detached", {"state": "starting"}).exit == O.OK
    assert R.record_edit(repo, kind, "detached", {"state": "running"}).exit == O.OK
    running = R.record_revise(repo, kind, "detached", _fields(owner="run-owner"), reason="run")
    assert running.exit == O.OK, running.reason
    fields = R.record_show(repo, kind, "detached").data["fields"]
    assert fields["state"] == "running" and fields["owner"] == "run-owner"
    good = R.record_revise(
        repo, kind, "detached", _fields(owner="degraded-owner", state="degraded"), reason="bad"
    )
    assert good.exit == O.OK, good.reason

    before = len(_base._load(repo)[0].read_all())
    bad = R.record_revise(
        repo, kind, "detached", _fields(owner="bad-owner", state="stopped"), reason="bad"
    )
    assert bad.exit == O.FAIL and "cannot go from 'degraded' to 'stopped'" in bad.reason
    assert len(_base._load(repo)[0].read_all()) == before
    fields = R.record_show(repo, kind, "detached").data["fields"]
    assert fields["state"] == "degraded" and fields["owner"] == "degraded-owner"


def test_tombstone_history_contains_each_causal_transition(repo):
    kind = _add_running(repo)
    removed = R.record_remove(repo, kind, "tick", reason="declaration archived")

    assert removed.exit == 0
    history = LC.record_history(repo, kind, "tick", diff=True)
    assert history.data["total"] == 4
    assert [e["event"] for e in history.data["entries"]] == [
        "def.recorded",
        "def.updated",
        "def.updated",
        "def.retired",
    ]


def test_fold_replays_the_same_history_twice(repo):
    kind = _add_running(repo)
    assert R.record_remove(repo, kind, "tick", reason="declaration archived").exit == 0

    events = _base._load(repo)[0].read_all()
    first = fold(events, strict=False)
    second = fold(list(events), strict=False)
    assert first.defs == second.defs
    assert first.defs["daemon:tick"].history == second.defs["daemon:tick"].history


def test_restore_returns_the_original_declaration_with_causal_history(repo):
    kind = R.KINDS["daemon"]
    assert R.record_add(repo, kind, "tick", _fields(findings=["original"])).exit == O.OK
    original = R.record_show(repo, kind, "tick").data["fields"]
    changed = {"owner": "owner-b", "command": "different command", "findings": ["changed"]}
    assert R.record_edit(repo, kind, "tick", changed).exit == O.OK
    assert R.record_edit(repo, kind, "tick", {"state": "starting"}).exit == O.OK
    assert R.record_edit(repo, kind, "tick", {"state": "running"}).exit == O.OK
    assert R.record_remove(repo, kind, "tick", reason="declaration archived").exit == O.OK

    restored = LC.record_restore(repo, kind, "tick", to=1, reason="review original declaration")

    assert restored.exit == O.OK, restored.reason
    shown = R.record_show(repo, kind, "tick").data
    assert shown["fields"] == original
    assert shown["fields"]["state"] == "stopped"
    assert shown["status"] == "active"
    history = LC.record_history(repo, kind, "tick").data
    assert history["total"] == 6
    last = history["entries"][-1]
    assert last["event"] == "def.recorded"
    assert last["restored_from"] and last["reason"] == "review original declaration"
    assert R.record_edit(repo, kind, "tick", {"state": "starting"}).exit == O.OK


def test_typed_projection_roundtrip_migration_and_unavailable_facts(repo):
    kind = R.KINDS["daemon"]
    fields = _fields(
        state="stopped",
        enabled=False,
        handle_ref="lane/native-1",
        checkpoint_ref="checkpoints/tick-1",
        shards=["events/a.mark", "events/b.mark"],
        findings=["not a launch"],
        partial_errors=["native attach unavailable"],
    )
    assert R.record_add(repo, kind, "tick", fields, agent="agent-a").exit == 0
    stored = _base._load(repo)[2].defs["daemon:tick"]
    del stored.fields["schema_version"]  # an unversioned historical record needs migration

    record = D.DaemonRecord.from_def(stored)
    assert record.started_by is D.StartedBy.DDFLOW
    assert record.state is D.DaemonState.STOPPED
    assert record.scope is D.DaemonScope.PROJECT
    assert record.policy is D.DaemonPolicy.OFF
    assert record.schema_version == D.SCHEMA_VERSION
    assert record.actor == "agent-a"

    rendered = record.to_fields()
    assert rendered["checkpoint_ref"] == "checkpoints/tick-1"
    assert rendered["shards"] == ["events/a.mark", "events/b.mark"]
    again = D.DaemonRecord.from_fields("tick", rendered)
    assert again.to_fields() == rendered

    facts = again.facts()
    assert facts.liveness == "stale_not_live"
    assert facts.launch_authorized is False
    assert facts.actor_confidence == "declared"
    assert facts.availability == "unavailable"
    assert any("native_attach" in reason for reason in facts.reasons)


def test_shared_sensitivity_label_roundtrips_without_inventing_one(repo):
    kind = R.KINDS["daemon"]
    assert R.record_add(repo, kind, "labelled", _fields(sensitivity="restricted")).exit == O.OK
    assert R.record_add(repo, kind, "plain", _fields()).exit == O.OK

    st = _base._load(repo)[2]
    labelled = D.DaemonRecord.from_def(st.defs["daemon:labelled"])
    plain = D.DaemonRecord.from_def(st.defs["daemon:plain"])

    assert labelled.sensitivity == "restricted"
    assert labelled.to_fields()[D.LABEL_FIELD] == "restricted"
    assert D.DaemonRecord.from_fields("labelled", labelled.to_fields()).sensitivity == "restricted"
    assert plain.sensitivity is None
    assert D.LABEL_FIELD not in plain.to_fields()


def test_project_defined_daemon_schema_remains_readable(repo):
    original = R.KINDS["daemon"]
    path = repo / KDA.PROJECT_DIR / "daemon.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        """name = "daemon"
summary = "project daemon declaration with a site note"
title = "command"
text = ["command", "site_note"]
[[field]]
name = "kind"
required = true
[[field]]
name = "command"
default = ""
[[field]]
name = "owner"
required = true
[[field]]
name = "site_note"
default = ""
"""
    )
    KDA.load_project(repo)
    try:
        fields = {
            "kind": "scheduler",
            "command": "declared only",
            "owner": "operator-a",
            "site_note": "west",
        }
        assert R.record_add(repo, R.KINDS["daemon"], "extended", fields).exit == O.OK

        shown = R.record_show(repo, R.KINDS["daemon"], "extended")
        assert shown.exit == O.OK, shown.reason
        assert shown.data["fields"] == fields
        facts = shown.data["daemon_facts"]
        assert facts["availability"] == "unavailable"
        assert facts["liveness"] == "unknown"
        assert facts["capabilities"] == {}
        assert "site_note" in facts["projection_error"]

        code, out, err = run_cli(repo, "record", "daemon", "show", "extended")
        assert code == 0, err
        assert "west" in out
        reply = Server(repo).handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "ddflow_record",
                    "arguments": {"args": ["daemon", "show", "extended"]},
                },
            }
        )
        result = reply["result"]
        assert not result.get("isError"), result
        assert json.loads(result["content"][0]["text"])["fields"] == fields
    finally:
        R.forget("daemon")
        R.declare(original)


def test_record_show_projection_uses_one_returned_record(repo, monkeypatch):
    original_show = RV.DEFS.def_show

    def add_then_show(*args, **kwargs):
        assert (
            R.record_add(repo, R.KINDS["daemon"], "between", _fields(owner="operator-a")).exit
            == O.OK
        )
        return original_show(*args, **kwargs)

    monkeypatch.setattr(RV.DEFS, "def_show", add_then_show)

    shown = R.record_show(repo, R.KINDS["daemon"], "between")

    assert shown.exit == O.OK, shown.reason
    assert shown.data["fields"]["owner"] == "operator-a"
    assert shown.data["daemon_facts"]["liveness"] == "stale_not_live"


@pytest.mark.parametrize("raw", [None, [], "scope", 42])
def test_typed_projection_rejects_non_mapping_json(raw):
    with pytest.raises(TypeError, match="daemon fields must be a mapping"):
        D.DaemonRecord.from_fields("invalid", raw)


def test_missing_command_and_unknown_native_capability_are_unavailable():
    record = D.DaemonRecord.from_fields(
        "missing", _fields(command="", native_attach="unknown", subscription="supported")
    )

    facts = record.facts()

    assert facts.command_available is False
    assert facts.availability == "unavailable"
    assert any("command" in reason for reason in facts.reasons)
    assert any("native_attach" in reason for reason in facts.reasons)
    assert not any("subscription" in reason for reason in facts.reasons)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"state": "alive"}, "state must be one of"),
        ({"started_by": "root"}, "started_by must be one of"),
        ({"policy": "allow-all"}, "policy must be one of"),
        ({"native_attach": "attached"}, "native_attach must be one of"),
        ({"schema_version": 2}, "schema_version must be 1"),
        ({"owner": "owner token=secret"}, "owner is an opaque identity"),
        ({"supervisor": "native password=secret"}, "supervisor is an opaque id"),
        ({"handle_ref": "token=secret"}, "handle_ref is a non-secret"),
        ({"checkpoint_ref": "secret=secret"}, "checkpoint_ref is a non-secret"),
        ({"shards": ["/host/private.mark"]}, "each shard is a non-secret"),
        ({"job": "job token=secret"}, "job is an opaque existing job-record id"),
        (
            {"handle_ref": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2ln"},
            "handle_ref is a non-secret",
        ),
        ({"checkpoint_ref": "AKIA0000000000000000"}, "checkpoint_ref is a non-secret"),
        ({"handle_ref": "user:hunter2@db.internal"}, "handle_ref is a non-secret"),
        ({"shards": ["C:/Windows/System32/drivers"]}, "each shard is a non-secret"),
        ({"owner": "owner\n"}, "owner is an opaque identity"),
        ({"supervisor": "native\n"}, "supervisor is an opaque id"),
        ({"shards": ["events/one\n"]}, "each shard is a non-secret"),
    ],
)
def test_invalid_values_and_secret_shaped_references_are_refused(repo, change, message):
    out = R.record_add(repo, R.KINDS["daemon"], "bad", _fields(**change))

    assert out.exit == O.FAIL
    assert message in out.reason
    assert R.record_show(repo, R.KINDS["daemon"], "bad").exit == O.FAIL


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"enabled": "false"}, "enabled must be a boolean"),
        ({"command": None}, "command must be a string"),
        ({"shards": "web"}, "shards must be a sequence of strings"),
        ({"findings": "finding"}, "findings must be a sequence of strings"),
        ({"partial_errors": "error"}, "partial_errors must be a sequence of strings"),
    ],
)
def test_typed_projection_refuses_wrong_raw_json_types(change, message):
    with pytest.raises(ValueError, match=message):
        D.DaemonRecord.from_fields("bad", _fields(**change))


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("kind", None, "kind must be a string"),
        ("kind", False, "kind must be a string"),
        ("command", None, "command must be a string"),
        ("enabled", "false", "enabled must be a boolean"),
        ("shards", ["one"], "shards must be a tuple of strings"),
        ("schema_version", "1", "schema_version must be 1"),
        ("started_by", "root", "StartedBy"),
        ("sensitivity", 2, "sensitivity must be a string"),
    ],
)
def test_direct_projection_refuses_malformed_runtime_types(field, value, message):
    fields = {"id": "bad", "kind": "watch", "command": "", "owner": "operator"}
    fields[field] = value

    with pytest.raises(ValueError, match=message):
        D.DaemonRecord(**fields)


@pytest.mark.parametrize(
    ("field", "value", "expected"),
    [
        ("started_by", "operator", D.StartedBy.OPERATOR),
        ("scope", "user", D.DaemonScope.USER),
        ("policy", "listed", D.DaemonPolicy.LISTED),
        ("state", "starting", D.DaemonState.STARTING),
        ("native_attach", "unknown", D.Capability.UNKNOWN),
        ("subscription", "supported", D.Capability.SUPPORTED),
        ("checkpoint", "unsupported", D.Capability.UNSUPPORTED),
        ("evidence", "historical", D.Evidence.HISTORICAL),
    ],
)
def test_direct_projection_normalizes_declared_enum_fields(field, value, expected):
    fields = {"id": "typed", "kind": "watch", "command": "x", "owner": "operator"}
    fields[field] = value

    record = D.DaemonRecord(**fields)

    assert getattr(record, field) is expected
    assert record.to_fields()[field] == expected.value
    assert record.facts().liveness == "stale_not_live"


def test_opaque_dotted_non_bearer_references_remain_valid(repo):
    fields = _fields(
        owner="node1.cluster.prod",
        supervisor="node1.cluster.prod",
        job="jobs.daily.prod",
        owner_epoch="2026.11.25",
        idempotency_key="job.42.attempt",
        handle_ref="cap.42.v1",
        checkpoint_ref="checkpoints.42.v1",
        shards=["events.42.v1"],
    )

    out = R.record_add(repo, R.KINDS["daemon"], "dotted", fields)

    assert out.exit == O.OK, out.reason
    shown = R.record_show(repo, R.KINDS["daemon"], "dotted").data["fields"]
    assert {key: shown[key] for key in fields} == fields


def test_new_record_cannot_claim_running_or_unknown_fields(repo):
    running = R.record_add(repo, R.KINDS["daemon"], "live", _fields(state="running"))
    unknown = R.record_add(repo, R.KINDS["daemon"], "unknown", _fields(token="secret"))
    with pytest.raises(ValueError, match="schema_version"):
        D.migrate_fields(_fields(schema_version=99))

    assert running.exit == O.FAIL and "starts state 'stopped'" in running.reason
    assert unknown.exit == O.FAIL and "has no field 'token'" in unknown.reason


def test_generic_cli_and_mcp_share_the_daemon_record(repo):
    args = (
        "record",
        "daemon",
        "add",
        "watch-local",
        "--set",
        "kind=watch",
        "--set",
        "owner=operator-a",
        "--set",
        "started_by=operator",
        "--set",
        "supervisor=disabled",
        "--set",
        "command=ddflow tick",
    )
    code, _out, err = run_cli(repo, *args, agent="operator")
    assert code == 0, err

    code, out, err = run_cli(repo, "--json", "record", "daemon", "show", "watch-local")
    assert code == 0, err
    fields = json.loads(out)["fields"]
    assert fields["started_by"] == "operator"
    assert fields["supervisor"] == "disabled"
    assert fields["state"] == "stopped" and fields["enabled"] is False

    def call(**arguments):
        reply = Server(repo).handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "ddflow_record", "arguments": arguments},
            }
        )
        result = reply["result"]
        assert not result.get("isError"), result
        return json.loads(result["content"][0]["text"])

    edited = call(args=["daemon", "edit", "watch-local", "state=starting"])
    assert edited["changed"] == ["state"]
    found = call(args=["daemon", "search", "@query=ddflow tick", "@mode=exact"])
    assert [row["id"] for row in found["rows"]] == ["watch-local"]
    removed = call(args=["daemon", "remove", "watch-local", "@reason=test archive"])
    assert removed["id"] == "watch-local"
    history = call(args=["daemon", "history", "watch-local"])
    assert history["total"] == 3
    assert history["entries"][-1]["event"] == "def.retired"


def test_kind_supports_bounded_participation_and_export_metadata(repo):
    kind = R.KINDS["daemon"]
    assert kind.resource and kind.recall
    assert kind.export is not None
    assert kind.export.meta == (
        "owner",
        "started_by",
        "supervisor",
        "scope",
        "policy",
        "state",
        "enabled",
    )
    assert kind.feed is not None and kind.feed.binding is False

    assert R.record_add(repo, kind, "tick", _fields()).exit == O.OK
    assert R.record_add(repo, kind, "backup", _fields()).exit == O.OK
    resources = Server(repo).handle({"jsonrpc": "2.0", "id": 1, "method": "resources/list"})
    assert "ddflow://records/daemon" in [r["uri"] for r in resources["result"]["resources"]]
    listed = R.record_list(repo, kind, limit=1)
    assert listed.data["limit"] == 1
    assert listed.data["total"] == 2
    assert len(listed.data["rows"]) == 1
