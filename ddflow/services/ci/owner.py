"""Who owns a red main: the item whose landing holds a commit (CL-run-events).

An auto-filed `Bci-*` bug used to carry no item at all (13 of 13 in the 2026-11 research), so
nothing could say which merge broke main or whose fix task it was. Every `worktree.merged`
records the range its landing moved the base over (``landed_before`` .. ``landed_after``); the
owner of a commit is the item whose range holds it. Pure over the events plus one bounded
ancestry question to git per recent landing."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from ...infra import worktree as W

#: How many of the most recent landings are asked "is this commit in your range?" after the exact
#: match found none (a bound on git calls, not a tunable: an older landing is not a red main's cause).
SCAN = 25
#: The failing check's output a bug keeps as its evidence: its LAST characters (the verdict is at
#: the end of a hook's output).
TAIL_CHARS = 600


def owner_of(repo: Path, events: Iterable, sha: str) -> tuple[str, str]:
    """``(item, landed sha)`` of the landing whose range holds ``sha``, or ``("", "")``.

    An exact match (the landing's resulting commit is ``sha``) wins at once; otherwise the last
    `SCAN` landings are asked whether ``sha`` lies after their ``landed_before`` and up to their
    ``landed_after``."""
    if not sha:
        return "", ""
    landings = [e for e in events if e.kind == "worktree.merged" and isinstance(e.data, dict)]
    for e in reversed(landings):
        if sha in (e.data.get("landed_after"), e.data.get("sha")):
            return e.subject, str(e.data.get("landed_after") or e.data.get("sha") or "")
    for e in reversed(landings[-SCAN:]):
        before, after = e.data.get("landed_before"), e.data.get("landed_after")
        if before and after and _in_range(repo, sha, str(before), str(after)):
            return e.subject, str(after)
    return "", ""


def _in_range(repo: Path, sha: str, before: str, after: str) -> bool:
    """Is ``sha`` reachable from ``after`` but not from ``before``?"""
    return (
        W.git(repo, "merge-base", "--is-ancestor", sha, after).code == 0
        and W.git(repo, "merge-base", "--is-ancestor", sha, before).code != 0
    )


def tail(text: str) -> str:
    """The last `TAIL_CHARS` characters of a failing check's output."""
    text = (text or "").strip()
    return text if len(text) <= TAIL_CHARS else "..." + text[-TAIL_CHARS:]
