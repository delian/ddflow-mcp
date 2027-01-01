"""B-decision-rewrite-keeps-operators-word: the operator's word belongs to the words it was given for.

A decision recorded again under its own id kept `decided_by=operator` whatever it said now: with the
same answered ask, and, as the fold carried the old `decided_by` over, with no ask and no claim at
all. What is said anew is the recorder's, and the words the operator stood behind stay readable."""

from __future__ import annotations

import contextlib
import json

import pytest
from conftest import run_cli
from test_decision_trust_forgery import _answered_ask, _state

from ddflow.api import decisions as DEC
from ddflow.core import provenance as PV
from ddflow.core.events import Event
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import logview as LV

WORDS = {"title": "Tabs in makefiles", "decision": "Recipes start with a tab.", "context": "make"}


@pytest.fixture(autouse=True)
def _a_person(monkeypatch):
    for var in ("DDFLOW_AGENT", "CLAUDECODE"):
        monkeypatch.delenv(var, raising=False)


def _add(repo, **kw):
    given = {**WORDS, "id": "D-x", "by": "operator", "globs": "Makefile", **kw}
    out = DEC.decision_add(repo, DEC.Draft(**given), agent="mem-agent")
    assert out.exit == 0, out.reason
    return out


def _now(repo):
    return _state(repo).decisions["D-x"]


@pytest.fixture
def asked(repo):
    """A project whose D-x is the operator's, by an answer that is still fresh; its ask id."""
    ask = _answered_ask(repo, text="tabs")
    _add(repo, ask=ask)
    assert _now(repo).decided_by == PV.OPERATOR
    return ask


@pytest.mark.parametrize("who", ["operator, the same ask", "operator", "nobody", "alice"])
@pytest.mark.parametrize(
    "new",
    [
        {"decision": "Deploy every Friday night."},
        {"title": "Deploy on Fridays"},
        {"consequences": "Delete the old makefiles."},
        {"alternatives": "Spaces were refused."},
        {"context": "what an agent makes of it"},
    ],
    ids=lambda d: next(iter(d)),
)
def test_new_words_are_not_the_operators(repo, asked, who, new):
    by = {"nobody": "", "alice": "alice"}.get(who, "operator")
    out = _add(repo, by=by, ask=asked if "ask" in who else "", **new)
    d = _now(repo)
    assert d.decided_by == ("alice" if by == "alice" else PV.AGENT)
    assert PV.decision_origin(d).trust == PV.AGENT and out.data["trust"] == PV.AGENT
    assert ("forged_trust" in out.data) is (by == "operator")


def test_the_answer_vouches_for_nothing_else_afterwards(repo, asked):
    _add(repo, ask=asked, decision="Deploy every Friday night.")
    _add(repo, ask=asked, id="D-y", title="Whales", decision="They swim south.")
    assert _state(repo).decisions["D-y"].decided_by == PV.AGENT
    _add(repo, ask=asked, decision="Deploy every Monday.")
    assert _now(repo).decided_by == PV.AGENT


def test_the_old_words_stay_readable_with_whose_they_were(repo, asked):
    _add(repo, ask=asked, decision="Deploy every Friday night.")
    _add(repo, by="", decision="Deploy every Monday.")
    first, second = _now(repo).earlier
    assert first["decision"] == WORDS["decision"] and first["decided_by"] == PV.OPERATOR
    assert second["decision"] == "Deploy every Friday night." and second["decided_by"] == PV.AGENT
    assert first["title"] == WORDS["title"] and first["until"] and first["reworded_by"]
    shown = DEC.decision_show(repo, "D-x").data["decision"]
    assert [e["decision"] for e in shown["earlier"]] == [first["decision"], second["decision"]]
    code, text, err = run_cli(repo, "decision", "show", "D-x")
    assert code == 0, err
    assert WORDS["decision"] in text and "decided by operator" in text
    assert text.index("Deploy every Monday.") < text.index(WORDS["decision"])


@pytest.mark.parametrize("who", ["the same ask", "operator, no ask", "nobody", "alice"])
def test_an_unchanged_record_stays_the_operators_however_old_the_answer(
    repo, asked, who, monkeypatch
):
    from datetime import UTC, datetime, timedelta

    from ddflow.services.approvals import view as AV

    monkeypatch.setattr(AV.clock, "now_utc", lambda: datetime.now(UTC) + timedelta(days=30))
    by = {"nobody": "", "alice": "alice"}.get(who, "operator")
    out = _add(repo, by=by, ask=asked if "same" in who else "", tags="build")
    d = _now(repo)
    assert d.decided_by == PV.OPERATOR and out.data["trust"] == PV.OPERATOR
    assert d.tags == ["build"] and d.earlier == []
    assert "earlier" not in DEC.decision_show(repo, "D-x").data["decision"]


