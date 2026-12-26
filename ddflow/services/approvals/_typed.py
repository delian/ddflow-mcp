"""Answers a person TYPED in their own chat, read from the transcript the harness wrote.

`answer ID DIGEST CHOICE` answers a question (`approve|deny ID DIGEST`, for an approval, is read by
`harness.scan_typed`). What makes either count is the same: a row the harness marked as written by a
person, the whole of it the line, and the digest prefix of the request as the person saw it. A
reworded question has another digest, so an answer cannot land on words nobody read.

Ports and adapters: reads lines it is given; the transcript files stay behind `harness`.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator
from typing import Any

from ._harness_scan import Attested

PROOF = "typed:"
LINE = re.compile(r"\s*answer\s+(Q[0-9a-f]+)\s+([0-9a-f]+)\s+(\S.*?)\s*", re.IGNORECASE | re.DOTALL)


def written_by_a_person(row: Any) -> str:
    """The text of a row a person wrote in the main conversation, else ""."""
    if not isinstance(row, dict) or row.get("type") != "user":
        return ""
    origin = row.get("origin")
    if not isinstance(origin, dict) or origin.get("kind") != "human":
        return ""
    if row.get("toolUseResult") or row.get("isMeta") or row.get("isSidechain"):
        return ""
    message = row.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return content
    if not isinstance(content, list) or not all(isinstance(b, dict) for b in content):
        return ""
    if any(b.get("type") == "tool_result" for b in content):
        return ""
    return " ".join(str(b.get("text", "")) for b in content if b.get("type") == "text")


def _lines_for(
    lines: Iterable[str], ask: dict[str, Any], min_chars: int
) -> Iterator[tuple[str, dict[str, Any]]]:
    """``(what the person typed after the digest, the row)`` for exactly this question."""
    if ask.get("type") != "question":  # an approval is decided by `approve` or `deny` alone
        return
    for line in lines:
        if ask["id"] not in line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        m = LINE.fullmatch(written_by_a_person(row))
        if not m or m[1] != ask["id"]:
            continue
        prefix = m[2].lower()
        if len(prefix) >= min_chars and ask["digest"].startswith(prefix):
            yield m[3], row


def _choice(ask: dict[str, Any], said: str) -> str:
    """``said`` as the answer: the option it names, as offered, or the text of a free question."""
    options = [str(o) for o in ask.get("options") or ()]
    if not options:
        return said
    if said in options:
        return said
    same = [o for o in options if o.casefold() == said.casefold()]
    return same[0] if len(same) == 1 else ""


def answers(lines: Iterable[str], file: str, ask: dict[str, Any], min_chars: int) -> list[Attested]:
    """Every answer a person typed to exactly this question, oldest first."""
    return [
        Attested(f"{PROOF}{row.get('uuid', '')}", answer, str(row.get("timestamp", "")), file)
        for said, row in _lines_for(lines, ask, min_chars)
        if (answer := _choice(ask, said))
    ]


def not_offered(lines: Iterable[str], ask: dict[str, Any], min_chars: int) -> str:
    """The newest typed choice that is none of the question's options, or "" (to tell the person)."""
    wrong = ""
    for said, _row in _lines_for(lines, ask, min_chars):
        wrong = "" if _choice(ask, said) else said
    return wrong
