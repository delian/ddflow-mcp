"""`ddflow metrics killed`: killed gate runs grouped by sender and gate (KL-kill-cause)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from conftest import run_cli

from ddflow.config import Config
from ddflow.core.events import Event
from ddflow.core.model import fold
from ddflow.services import metrics as M

NOW = 1_800_000_000.0


def _ev(kind, gate, evidence, ts="2027-01-15T07:00:00.000000Z", item="T1"):
    return Event(
        kind=kind, subject=item, data={"gate": gate, "evidence": evidence}, agent="a", ts=ts
    )


def _log():
    kill = lambda comm, lost: {  # noqa: E731
        "kill": {
            "signal": "SIGTERM",
            "sender": "known",
            "sender_pid": 7,
            "sender_comm": comm,
            "lost_s": lost,
        }
    }
    return [
        _ev("gate.unavailable", "ci", kill("claude", 300.0)),
        _ev("gate.unavailable", "ci", kill("claude", 100.0)),
        _ev("gate.unavailable", "unit_tests", kill("timeout", 60.0)),
        _ev(
            "gate.partial", "rubber_duck", {"terminated_by": "SIGTERM"}
        ),  # before the facts existed
        _ev("gate.unavailable", "ci", {"exit": -15, "elapsed_s": 50.0, "waited_s": 20.0}),
        _ev("gate.unavailable", "ci", {"exit": -11}),  # a crash is not a cut-off
        _ev("gate.passed", "ci", {"exit": 0}),
    ]


def _run(events, since=""):
    return M.run(events, fold(events, strict=False), Config(), NOW, view="killed", since=since)


def test_kills_group_by_sender_and_gate_with_lost_time():
    a = _run(_log())
    assert a.ok, a.reason
    m = a.metrics
    assert m["killed"] == 5
    assert m["with_sender_facts"] == 3
    senders = {r["sender_comm"]: r for r in m["by_sender"]}
    assert senders["claude"]["runs"] == 2 and senders["claude"]["lost_s"] == 400.0
    assert senders["timeout"]["runs"] == 1
    assert senders["unknown (not recorded)"]["runs"] == 2  # never dropped
    gates = {r["gate"]: r for r in m["by_gate"]}
    assert gates["ci"]["runs"] == 3 and gates["ci"]["lost_s"] == 430.0  # 300 + 100 + (50 - 20)
    assert "claude" in a.text and "by gate" in a.text


@pytest.mark.parametrize(
    ("sender", "known"), [({}, 0), ({"sender": "unreadable"}, 0), ({"sender": "known"}, 1)]
)
def test_unreadable_sender_does_not_count_as_known(sender, known):
    kill = {"signal": "SIGTERM", "sender_pid": 7, "sender_comm": "unreadable", **sender}
    report = _run([_ev("gate.unavailable", "ci", {"kill": kill})])
    assert report.ok, report.reason
    assert report.metrics["killed"] == 1
    assert report.metrics["with_sender_facts"] == known


def test_since_bounds_the_window():
    old = _ev(
        "gate.unavailable", "ci", {"terminated_by": "SIGHUP"}, ts="2026-01-01T00:00:00.000000Z"
    )
    a = _run([old, *_log()], since="1000d")
    assert a.metrics["killed"] == 6
    a = _run([old, *_log()], since="2027-01-01")
    assert a.metrics["killed"] == 5


def test_no_kill_is_exit_2_not_a_zero():
    a = _run([_ev("gate.passed", "ci", {"exit": 0})])
    assert not a.ok and not a.failed


def test_the_cli_view_is_listed_and_answers(repo):
    run_cli(repo, "init")
    code, out, _ = run_cli(repo, "--json", "metrics", "killed", "--since", "7d")
    assert code == 2, out  # an empty log has nothing killed
    assert json.loads(out)["view"] == "killed"


def test_a_negative_lost_time_is_clamped_to_zero():
    bad = _ev(
        "gate.unavailable",
        "ci",
        {"kill": {"signal": "SIGTERM", "sender_pid": 9, "sender_comm": "x", "lost_s": -5}},
    )
    assert _run([bad]).metrics["lost_s"] == 0.0
