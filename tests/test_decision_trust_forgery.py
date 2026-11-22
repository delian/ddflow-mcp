"""B77e80b2991: an agent cannot make a decision `trust=operator` by writing `--by operator`.

Operator trust used to rest on the recorder's own `by` value, so any agent could label its
own decision "decided by the operator" and have it shown, and obeyed, as binding. Now the
operator's word needs the id of an ANSWERED ask a person gave (the attest path: a terminal
answer or an attested chat answer); without one the decision is stored as an agent's, the
claim is kept beside it (`claimed_by`) and `doctor` names it.
"""

from __future__ import annotations

import pytest

from ddflow.api import decisions as DEC
from ddflow.api import reporting
from ddflow.config import Config
from ddflow.core import provenance as PV
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import actors as A
from ddflow.services.ask import engine as E

T0 = 1_800_000_000.0


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", "CLAUDECODE"):
        monkeypatch.delenv(var, raising=False)


def _state(repo):
    return fold(EventLog(repo).read_all(), strict=False)


def _answered_ask(repo, *, text="use sqlite"):
    """A question a person answered at the terminal: the operator's word, on the log."""
    log, cfg = EventLog(repo, "asker"), Config()
    ask = E.request(log, cfg, subject="storage", kind="question", text="which store?", now=T0)
    E.answer(log, cfg, ask.id, E.ANSWERED_WORD, actor=A.resolve_actor(cfg, "me"), text=text, now=T0)
    return ask.id


def _add(repo, did, *, by="operator", ask=""):
    extra = {"ask": ask} if ask else {}
    out = DEC.decision_add(
        repo,
        DEC.Draft(title=f"title {did}", decision=f"{did} MUST hold", id=did, by=by, **extra),
        agent="mem-agent",
    )
    assert out.exit == 0, out.reason
    return out


def _origin(repo, did):
    return PV.decision_origin(_state(repo).decisions[did])


def test_an_agent_claiming_operator_without_an_answer_is_stored_as_an_agent(repo):
    out = _add(repo, "D-forged")
    d = _state(repo).decisions["D-forged"]
    assert d.decided_by != "operator", d.decided_by
    assert _origin(repo, "D-forged").trust == PV.AGENT
    assert out.data["trust"] == "agent"
    assert out.data["forged_trust"] == "operator"


def test_an_answered_ask_makes_it_the_operators(repo):
    ask = _answered_ask(repo)
    out = _add(repo, "D-real", ask=ask)
    assert _origin(repo, "D-real").trust == PV.OPERATOR
    assert out.data["trust"] == "operator"
    assert "forged_trust" not in out.data


@pytest.mark.parametrize("how", ["unknown", "pending", "withdrawn", "agent_forged"])
def test_an_ask_that_is_not_a_persons_answer_does_not_count(repo, how):
    log, cfg = EventLog(repo, "asker"), Config()
    ask = "Qnosuchask"
    if how != "unknown":
        ask = E.request(log, cfg, subject="s", kind="question", text="?", now=T0).id
    if how == "withdrawn":
        E.withdraw(log, ask, actor=A.resolve_actor(cfg, "asker", requested_agent="asker"), now=T0)
    if how == "agent_forged":  # an `ask.answered` line written by hand: no recorded source
        log.append("ask.answered", ask, {"id": ask, "outcome": "answered", "answer": "yes"})
    out = _add(repo, "D-x", ask=ask)
    assert _origin(repo, "D-x").trust == PV.AGENT
    assert out.data["forged_trust"] == "operator"


def test_one_answered_ask_vouches_for_one_decision(repo):
    """kimi-k3's finding: borrowing an answered ask id for other words was the forgery again."""
    ask = _answered_ask(repo)
    _add(repo, "D-first", ask=ask)
    out = _add(repo, "D-second", ask=ask)
    assert _origin(repo, "D-first").trust == PV.OPERATOR
    assert _origin(repo, "D-second").trust == PV.AGENT
    assert out.data["forged_trust"] == "operator"
    # re-recording the same decision id is not a second use of its own answer
    log, cfg = EventLog(repo), Config()
    again = DEC._trust_fields(_state(repo), cfg, log.read_all(), "D-first", DEC.Draft(
        title="t", by="operator", ask=ask))  # fmt: skip
    assert again == {"decided_by": "operator", "attested_by": ask}
    other = DEC._trust_fields(_state(repo), cfg, log.read_all(), "D-third", DEC.Draft(
        title="t", by="operator", ask=ask))  # fmt: skip
    assert other["decided_by"] == "agent"


def test_an_old_answer_is_not_borrowed_for_new_words(repo, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from ddflow.services.approvals import view as AV

    ask = _answered_ask(repo)
    later = datetime.now(UTC) + timedelta(seconds=Config().approvals.use_ttl_s + 60)
    monkeypatch.setattr(AV.clock, "now_utc", lambda: later)
    out = _add(repo, "D-late", ask=ask)
    assert _origin(repo, "D-late").trust == PV.AGENT
    assert out.data["forged_trust"] == "operator"


def test_other_values_of_by_are_untouched(repo):
    _add(repo, "D-named", by="alice")
    _add(repo, "D-agent", by="agent")
    assert _state(repo).decisions["D-named"].decided_by == "alice"
    assert _state(repo).decisions["D-agent"].decided_by == "agent"
    notes = reporting.doctor(repo, agent="mem-agent").data["notes"]
    assert not [n for n in notes if "forged" in n], notes


def test_doctor_names_a_forged_operator_claim_and_the_remedy(repo):
    _add(repo, "D-forged")
    _add(repo, "D-real", ask=_answered_ask(repo))
    notes = [n for n in reporting.doctor(repo, agent="mem-agent").data["notes"] if "forged" in n]
    assert notes, "doctor says nothing about the forged claim"
    assert "D-forged" in notes[0] and "D-real" not in notes[0], notes[0]
    assert "--ask" in notes[0], notes[0]
