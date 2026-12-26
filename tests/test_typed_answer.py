"""A question answered by a typed line, `answer ID DIGEST CHOICE`, in the person's own chat.

The proof is the one `approve ID DIGEST` has: a row the harness marked as written by a person. It
answers questions only, and only the question whose digest the person typed."""

from __future__ import annotations

import json

import pytest

from ddflow.services.approvals import _typed as T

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
    return [h.answer for h in T.answers([line], "s.jsonl", ask or _ask(), 8)]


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
    ids=lambda o: next(iter(o)) + ":" + str(next(iter(o.values())))[:24],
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
    assert T.not_offered([line], _ask(), 8) == "green"
    assert T.not_offered([_row(f"answer {QID} 01234567 red")], _ask(), 8) == ""


def test_the_proof_is_the_persons_own_row():
    (hit,) = T.answers([_row(f"answer {QID} 01234567 red")], "s.jsonl", _ask(), 8)
    assert (hit.tool_use_id, hit.at, hit.file) == ("typed:u1", AT, "s.jsonl")


def test_a_damaged_line_is_passed_over():
    good = _row(f"answer {QID} 01234567 red")
    assert [h.answer for h in T.answers(["{", "[]", "7", good], "s", _ask(), 8)] == ["red"]
