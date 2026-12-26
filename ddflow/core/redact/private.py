"""`<private>...</private>` spans: the author's own mark for words that are never stored.

One function, `strip_private`, for every write path (session prompt and note, memory,
lesson, decision, the event log), and `without_private` for a text that is compared or sent to the
embedder; it changes nothing but what `noting_private` counts. It runs BEFORE the redaction profile: a span is removed,
not masked, so neither its text nor its length reaches a record.

Fails closed on a malformed mark, so a typo never leaves a secret behind:
  * an unclosed `<private>` strips to the end of the text;
  * spans nest by depth (`<private>a<private>b</private>c</private>d` keeps only `d`);
  * a stray `</private>` means its opening was lost, so everything before it goes too;
  * a mark cut off before its `>` (none before the next `<` or the end of the line) is a mark.
Tags match case-insensitively and tolerate inner blanks (`< /Private >`). A tag that says more
than the word, such as `<private/x.h>` or `<private key>`, is ordinary text (B585da0f38d).
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import fields as _fields
from dataclasses import replace
from typing import Any

# A mark is `<private>`, blanks allowed. One cut off before its `>` takes the words up to the next
# `<` with it, so a half-typed mark still hides what follows it. `<privately>`, `<private-x>` and a
# closed tag with more in it are no mark.
_TAG = re.compile(
    r"<\s*(/?)\s*private(?![\w-])(?:\s*>|(?![^<>\n]*>)[^<]*)",
    re.IGNORECASE,
)

#: What a surface says when a command left spans out and did not count them itself.
PRIVATE_LEFT_OUT = (
    "private span(s) stripped: the text in <private> marks was left out of what was stored"
)

#: The spans stripped since `noting_private` began, not yet said by the command.
_NOTED: ContextVar[list[int] | None] = ContextVar("ddflow_private_spans", default=None)


@contextmanager
def noting_private() -> Iterator[list[int]]:
    """Collect, for one command, the spans every write path strips: the list yielded is empty
    when nothing was left out, or when the command said so itself (`private_note`)."""
    noted: list[int] = []
    token = _NOTED.set(noted)
    try:
        yield noted
    finally:
        _NOTED.reset(token)


def strip_private(text: str) -> tuple[str, int]:
    """``text`` without its private spans, and how many spans were stripped, for a text about to be
    stored: `noting_private` counts them."""
    clean, spans = _strip(text)
    if spans and (noted := _NOTED.get()) is not None:
        noted.append(spans)
    return clean, spans


def without_private(text: str) -> str:
    """``text`` without its private spans, for one that is compared or sent, not stored: nothing is
    counted, so the command does not say that it left something out of a record."""
    return _strip(text)[0]


def _strip(text: str) -> tuple[str, int]:
    if not isinstance(text, str) or "<" not in text:
        return text, 0
    out: list[str] = []
    spans = depth = pos = 0
    for m in _TAG.finditer(text):
        closing = bool(m.group(1))
        if depth == 0:
            out.append(text[pos : m.start()])
            if closing:  # opening lost: all that came before is inside the span
                out.clear()
                spans += 1
            else:
                depth, spans = 1, spans + 1
        else:
            depth += -1 if closing else 1
        pos = m.end()
    if depth == 0:
        out.append(text[pos:])
    return "".join(out), spans


def private_note(spans: int) -> str:
    """What to tell the writer: ``1 private span(s) stripped``; empty when none. Whoever asks
    says it, so `noting_private` has nothing left to say."""
    if spans and (noted := _NOTED.get()) is not None:
        noted.clear()
    return f"{spans} private span(s) stripped" if spans else ""


def strip_private_fields(draft: Any, names: tuple[str, ...]) -> tuple[Any, int]:
    """A dataclass ``draft`` with `strip_private` applied to its string fields ``names``,
    and the spans stripped in all. A name the dataclass lacks is skipped."""
    have = {f.name for f in _fields(draft)}
    changed: dict[str, str] = {}
    spans = 0
    for name in names:
        value = getattr(draft, name, "") if name in have else ""
        clean, n = strip_private(value) if isinstance(value, str) else (value, 0)
        if n:
            changed[name], spans = clean, spans + n
    return (replace(draft, **changed) if changed else draft), spans