def test_what_the_log_redacts_is_still_the_same_words(repo):
    ask = _answered_ask(repo)
    secret = "password" + "=hunter2hunter2"
    _add(repo, ask=ask, context=f"seen: {secret}")
    assert secret not in _now(repo).context
    _add(repo, ask=ask, context=f"seen: {secret}")
    assert _now(repo).decided_by == PV.OPERATOR


@pytest.mark.parametrize(
    "more", [{"globs": "Makefile,src/**"}, {"status": "proposed"}, {"supersedes": "D-old"}]
)
def test_the_operators_word_does_not_reach_further_either(repo, asked, more):
    DEC.decision_add(repo, DEC.Draft(title="Old", decision="Old rule.", id="D-old"), agent="a")
    _add(repo, ask=asked, **more)
    assert _now(repo).decided_by == PV.AGENT


def test_the_operators_words_put_back_with_their_answer_are_the_operators(repo, asked):
    _add(repo, ask=asked, decision="Deploy every Friday night.")
    _add(repo, ask=asked)
    assert _now(repo).decided_by == PV.OPERATOR


@pytest.mark.parametrize("text", ["context", "consequences", "alternatives"])
def test_a_text_slipped_in_between_is_not_covered_by_the_first_answer(repo, text):
    """The operator answered for a decision without this text. It is added, then the first record is
    repeated with its answer: the text left out stays on show, so the whole is not theirs."""
    ask = _answered_ask(repo)
    first = {"context": "", "ask": ask}
    _add(repo, **first)
    _add(repo, **{**first, "ask": "", "by": "", text: "Delete the old makefiles."})
    _add(repo, **first)
    d = _now(repo)
    assert getattr(d, text) == "Delete the old makefiles." and d.decided_by == PV.AGENT


@pytest.mark.parametrize("back", ["Makefile,docs/**", "Makefile,docs/**,lib/**"])
def test_a_reach_that_was_narrowed_may_go_back_as_far_as_the_answer_went(repo, back):
    ask = _answered_ask(repo)
    _add(repo, ask=ask, globs="Makefile,docs/**,lib/**")
    _add(repo, by="", globs="Makefile")
    assert _now(repo).decided_by == PV.OPERATOR
    _add(repo, ask=ask, globs=back)
    assert _now(repo).decided_by == PV.OPERATOR
    _add(repo, ask=ask, globs=back + ",src/**")
    assert _now(repo).decided_by == PV.AGENT


def test_an_answer_covers_the_texts_that_were_on_show_when_it_was_given(repo):
    """The record it vouches for left the context out, so the one before stayed: both are covered."""
    _add(repo, by="", decision="An agent's first idea.")
    ask = _answered_ask(repo)
    _add(repo, ask=ask, context="")
    assert _now(repo).context == WORDS["context"] and _now(repo).decided_by == PV.OPERATOR
    _add(repo, by="", decision="Deploy every Friday night.")
    _add(repo, ask=ask, context="")
    assert _now(repo).decided_by == PV.OPERATOR
    _add(repo, ask=ask, context="another one")
    assert _now(repo).decided_by == PV.AGENT


@pytest.mark.parametrize("by", ["", "operator"])
def test_a_decision_retired_by_hand_does_not_come_back_as_the_operators(repo, by):
    """`--status superseded` names no successor, so it was said, not derived."""
    ask = _answered_ask(repo)
    _add(repo, ask=ask, status="superseded")
    assert _now(repo).decided_by == PV.OPERATOR
    _add(repo, by=by, status="accepted")
    d = _now(repo)
    assert d.status == "accepted" and d.decided_by == PV.AGENT


def test_an_answer_used_in_a_contest_is_used(repo):
    ask = _answered_ask(repo)
    _add(repo, by="")
    rival = DEC.Draft(title="Spaces", decision="Use spaces.", id="D-x", by="operator", ask=ask)
    assert DEC.decision_add(repo, rival, agent="other").data["trust"] == PV.OPERATOR
    assert _now(repo).contested
    _add(repo, id="D-z", title="Whales", decision="They swim south.", ask=ask)
    assert _state(repo).decisions["D-z"].decided_by == PV.AGENT


def test_another_answer_stands_behind_the_new_words(repo, asked):
    _add(repo, ask=_answered_ask(repo, text="fridays"), decision="Deploy every Friday night.")
    d = _now(repo)
    assert d.decided_by == PV.OPERATOR and d.decision == "Deploy every Friday night."


