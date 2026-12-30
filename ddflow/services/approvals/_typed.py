"""Answers a person TYPED in their own chat, read from the transcript the harness wrote.

`approve ID DIGEST` and `deny ID DIGEST` decide an approval; `answer ID DIGEST CHOICE` answers a
question. Neither does the other's work. What makes one count is the same: a row the harness marked
as written by a person, the whole of it the line (or several `approve`/`deny` lines and nothing
else), and the digest prefix of the request as the person saw it. A reworded question has another
digest, so an answer cannot land on words nobody read.

A message sent while the agent works is no `user` row: the harness queues it and writes it as an
attachment (`queued_command`), with the same mark (B-attest-misses-queued-approval).

Ports and adapters: reads lines it is given; the transcript files stay behind `harness`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator
from typing import Any, NamedTuple

from ._harness_scan import Attested

PROOF = "typed:"
#: What stands for the answer in the line as it is shown; sent back unchanged it answers nothing.
PLACEHOLDER = "CHOICE"
DECISION = re.compile(r"\s*(approve|deny)\s+(Q[0-9a-f]+)\s+([0-9a-f]+)\s*", re.IGNORECASE)
#: A message of such lines only, one or more: two requests are settled by one message.
DECISIONS = re.compile(r"\s*(?:(?:approve|deny)\s+Q[0-9a-f]+\s+[0-9a-f]+(?:\s+|$))+", re.IGNORECASE)
LINE = re.compile(r"\s*answer\s+(Q[0-9a-f]+)\s+([0-9a-f]+)\s+(\S.*?)\s*", re.IGNORECASE | re.DOTALL)


def _queued(row: dict[str, Any]) -> dict[str, Any]:
    """The prompt a person sent while the agent was busy, as the harness wrote it, else {}. The
    same type carries task notifications, reminders and messages of other agents, and text that
    was put in for the person (`textNotTyped`): none of them is a person typing."""
    a = row.get("attachment")
    if not isinstance(a, dict) or a.get("type") != "queued_command":
        return {}
    typed = a.get("commandMode") == "prompt" and a.get("humanTurn") is True
    other = any(a.get(mark) for mark in ("isMeta", "isSidechain", "textNotTyped"))
    return a if typed and not other else {}


def written_by_a_person(row: Any) -> str:
    """The text of a row a person wrote in the main conversation, else ""."""
    if not isinstance(row, dict) or row.get("type") not in ("user", "attachment"):
        return ""
    queued = row["type"] == "attachment"
    source = _queued(row) if queued else row
    origin = source.get("origin")
    if not isinstance(origin, dict) or origin.get("kind") != "human":
        return ""
    if row.get("toolUseResult") or row.get("isMeta") or row.get("isSidechain"):
        return ""
    message = row.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if queued:
        content = source.get("prompt")
    if isinstance(content, str):
        return content
    if not isinstance(content, list) or not all(isinstance(b, dict) for b in content):
        return ""
    if any(b.get("type") == "tool_result" for b in content):
        return ""
    return " ".join(str(b.get("text", "")) for b in content if b.get("type") == "text")


class Typed(NamedTuple):
    """One line a person typed: the request it names and what it says."""

    ask_id: str
    prefix: str
    #: "Approve" or "Deny", or "" for an `answer` line
    word: str
    #: what an `answer` line says after the digest
    said: str
    at: str
    uuid: str


def read(lines: Iterable[str]) -> tuple[Typed, ...]:
    """Every such line of one transcript, oldest first: read once, then asked per request."""
    out: list[Typed] = []
    for line in lines:
        if '"human"' not in line:  # most rows by far: not worth decoding
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        text = written_by_a_person(row)
        stamp = (str(row.get("timestamp", "")), str(row.get("uuid", ""))) if text else ("", "")
        if DECISIONS.fullmatch(text):
            said = {(m[2], m[3].lower(), m[1].capitalize()) for m in DECISION.finditer(text)}
            for ask_id, prefix, word in sorted(said):
                same = [w for other, _p, w in said if other.casefold() == ask_id.casefold()]
                if len(set(same)) == 1:  # not both ways at once, however the id is spelled
                    out.append(Typed(ask_id, prefix, word, "", *stamp))
        elif m := LINE.fullmatch(text):
            out.append(Typed(m[1], m[2].lower(), "", m[3], *stamp))
    return tuple(out)


def _about(typed: Iterable[Typed], ask: dict[str, Any], min_chars: int) -> Iterator[Typed]:
    """The lines that name exactly this request, in the form its type is settled by."""
    question = ask.get("type") == "question"
    for t in typed:
        if t.ask_id != ask["id"] or bool(t.word) is question:
            continue
        if len(t.prefix) >= min_chars and ask["digest"].startswith(t.prefix):
            yield t


def _choice(ask: dict[str, Any], said: str) -> str:
    """``said`` as the answer: the option it names, as offered, or the text of a free question."""
    options = [str(o) for o in ask.get("options") or ()]
    if not options:
        return "" if said == PLACEHOLDER else said
    if said in options:
        return said
    same = [o for o in options if o.casefold() == said.casefold()]
    return same[0] if len(same) == 1 else ""


def answers(
    typed: Iterable[Typed], file: str, ask: dict[str, Any], min_chars: int
) -> list[Attested]:
    """Every answer a person typed to exactly this request, oldest first."""
    return [
        Attested(f"{PROOF}{t.uuid}", answer, t.at, file)
        for t in _about(typed, ask, min_chars)
        if (answer := f"{t.word} {t.ask_id}" if t.word else _choice(ask, t.said))
    ]


def not_offered(typed: Iterable[Typed], ask: dict[str, Any], min_chars: int) -> str:
    """The newest typed choice that answers nothing, or "" (to tell the person)."""
    wrong = ""
    for t in _about(typed, ask, min_chars):
        wrong = "" if t.word or _choice(ask, t.said) else t.said
    return wrong
