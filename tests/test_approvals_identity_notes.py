"""B52859d5e96: an approval refusal names who requested the approval and who presents it, and
the standing pins rule says it needs the lease holder's identity.

Spending is NOT identity-bound (B86be969daf: the digest binds the action, not the actor), so
a lane whose DDFLOW_AGENT differed was left guessing why its approval did not apply. The
identity-bound part is the standing `pins_regenerate` rule, which answers the holder of
exactly one live lease and otherwise silently filed a request for a person.
"""

from __future__ import annotations

import time

import pytest

from ddflow.api import approvals as AP
from ddflow.api.setup import ConfigEdit, configure
from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import actors as A
from ddflow.services.approvals import consume as C
from ddflow.services.approvals import request as R
from ddflow.services.approvals.canon import Canon
from ddflow.services.ask import engine as E

T0 = time.time()
VERB = "gate.skip.failed_review"


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", "CLAUDECODE"):
        monkeypatch.delenv(var, raising=False)


def _canon(agent="asker", **over):
    base = {"verb": VERB, "agent": agent, "item": "fix-X", "target": "critic", "state": "s1"}
    base.update(over)
    return Canon(**base)


def _state(log):
    return fold(log.read_all(), strict=False)


def _pending(repo):
    log = EventLog(repo, "asker")
    filed = R.file(log, Config(), _state(log), _canon(), reason="r", now=T0)
    return log, filed


def test_a_refusal_for_another_identity_names_requester_and_presenter(repo):
    _log, filed = _pending(repo)
    got = C.spend(EventLog(repo, "other"), _canon("other"), filed.id, now=T0 + 1)
    assert not got.ok
    assert "requested by asker" in got.message and "presented as other" in got.message, got.message
    assert "binds the command, not the identity" in got.message, got.message


def test_the_same_identity_gets_no_identity_note(repo):
    log, filed = _pending(repo)
    got = C.spend(log, _canon("asker"), filed.id, now=T0 + 1)
    assert not got.ok and "presented as" not in got.message, got.message


def test_show_prints_who_requested_the_approval(repo):
    _log, filed = _pending(repo)
    out = AP.approvals_show(repo, filed.id)
    assert out.exit == 0 and "requested by: asker" in out.data["text"], out.data["text"]


def test_the_standing_pins_rule_says_it_needs_the_lease_holders_identity(repo):
    cfg = Config()
    cfg.approvals.policy = ["pins_regenerate"]
    log = EventLog(repo, "stranger")
    canon = Canon(
        verb="pins.regenerate", agent="stranger", item="readme-knobs", args={"only": "readme-knobs"}
    )
    got = C.operator_gate(log, cfg, canon, reason="r", now=T0)
    assert not got.ok and got.ask_id, got.message
    assert "standing pins rule" in got.message and "stranger" in got.message, got.message
    assert "DDFLOW_AGENT=<the agent holding your item's lease>" in got.message, got.message


def test_a_project_without_the_pins_rule_gets_no_such_note(repo):
    log = EventLog(repo, "stranger")
    canon = Canon(
        verb="pins.regenerate", agent="stranger", item="readme-knobs", args={"only": "readme-knobs"}
    )
    got = C.operator_gate(log, Config(), canon, reason="r", now=T0)
    assert not got.ok and "standing pins rule" not in got.message, got.message


@pytest.mark.parametrize("approval", ["request", "fixture-receipt"])
def test_config_approval_requires_a_named_agent(repo, monkeypatch, approval):
    monkeypatch.setenv("CLAUDECODE", "1")

    def abort_at_approval_boundary(*args, **kwargs):
        pytest.fail("a derived agent identity reached the approval boundary")

    monkeypatch.setattr(C, "operator_gate", abort_at_approval_boundary)
    result = configure(repo, ConfigEdit(set="ci.pins_precheck", value="false"), approval=approval)

    assert result.exit == 3
    assert "--agent" in result.reason and "DDFLOW_AGENT" in result.reason


def test_an_answered_approval_is_still_spent_by_another_identity(repo):
    """The note must not hide the rule it explains: another identity MAY spend an answer."""
    cfg = Config()
    log, filed = _pending(repo)
    person = A.resolve_actor(cfg, "me")
    E.answer(log, cfg, filed.id, "approved", actor=person, digest=filed.digest, level=0, now=T0)
    got = C.spend(EventLog(repo, "other"), _canon("other"), filed.id, now=T0 + 1)
    assert got.ok, got.message
