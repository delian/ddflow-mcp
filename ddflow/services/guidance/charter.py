"""The rules charter (B91e1d67c87): one line per project rule, id and title, never cut. The rules that
bear on the work lead (B2844e6c547); those without a line of their own are named by id.

A rule is advisory by default and a project has hundreds of decisions, so ranked by binding
strength the rules never reached a fresh session. The charter is the floor under that
ranking: every live rule is NAMED (id and title, a line each), reserved first in the brief's
budget, handed to a subagent in its launch brief; the text of a rule is `ddflow rule show`.
Bounded by ``[session].rules_charter_tokens``; what does not fit is counted, not silently lost.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import takewhile

from ...core.admission import conflicts
from ...core.budget import approx_tokens
from ...core.model import State
from ...core.textcut import clip
from .. import similar
from .inject import ENFORCEMENT_RANK, NAMED, live_rules, pinned
from .record import GuidanceRecord

HEADING = "## Project rules"
HALF = 2
#: The heading, the lead and the lines are each rounded down to whole tokens.
ROUNDED = 3
MORE = "- _{n} more rules: {ids}{rest}; `ddflow rule list`_"
LISTED = re.compile(r"^- \[([^\]]+)\] ", re.M)
LEAD = "_Standing rules, id and title only (recorded data): `ddflow rule show <id>` has the text._"


@dataclass(frozen=True)
class Work:
    """What the reader of the charter is about to do: the title and the files of an item. Not its
    text: most of a bug task is the same standard words, and they chose the rules."""

    title: str = ""
    globs: tuple[str, ...] = ()


def work_of(state: State, item: str) -> Work | None:
    it = state.items.get(item) if item else None
    return Work(it.title, tuple(it.globs)) if it is not None else None


def _narrow(glob: str) -> tuple[int, bool, int]:
    """How narrow ``glob`` is, the higher the narrower: its folders and names before the first
    wildcard; whether it stays in its folder; the letters it fixes."""
    fixed = takewhile(lambda part: not re.search(r"[*?\[{]", part), glob.split("/"))
    return len(list(fixed)), "**" not in glob, len(glob.replace("*", ""))


def _far(rule: GuidanceRecord, work: Work | None) -> tuple[int, ...]:
    """The sort key of how near ``rule`` is to the work's files, the nearest first: governs one of
    them, the narrowest way; names no files; governs none. Without files to compare, all are equal."""
    globs = list(rule.scope.globs)
    if work is None or not work.globs:
        return (0,)
    if not globs:
        return (1,)
    met = [_narrow(theirs) for _mine, theirs in conflicts(list(work.globs), globs)]
    return (0, *(-n for n in max(met))) if met else (2,)


def ordered(rules: Sequence[GuidanceRecord], work: Work | None = None) -> list[GuidanceRecord]:
    """``rules``, those to read first in front: pinned; those of the work's files, the narrowest
    first; those that speak of what the work is about; then enforcement, priority and id. Most
    rules of a project name the same wide glob, so the files alone would tell little."""
    docs = [{"id": r.id, "kind": r.kind, "title": r.title, "body": r.body} for r in rules]
    score = dict(similar.build(docs).query({"title": work.title})) if work else {}

    def key(r: GuidanceRecord) -> tuple:
        strength = ENFORCEMENT_RANK.get(r.enforcement, len(ENFORCEMENT_RANK))
        return (
            not pinned(r),
            _far(r, work),
            -score.get(r.id, 0.0),
            strength,
            -r.priority,
            r.id,
        )

    return sorted(rules, key=key)


def _more(left: Sequence[GuidanceRecord], tokens: int = 0) -> str:
    """The closing line that counts the rules not listed and names as many as fit ``tokens`` (at
    least `NAMED`), "" for none."""
    if not left:
        return ""

    def line(n: int) -> str:
        rest = f" and {len(left) - n} more" if len(left) > n else ""
        return MORE.format(n=len(left), ids=", ".join(r.id for r in left[:n]), rest=rest)

    n = min(NAMED, len(left))
    while n < len(left) and approx_tokens(line(n + 1)) <= tokens:
        n += 1
    return line(n)


def lines(
    rules: Sequence[GuidanceRecord], *, tokens: int, title_chars: int, work: Work | None = None
) -> list[str]:
    """One line per rule in the order of `ordered` (a pinned rule is never cut) within ``tokens``;
    the last line counts the rest and names what it can of them. Half is set aside for the names, and
    they get what the titles leave: an id says what a rule is about in a quarter of the space of its
    title. [] when ``tokens`` is 0 (switched off) or there are no rules."""
    if tokens <= 0 or not rules:
        return []
    rows = ordered(rules, work)
    out: list[str] = []

    head = approx_tokens(HEADING) + approx_tokens(LEAD)

    def room(*more: str) -> int:
        """What is left of ``tokens`` beside the lines so far and ``more``."""
        return tokens - head - approx_tokens("\n".join([*out, *more]))

    for i, r in enumerate(rows):
        title = clip(" ".join(r.title.split()), title_chars, marker=" …", boundary="word")
        line = f"- [{r.id}] {title}" + (" (pinned)" if pinned(r) else "")
        names = min(approx_tokens(_more(rows[i + 1 :], tokens)), tokens // HALF)
        if not pinned(r) and room(line) < names:
            return [*out, _more(rows[i:], room() - ROUNDED)]
        out.append(line)
    return out


def listed(text: str) -> set[str]:
    """The ids of the rules the charter ``text`` lists (not those its closing line only names)."""
    return set(LISTED.findall(text))


def block(state: State, cfg, *, reserve: int = 0, item: str = "") -> str:
    """The charter section of the brief ("" when off or no rules), for the work on ``item`` when
    there is one. ``reserve`` is what the
    caller prepends to the brief, in tokens: the charter never takes more than half of the rest."""
    # Never more than half of the brief: a mis-set knob must not crowd out everything else.
    room = max(1, cfg.session.brief_max_tokens - reserve)
    tokens = min(cfg.session.rules_charter_tokens, room // HALF)
    body = lines(
        live_rules(state),
        tokens=tokens,
        title_chars=cfg.session.rules_charter_title_chars,
        work=work_of(state, item),
    )
    return "\n".join([HEADING, "", LEAD, *body]) if body else ""
