"""What the operator queue looks like to the operator (OD-cli): the one line, an entry, and the question
an entry becomes in their chat. Pure: entries in, text out, so both surfaces and `status` agree."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta
from typing import Any

from ...core import clock
from .entry import Entry
from .sources import OPERATOR

TAKE_DEFAULT = "Take the default"
_DAY, _HOUR, _MINUTE = (
    int(timedelta(**{unit: 1}).total_seconds()) for unit in ("days", "hours", "minutes")
)


def age(seconds: float) -> str:
    """`14d 4h`, `2h 30m`, `4m`: the two largest units."""
    whole = int(seconds)
    if whole >= _DAY:
        big, small = (whole // _DAY, "d"), (whole % _DAY // _HOUR, "h")
    elif whole >= _HOUR:
        big, small = (whole // _HOUR, "h"), (whole % _HOUR // _MINUTE, "m")
    elif whole >= _MINUTE:
        return f"{whole // _MINUTE}m"
    else:
        return "under a minute"
    return f"{big[0]}{big[1]}" + (f" {small[0]}{small[1]}" if small[0] else "")


def oldest(entries: Sequence[Entry]) -> Entry | None:
    return max(entries, key=lambda e: (e.age_s, e.id), default=None)


def headline(entries: Sequence[Entry]) -> str:
    """`3 waiting for you (oldest 14d 4h: decide:SB-decide)`; "" when nothing waits."""
    mine = [e for e in entries if e.owner == OPERATOR]
    first = oldest(mine)
    if first is None:
        return ""
    return f"{len(mine)} waiting for you (oldest {age(first.age_s)}: {first.id})"


def entry_lines(e: Entry) -> list[str]:
    since = f" (since {clock.fmt_minute(e.since)} UTC)" if e.since else ""
    fields = (("why", e.why), ("default", e.default), ("answer", e.answer), ("command", e.command))
    return [
        f"- [{e.severity.upper()}] {e.id}  {e.what}"
        + (f"  (blocks {e.impact})" if e.impact else ""),
        f"    waiting: {age(e.age_s)}{since}",
        *(f"    {name}: {value}" for name, value in (*fields, ("chat", e.chat)) if value),
    ]


def question(e: Entry) -> dict[str, Any]:
    """The structured question-tool input for ``e``. It says since when, not for how long: the same
    entry is the same question, whenever it is asked."""
    since = f" Waiting since {clock.fmt_minute(e.since)} UTC." if e.since else ""
    options = [
        ("I decide otherwise", "type your decision in this question's free-text field"),
        ("Not now", "nothing changes; it stays in the queue"),
    ]
    if e.default:
        options.insert(0, (TAKE_DEFAULT, e.default))
    return {
        "questions": [
            {
                "question": f"{e.what}\n\nWhy you: {e.why}.{since} [{e.id}]",
                "header": "Your call",
                "multiSelect": False,
                "options": [{"label": label, "description": text} for label, text in options],
            }
        ]
    }
