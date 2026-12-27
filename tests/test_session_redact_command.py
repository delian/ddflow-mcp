"""`ddflow session redact` takes a leaked text out of a recorded event (B-unwired-session-redact).

The function was there and tested; no command reached it. A person redacts at once. An agent needs
the operator's approval: it rewrites the record of the operator's own words.
"""

from __future__ import annotations

import json
import re
import subprocess

import pytest
from conftest import run_cli
from test_config_guard_operator import _answer

from ddflow.api._base import _load
from ddflow.api.knowledge import event_redact, sessions
from ddflow.api.knowledge.event_redact import redact_recorded
from ddflow.core import outcome as O
from ddflow.core.handlers.asks import asks_of

SECRET = "zanzibar-long-example"
OK, FAIL, REFUSED = 0, 1, 3


@pytest.fixture
def proj(repo, monkeypatch):
    for name in ("DDFLOW_AGENT", "CLAUDECODE"):
        monkeypatch.delenv(name, raising=False)
    assert run_cli(repo, "init")[0] == OK
    assert run_cli(repo, "session", "prompt", "--text", f"the key is {SECRET}")[0] == OK
    return repo


def _events(repo):
    lines = "".join(p.read_text() for p in (repo / ".ddflow" / "events").glob("*.jsonl"))
    return [json.loads(line) for line in lines.splitlines()]


def _prompt(repo):
    """The event's id as an operator finds it: from `ddflow --json history`."""
    _code, out, _err = run_cli(repo, "--json", "history", "--kind", "session.prompt")
    return json.loads(out)["events"][0]["id"]


def _redact(repo, *words, agent=""):
    code, out, err = run_cli(repo, "session", "redact", *words, agent=agent)
    return code, " ".join((out + err).split())


def _holds_it(repo):
    run_cli(repo, "session", "list")  # the index follows the log at the next command
    return [
        p.relative_to(repo).as_posix()
        for p in (repo / ".ddflow").rglob("*")
        if p.is_file() and p.name != "cmdlog.jsonl" and SECRET.encode() in p.read_bytes()
    ]


def test_a_person_redacts_at_once_and_the_log_stays_valid(proj):
    code, said = _redact(proj, _prompt(proj), "--reason", "a key was pasted")
    assert code == OK and "redacted" in said, said
    assert _holds_it(proj) == []
    texts = [e["data"].get("text", "") for e in _events(proj)]
    assert "[REDACTED]" in texts and any("a key was pasted" in t for t in texts)


def test_the_answer_names_the_copies_it_cannot_reach(proj):
    _code, said = _redact(proj, _prompt(proj), "--reason", "x")
    assert "cmdlog.jsonl" in said and "transcript" in said and "rotate" in said, said
    assert SECRET not in said


def test_an_agent_needs_the_operators_approval(proj):
    event = _prompt(proj)
    code, said = _redact(proj, event, "--reason", "leak", agent="lane-a")
    assert code == REFUSED and "--approval request" in said and _holds_it(proj), said
    code, said = _redact(proj, event, "--reason", "leak", "--approval", "request", agent="lane-a")
    asked = re.search(r"approval (Q[0-9a-f]+) requested", said)
    assert code == REFUSED and asked and SECRET not in said, said
    shown = run_cli(proj, "approvals", "show", asked[1])[1]
    assert "session.prompt" in shown and "text" in shown and SECRET not in shown, shown
    assert _redact(proj, event, "--approval", asked[1], agent="lane-a")[0] == REFUSED  # pending
    _answer(proj, asked[1])
    code, said = _redact(proj, event, "--approval", asked[1], agent="lane-a")
    assert code == OK and _holds_it(proj) == [], said


