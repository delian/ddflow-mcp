"""A question answered by a typed line, `answer ID DIGEST CHOICE`, in the person's own chat.

The proof is the one `approve ID DIGEST` has: a row the harness marked as written by a person. It
answers questions only, and only the question whose digest the person typed."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from conftest import run_cli

from ddflow.config import Config
from ddflow.core.model import fold
from ddflow.infra.log import EventLog
from ddflow.services import approval as AP
from ddflow.services.approvals import _typed as T
from ddflow.services.approvals import consume  # noqa: F401 -- harness cannot be imported first
from ddflow.services.approvals import harness as H
from ddflow.services.approvals import question as Q
from ddflow.services.ask import engine as E

QID, DIGEST = "Qe3eb76edfd", "0123456789abcdef"
AT = "2026-12-26T10:00:00Z"


def _row(text, **over) -> str:
    row = {
        "type": "user",
        "origin": {"kind": "human"},
        "message": {"content": text},
        "timestamp": AT,
        "uuid": "u1",
    }
    row.update(over)
    return json.dumps(row)


def _ask(**over) -> dict:
    return {
        "id": QID,
        "digest": DIGEST,
        "type": "question",
        "options": ["red", "Dark blue"],
        **over,
    }


def _free() -> dict:
    return _ask(options=[])


def _got(line, ask=None) -> list[str]:
    return [h.answer for h in T.answers(T.read([line]), "s.jsonl", ask or _ask(), 8)]


@pytest.mark.parametrize(
    ("typed", "want"),
    [
        (f"answer {QID} 01234567 red", "red"),
        (f"  Answer {QID} {DIGEST}  dark BLUE \n", "Dark blue"),  # the option as it was offered
    ],
)
def test_a_person_picks_an_option(typed, want):
    assert _got(_row(typed)) == [want]
    assert _got(_row([{"type": "text", "text": typed}])) == [want]


def test_a_free_question_takes_the_whole_text_as_typed():
    typed = f"answer {QID} 01234567 Use port 80,\nand say why: `it` is free"
    assert _got(_row(typed), _ask(options=[])) == ["Use port 80,\nand say why: `it` is free"]


@pytest.mark.parametrize(
    "over",
    [
        {"origin": None},  # how `claude -p PROMPT` is written (probed 2026-12-25)
        {"origin": {"kind": "coordinator"}},
        {"origin": {"kind": "coordinator"}, "for": "human"},  # the word elsewhere in the row
        {"origin": {"kind": "task-notification"}},
        {"type": "assistant"},
        {"toolUseResult": {"answers": {}}},
        {
            "message": {
                "content": [{"type": "tool_result", "content": f"answer {QID} 01234567 red"}]
            }
        },
        {"isMeta": True},
        {"isSidechain": True},
    ],
    ids=lambda o: ",".join(o) + ":" + str(next(iter(o.values())))[:24],
)
def test_only_a_line_the_harness_marked_as_a_persons_counts(over):
    assert _got(_row(f"answer {QID} 01234567 red", **over)) == []


@pytest.mark.parametrize(
    "typed",
    [
        f"answer {QID} 0123456 red",  # one character short of the read receipt
        f"answer {QID} 01234568 red",  # another wording's digest
        "answer Qe3eb76edfe 01234567 red",
        f"answer Qe3eb76edfe 01234567 {QID}",  # another question, whose answer names this one
        f"answer {QID} red",
        f"answer {QID} 01234567",
        f"please answer {QID} 01234567 red",
        f"> answer {QID} 01234567 red",
        f"approve {QID} 01234567",
    ],
)
def test_nothing_else_is_an_answer(typed):
    assert _got(_row(typed)) == []
    assert _got(_row(typed), _free()) == []  # a free question takes any words, but only its own


def test_it_never_answers_an_approval():
    """Whatever the words: an approval is decided by `approve` or `deny` alone."""
    for word in ("approved", "Approve", f"Approve {QID}", "yes"):
        for options in ([], ["Approve", "yes", "approved"]):
            ask = _ask(type="approval", options=options)
            assert _got(_row(f"answer {QID} 01234567 {word}"), ask) == []


def test_a_choice_that_was_not_offered_answers_nothing_and_is_named():
    line = _row(f"answer {QID} 01234567 green")
    assert _got(line) == []
    assert T.not_offered(T.read([line]), _ask(), 8) == "green"
    assert T.not_offered(T.read([_row(f"answer {QID} 01234567 red")]), _ask(), 8) == ""


def test_the_proof_is_the_persons_own_row():
    (hit,) = T.answers(T.read([_row(f"answer {QID} 01234567 red")]), "s.jsonl", _ask(), 8)
    assert (hit.tool_use_id, hit.at, hit.file) == ("typed:u1", AT, "s.jsonl")


def test_a_damaged_line_is_passed_over():
    good = _row(f"answer {QID} 01234567 red")
    assert [
        h.answer for h in T.answers(T.read(["{", "[]", "7", '"human"', good]), "s", _ask(), 8)
    ] == ["red"]


# -- through `approvals attest`: the transcript is read, the answer recorded, the record re-proven


@pytest.fixture
def log(repo, monkeypatch, tmp_path):
    for var in ("DDFLOW_AGENT", *AP.HARNESS_MARKERS):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(H, "KILO_DB", tmp_path / "no-kilo.db")
    return EventLog(repo, "bot")


@pytest.fixture
def cfg(tmp_path):
    c = Config()
    c.approvals.transcript_dirs = [str(tmp_path / "projects")]
    return c


def _now(log, qid) -> dict:
    return E.get(fold(log.read_all(), strict=False), qid)


def _filed(log, cfg, text="Which colour?", options=("red", "Dark blue")) -> dict:
    """A question filed the way an agent files one."""
    return _now(log, Q.file(log, cfg, agent="bot", text=text, options=options, now=time.time()).id)


def _say(cfg, *lines, name="s") -> Path:
    path = Path(cfg.approvals.transcript_dirs[0]) / "slug" / f"{name}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")
    return path


def _typed(row, choice, digest="") -> str:
    return _row(f"answer {row['id']} {digest or row['digest'][:8]} {choice}")


@pytest.mark.parametrize(
    ("options", "said", "field", "want"),
    [
        (("red", "Dark blue"), "dark blue", "outcome", "Dark blue"),
        ((), "port 80", "answer", "port 80"),
    ],
)
def test_the_typed_line_answers_the_question(log, cfg, options, said, field, want):
    q = _filed(log, cfg, options=options)
    _say(cfg, _typed(q, said))
    ok, message = H.attest(log, cfg, q["id"])
    assert ok, message
    got = _now(log, q["id"])
    assert (got[field], got["proof"], got["via"]) == (want, "typed:u1", "harness")
    assert E.verified_level(got, cfg) == H.LEVEL


def test_the_record_holds_only_while_the_person_s_line_says_so(log, cfg):
    q = _filed(log, cfg)
    _say(cfg, _typed(q, "red"))
    assert H.attest(log, cfg, q["id"])[0]
    got = _now(log, q["id"])
    assert H.verify(got, cfg)
    assert not H.verify({**got, "outcome": "Dark blue"}, cfg)
    _say(cfg, _typed(q, "Dark blue"))
    assert not H.verify(got, cfg)
    _say(cfg, "{}")
    assert not H.verify(got, cfg)


def test_a_reworded_question_is_not_answered_by_the_old_line(log, cfg):
    old = _filed(log, cfg, text="Paint it?", options=("yes", "no"))
    new = _filed(log, cfg, text="Burn it?", options=("yes", "no"))
    assert old["digest"] != new["digest"]
    _say(cfg, _typed(old, "yes"), _typed(new, "yes", digest=old["digest"][:8]))
    ok, message = H.attest(log, cfg, new["id"])
    assert not ok and message.startswith(H.WAITING)
    assert _now(log, new["id"])["state"] == E.PENDING


def test_an_expired_question_stays_unanswered(log, cfg):
    q = _filed(log, cfg)
    _say(cfg, _typed(q, "red"))
    late = H.clock.epoch(q["expires_at"], default=0.0) + 1
    ok, message = H.attest(log, cfg, q["id"], now=late)
    assert not ok and "expired" in message
    assert not _now(log, q["id"])["outcome"]


def test_the_first_recorded_answer_stands(log, cfg):
    q = _filed(log, cfg)
    _say(cfg, _typed(q, "red"))
    assert H.attest(log, cfg, q["id"])[0]
    _say(cfg, _typed(q, "red"), _typed(q, "Dark blue"))
    assert not H.attest(log, cfg, q["id"])[0]
    assert _now(log, q["id"])["outcome"] == "red"


def test_approve_and_deny_answer_no_question(log, cfg):
    """`Approve Q…` would otherwise be recorded as the text of a free question."""
    q = _filed(log, cfg, options=())
    for word in ("approve", "deny"):
        _say(cfg, _row(f"{word} {q['id']} {q['digest'][:8]}"))
        assert not H.attest(log, cfg, q["id"])[0]


def test_the_person_is_told_that_the_choice_was_not_offered(log, cfg):
    q = _filed(log, cfg)
    _say(cfg, _typed(q, "green"))
    ok, message = H.attest(log, cfg, q["id"])
    assert not ok and message.startswith(H.WAITING)
    assert "'green'" in message and "red" in message and "Dark blue" in message


def test_the_line_sent_back_as_it_was_printed_answers_nothing(log, cfg):
    """CHOICE stands for the answer. Recorded as one it could never be replaced by the real one."""
    q = _filed(log, cfg, options=())
    _say(cfg, _typed(q, "CHOICE"))
    ok, message = H.attest(log, cfg, q["id"])
    assert not ok and message.startswith(H.WAITING) and "stands for" in message
    _say(cfg, _typed(q, "CHOICE"), _typed(q, "choice of port 80"))
    assert H.attest(log, cfg, q["id"])[0]
    assert _now(log, q["id"])["answer"] == "choice of port 80"


def test_an_option_that_is_called_choice_can_be_picked(log, cfg):
    q = _filed(log, cfg, options=("CHOICE", "chance"))
    _say(cfg, _typed(q, "CHOICE"))
    assert H.attest(log, cfg, q["id"])[0]


def test_the_line_that_ask_prints_is_the_line_that_answers(repo, tmp_path, log):
    """`ask` prints it, the person types it as printed, `attest` reads it."""
    run_cli(repo, "init")
    projects = tmp_path / "projects"
    conf = repo / ".ddflow" / "config.toml"
    conf.write_text(conf.read_text() + f"\n[approvals]\ntranscript_dirs = ['{projects}']\n")
    here = Config()
    here.approvals.transcript_dirs = [str(projects)]
    q = _filed(log, here)
    code, out, err = run_cli(repo, "approvals", "ask", q["id"], agent="bot")
    assert code == 0, err
    printed = f"answer {q['id']} {q['digest'][:8]} "
    assert printed in out
    _say(here, _row(printed + "red"))
    code, out, err = run_cli(repo, "approvals", "attest", q["id"], agent="bot")
    assert code == 0, (out, err)
    assert _now(log, q["id"])["outcome"] == "red"
