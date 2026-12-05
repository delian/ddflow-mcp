"""A lane's foreign ids: handles another system gave it, kept on the lane ledger (CP-foreign-ids)."""

from __future__ import annotations

import json

import pytest
from conftest import run_cli

from ddflow.core.events import Event
from ddflow.infra.log import EventLog
from ddflow.services.lanes import foreign_ids as FI


def _ev(lane, backend="paseo", kind="agent-id", value="a1", ts="2026-12-05T10:00:00Z"):
    return Event(
        id=f"e-{lane}-{backend}-{kind}-{value}"[:40],
        ts=ts,
        agent="x",
        kind=FI.KIND,
        subject=lane,
        data={"backend": backend, "kind": kind, "value": value},
    )


def _foreign(repo, lane, backend, kind, value, agent="controller"):
    return run_cli(
        repo, "lanes", "foreign", lane, "--backend", backend, "--kind", kind, "--text", value,
        agent=agent,
    )  # fmt: skip


def _lane(repo, name="L1"):
    code, out, err = run_cli(repo, "--json", "lanes", "--all", agent="controller")
    assert code == 0, out + err
    return next(ln for ln in json.loads(out)["lanes"] if ln["name"] == name)


def test_a_later_record_of_the_same_backend_and_kind_replaces_the_earlier():
    got = FI.ledger(
        [_ev("L1", value="a1"), _ev("L1", kind="tmux", value="s:0.1"), _ev("L1", value="a2")]
    )
    assert [(f.kind, f.value) for f in got["L1"]] == [("tmux", "s:0.1"), ("agent-id", "a2")]


def test_the_cap_keeps_the_newest():
    evs = [_ev("L1", kind=f"k{i}", value=f"v{i}") for i in range(5)]
    assert [f.kind for f in FI.ledger(evs, 2)["L1"]] == ["k3", "k4"]


@pytest.mark.parametrize(
    "value", ["a b", "a<b>", "`rm`", "", "x" * 300, "a\x00b", "\x1b[2Kx", "line\nbreak", '"q"']
)
def test_a_hostile_value_in_the_log_is_never_folded(value):
    assert FI.ledger([_ev("L1", value=value)]) == {}


@pytest.mark.parametrize("token", ["", "Paseo", "a b", "../x", "x" * 41, "-a"])
def test_a_bad_backend_or_kind_in_the_log_is_never_folded(token):
    assert FI.ledger([_ev("L1", backend=token)]) == {}
    assert FI.ledger([_ev("L1", kind=token)]) == {}


def test_the_lane_view_shows_the_ids_in_json_and_text(repo):
    run_cli(repo, "init", agent="controller")
    for args in (("paseo", "agent-id", "ag-1"), ("tmux", "target", "work:0.1")):
        code, out, err = _foreign(repo, "L1", *args)
        assert code == 0, out + err
    lane = _lane(repo)
    assert {(f["backend"], f["kind"], f["value"]) for f in lane["foreign_ids"]} == {
        ("paseo", "agent-id", "ag-1"),
        ("tmux", "target", "work:0.1"),
    }
    code, out, _ = run_cli(repo, "lanes", "--all", agent="controller")
    assert "L1: foreign paseo/agent-id=ag-1, tmux/target=work:0.1" in out
    assert "\x1b" not in out


def test_recording_the_same_value_twice_writes_one_event_and_a_new_value_replaces(repo):
    run_cli(repo, "init", agent="controller")
    for value in ("ag-1", "ag-1", "ag-2"):
        assert _foreign(repo, "L1", "paseo", "agent-id", value)[0] == 0
    events = [e for e in EventLog(repo).read_all() if e.kind == FI.KIND]
    assert [e.data["value"] for e in events] == ["ag-1", "ag-2"]
    assert [f["value"] for f in _lane(repo)["foreign_ids"]] == ["ag-2"]


@pytest.mark.parametrize(
    ("backend", "kind", "value"),
    [
        ("Paseo", "id", "a"),
        ("paseo", "bad kind", "a"),
        ("paseo", "id", "a b"),
        ("paseo", "id", "a<b>"),
    ],
)
def test_an_invalid_record_is_refused_and_writes_nothing(repo, backend, kind, value):
    run_cli(repo, "init", agent="controller")
    code, out, err = _foreign(repo, "L1", backend, kind, value)
    assert code == 3, out + err
    assert not [e for e in EventLog(repo).read_all() if e.kind == FI.KIND]


def test_a_lane_that_only_has_foreign_ids_is_listed(repo):
    run_cli(repo, "init", agent="controller")
    assert _foreign(repo, "ghostless", "orca", "terminal", "t-9")[0] == 0
    assert _lane(repo, "ghostless")["foreign_ids"][0]["value"] == "t-9"


def test_the_kind_is_registered_with_its_handler():
    from ddflow.core import eventkinds as EK
    from ddflow.core.model import HANDLERS

    assert FI.KIND in HANDLERS
    assert FI.KIND in EK.EVENT_KINDS


def test_the_text_line_keeps_every_id_whole_past_one_value_cap(repo):
    run_cli(repo, "init", agent="controller")
    long_value = "v" * FI.VALUE_CAP
    for kind in ("one", "two", "three"):
        assert _foreign(repo, "L1", "paseo", kind, long_value)[0] == 0
    code, out, _ = run_cli(repo, "lanes", "--all", agent="controller")
    assert f"paseo/three={long_value}" in out
    assert out.count(long_value) == 3