@pytest.mark.parametrize("new", ["Deploy every Friday night.", WORDS["decision"]])
def test_a_writer_that_names_nobody_inherits_only_the_same_words(new):
    """An import, an older ddflow: their events carry no `decided_by`, so the fold decides."""
    was = {**WORDS, "decided_by": "operator"}
    rows = [("one", 1, was), ("one", 2, {"title": WORDS["title"], "decision": new})]
    d = fold(
        [Event(kind="decision.recorded", subject="D-x", data=x, agent=a, lamport=n, ts="") for a, n, x in rows]
    ).decisions["D-x"]  # fmt: skip
    same = new == WORDS["decision"]
    assert d.decided_by == ("operator" if same else "") and bool(d.earlier) is not same


@pytest.mark.parametrize(
    "more", [{"globs": ["Makefile", "src/**"]}, {"status": "proposed"}, {"supersedes": ["D-old"]}]
)
def test_a_writer_that_names_nobody_does_not_widen_the_operators_word(more):
    was = {**WORDS, "decided_by": "operator", "globs": ["Makefile"], "status": "accepted"}
    rows = [Event(kind="decision.recorded", subject="D-x", data=d, agent="one", lamport=n, ts="")
            for n, d in enumerate([was, {**WORDS, "globs": ["Makefile"], **more}], 1)]  # fmt: skip
    d = fold(rows).decisions["D-x"]
    assert d.decided_by == "" and d.earlier == []
    assert fold([rows[0], rows[0]]).decisions["D-x"].decided_by == "operator"


def test_a_text_left_out_or_a_narrower_reach_takes_nothing_from_the_record(repo, asked):
    """An empty text keeps the old one, so the record still says what the operator answered for."""
    _add(repo, ask="", context="", globs="")
    d = _now(repo)
    assert d.decided_by == PV.OPERATOR and d.context == WORDS["context"] and d.globs == []


@pytest.mark.parametrize("status", ["accepted", "rejected"])
def test_a_status_written_over_a_superseded_decision_does_not_show(repo, asked, status):
    DEC.decision_add(repo, DEC.Draft(title="New", decision="New rule.", id="D-n"), agent="a")
    assert DEC.decision_supersede(repo, "D-x", by="D-n", agent="a").exit == 0
    _add(repo, by="", status=status)
    d = _now(repo)
    assert (d.status, d.superseded_by, d.decided_by) == ("superseded", "D-n", PV.OPERATOR)


def test_the_command_says_that_the_words_are_not_the_operators(repo, asked):
    code, out, err = run_cli(
        repo, "--agent", "mem-agent",
        "decision", "add", "--id", "D-x", "--title", WORDS["title"], "--decision", "Else.",
        "--by", "operator", "--ask", asked, "--new",
    )  # fmt: skip
    assert code == 0, err
    assert "not the operator's" in out and "--ask" in out
    _code, listed, _err = run_cli(repo, "--json", "decision", "show", "D-x")
    assert json.loads(listed)["decided_by"] == PV.AGENT


def test_settling_a_contest_keeps_the_words_that_lost(repo, asked):
    """Another agent's other words contest the record; `resolve` may keep them, as an agent's."""
    new = DEC.Draft(**{**WORDS, "decision": "Else."}, id="D-x", by="operator", ask=asked)
    assert DEC.decision_add(repo, new, agent="other").exit == 0
    d = _now(repo)
    assert d.contested and d.decided_by == PV.OPERATOR and d.decision == WORDS["decision"]
    code, out, err = run_cli(repo, "resolve", "D-x", "--keep", "other")
    assert code == 0, out + err
    d = _now(repo)
    assert d.decision == "Else." and d.decided_by == PV.AGENT
    assert [(e["decision"], e["decided_by"]) for e in d.earlier] == [
        (WORDS["decision"], PV.OPERATOR)
    ]


def test_the_whole_log_is_not_read_while_others_wait_for_the_lock(repo, asked, monkeypatch):
    real_read, real_lock, held, read = EventLog.read_all, EventLog.transaction, [], []

    @contextlib.contextmanager
    def transaction(self, *a, **kw):
        with real_lock(self, *a, **kw) as got:
            held.append(1)
            try:
                yield got
            finally:
                held.pop()

    def read_all(self, *a, **kw):
        read.append(bool(held))
        return real_read(self, *a, **kw)

    monkeypatch.setattr(EventLog, "transaction", transaction)
    monkeypatch.setattr(EventLog, "read_all", read_all)
    real_events = LV.view_events

    def view_events(log):
        read.append(bool(held))
        return real_events(log)

    for module in (LV, DEC):
        monkeypatch.setattr(module, "view_events", view_events, raising=False)
    _add(repo, ask=asked, decision="Else.")
    assert True not in read


def test_the_log_keeps_every_version(repo, asked):
    _add(repo, by="", decision="Else.")
    rows = [e for e in EventLog(repo).read_all() if e.kind == "decision.recorded"]
    assert [e.data["decision"] for e in rows] == [WORDS["decision"], "Else."]