def test_a_redaction_that_fails_leaves_the_approval_unspent(proj, monkeypatch):
    """git may commit the event between the first check and the rewrite: the operator is not to
    be asked twice for what they allowed once."""
    event = _prompt(proj)
    _code, said = _redact(proj, event, "--reason", "x", "--approval", "request", agent="lane-a")
    asked = re.search(r"approval (Q[0-9a-f]+) requested", said)[1]
    _answer(proj, asked)
    real = sessions._check_uncommitted_shards

    def committed_meanwhile(root, shards, event_id, *, with_history):
        if with_history:
            return real(root, shards, event_id, with_history=True)
        return O.refused("session.redacted", "committed meanwhile", id=event_id)

    with monkeypatch.context() as m:
        m.setattr(sessions, "_check_uncommitted_shards", committed_meanwhile)
        out = redact_recorded(proj, event, approval=asked, agent="lane-a")
    assert out.exit == REFUSED and "committed meanwhile" in out.reason and _holds_it(proj)
    code, said = _redact(proj, event, "--approval", asked, agent="lane-a")
    assert code == OK and _holds_it(proj) == [], said
    code, said = _redact(proj, _prompt(proj), "--approval", asked, agent="lane-a")
    assert code == REFUSED, "one approval, one redaction"


def test_an_event_that_vanished_meanwhile_leaves_the_approval_unspent(proj, monkeypatch):
    """The event is looked up again under the log's lock, before the approval is spent."""
    event = _prompt(proj)
    _code, said = _redact(proj, event, "--reason", "x", "--approval", "request", agent="lane-a")
    asked = re.search(r"approval (Q[0-9a-f]+) requested", said)[1]
    _answer(proj, asked)
    judged = event_redact._asked

    def then_gone(*args):
        spend = judged(*args)
        assert callable(spend), "the approval was brought and is not spent yet"
        gone = 0
        for shard in (proj / ".ddflow" / "events").glob("*.jsonl"):
            lines = shard.read_text("utf-8").splitlines(keepends=True)
            kept = [x for x in lines if json.loads(x)["id"] != event]
            gone += len(lines) - len(kept)
            shard.write_text("".join(kept), "utf-8")
        assert gone == 1
        return spend

    monkeypatch.setattr(event_redact, "_asked", then_gone)
    out = redact_recorded(proj, event, approval=asked, agent="lane-a")
    assert out.exit == FAIL and "no event" in out.reason
    assert asks_of(_load(proj, "")[2])[asked]["used"] == 0


def test_an_approval_is_for_one_event(proj):
    first = _prompt(proj)
    assert run_cli(proj, "session", "prompt", "--text", "another prompt")[0] == OK
    _code, said = _redact(proj, first, "--reason", "x", "--approval", "request", agent="lane-a")
    asked = re.search(r"approval (Q[0-9a-f]+) requested", said)[1]
    _answer(proj, asked)
    other = _prompt(proj)
    assert other != first
    assert _redact(proj, other, "--approval", asked, agent="lane-a")[0] == REFUSED
    assert "another prompt" in json.dumps(_events(proj))


@pytest.mark.parametrize("agent", ["", "lane-a"])
def test_a_committed_event_is_refused_and_nothing_is_asked(proj, agent):
    event = _prompt(proj)
    for words in (["add", "-A"], ["commit", "-qm", "events"]):
        subprocess.run(["git", "-C", str(proj), *words], check=True)
    extra = ("--approval", "request") if agent else ()
    code, said = _redact(proj, event, "--reason", "x", *extra, agent=agent)
    assert code == REFUSED and "committed" in said and "rotate" in said, said
    assert not any(e["kind"] == "ask.requested" for e in _events(proj))


def test_an_event_that_is_not_there_is_said(proj):
    code, said = _redact(proj, "e" + "0" * 24, "--reason", "x")
    assert code == FAIL and "no event" in said, said
    code, said = _redact(proj, _prompt(proj), "--field", "nonesuch", "--reason", "x")
    assert code == FAIL and "no field" in said, said


def test_help_says_where_the_id_comes_from(proj):
    assert "ddflow --json history" in " ".join(
        run_cli(proj, "session", "redact", "--help")[1].split()
    )
