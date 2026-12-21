"""`<private>...</private>` spans: the author's own mark for words that are never stored.

One pure function, `strip_private`, for every write path (session prompt and note, memory,
lesson, decision, the event log). It runs BEFORE the redaction profile: a span is removed,
not masked, so neither its text nor its length reaches a record.

Fails closed on a malformed mark, so a typo never leaves a secret behind:
  * an unclosed `<private>` strips to the end of the text;
  * spans nest by depth (`<private>a<private>b</private>c</private>d` keeps only `d`);
  * a stray `</private>` means its opening was lost, so everything before it goes too;
  * a mark cut off before its `>` counts as a mark that runs to the end of the text.
Tags match case-insensitively and tolerate inner blanks (`< /Private >`).
"""

from __future__ import annotations

import re
from dataclasses import fields as _fields
from dataclasses import replace
from typing import Any

# A mark is `<private ...>`; one cut off before its `>` runs to the end of the text, so a
# half-typed mark still hides what follows it. `<privately>` and `<private-x>` are no mark.
_TAG = re.compile(r"<\s*(/?)\s*private(?![\w-])[^>]*(?:>|\Z)", re.IGNORECASE)


def strip_private(text: str) -> tuple[str, int]:
    """``text`` without its private spans, and how many spans were stripped."""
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
    """What to tell the writer: ``1 private span(s) stripped``; empty when none."""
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
