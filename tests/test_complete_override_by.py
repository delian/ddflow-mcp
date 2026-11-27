"""B650483d96e: a completion a STANDING RULE answered (no `--force`, no `--approval`) said
`forced: true` and the report called it "complete --force overrode", blaming the agent for an
override nobody made. The record now names who set the conditions aside (`override_by`):
the standing rule and its ask, an operator approval, or `--force`. `forced` stays true (the
conditions WERE set aside, and the overrides audit lists it) -- only the "who" is new.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from approvals_policy_support import _a_person_fixture, _only_unavailable_repo  # noqa: F401
from conftest import run_cli

from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import ledger as LG
from ddflow.services import report_gates as RG


def _completed(repo):
    return [e for e in EventLog(repo, "bot").read_all() if e.kind == "item.completed"][-1]


def test_a_standing_rule_completion_names_the_rule_not_force(repo):
    _only_unavailable_repo(repo, "unavailable")
    code, out, err = run_cli(
        repo, "--json", "complete", "T1", "--model", "claude-opus-4", agent="bot"
    )
    assert code == 0, (out, err)
    body = json.loads(out)
    ask = _completed(repo).data["approval"]["ask"]
    assert body["override_by"] == f"standing rule complete_unavailable ({ask})"
    ev = _completed(repo)
    assert ev.data["override_by"] == body["override_by"] and ev.data["forced"] is True


def test_the_report_says_the_rule_answered_not_complete_force(repo):
    _only_unavailable_repo(repo, "unavailable")
    assert run_cli(repo, "complete", "T1", "--model", "claude-opus-4", agent="bot")[0] == 0
    events = EventLog(repo, "bot").read_all()
    it = fold(events, strict=False).items["T1"]
    led = LG.build(events, "T1")
    said = RG.overrides(it, led, [], [])
    assert said and said[0].startswith("standing rule complete_unavailable"), said
    assert not any("--force" in s for s in said)


def test_a_real_force_is_still_called_force(repo):
    """A person's --force (no agent identity: the autouse fixture clears the harness
    markers) is accepted with no approval, and is named as what it is."""
    _only_unavailable_repo(repo, "failed")
    code, out, err = run_cli(
        repo, "--json", "complete", "T1", "--model", "claude-opus-4", "--force"
    )
    assert code == 0, (out, err)
    assert json.loads(out)["override_by"] == "--force"
    assert _completed(repo).data["override_by"] == "--force"


def test_the_overrides_audit_names_the_rule_and_its_approver(repo):
    from ddflow.config import Config
    from ddflow.services.approvals import overrides as OV

    _only_unavailable_repo(repo, "unavailable")
    assert run_cli(repo, "complete", "T1", "--model", "claude-opus-4", agent="bot")[0] == 0
    events = EventLog(repo, "bot").read_all()
    rows = [
        r
        for r in OV.rows(events, fold(events, strict=False), Config.load(repo))
        if r["kind"] == OV.FORCED
    ]
    assert rows and rows[-1]["approver"] == "policy:complete_unavailable"
    assert "standing rule complete_unavailable" in OV.line(rows[-1])


def test_each_kind_of_overrider_is_named():
    stamp = {"approved_by": "op", "via": "harness", "ask": "Q1"}
    assert LG.override_by({"approval": stamp}) == "approval (Q1) by op"
    pol = {"approved_by": "policy:x", "via": "policy", "policy": "x", "ask": "Q2"}
    assert LG.override_by({"approval": pol}) == "standing rule x (Q2)"
    assert LG.override_by({}) == "--force"


def test_an_event_from_before_the_field_is_still_named_from_its_stamp():
    pol = {
        "approved_by": "policy:complete_unavailable",
        "via": "policy",
        "policy": "complete_unavailable",
        "ask": "Q7",
    }
    old = {"forced": True, "overridden": ["unit_tests"], "approval": pol}
    assert LG.overrider(old) == "standing rule complete_unavailable (Q7)"
    assert LG.overrider({"forced": False}) == ""


def test_a_standing_rule_stamp_survives_the_deferred_spend_of_a_bug_closing_completion():
    """roborev 5426: a completion that also closes bugs spends its approval after the
    closure (`_spend_deferred`); an AUTOMATIC policy stamp (no --approval id) was spent
    again with an empty id and came back as {}, so the event lost its approver."""
    from types import SimpleNamespace

    from ddflow.api.lifecycle.complete import approval as AP

    pol = {
        "approved_by": "policy:complete_unavailable",
        "via": "policy",
        "policy": "complete_unavailable",
        "ask": "Q9",
    }
    v = SimpleNamespace(may_complete=False, blockers=["unit_tests unavailable"], unmet_gates=[])
    stamp, denied = AP._spend_deferred(None, None, "T1", v, [], "", "bot", {}, {"approval": pol})
    assert denied is None and stamp == {"approval": pol}
