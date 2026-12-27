"""The Tier-0 seed pack a swarm lane receives at start (SW-seed-pack).

One deterministic, token-budgeted, redacted text: the item brief, the decisions that govern
its globs, the project's rules, ranked lessons and an optional handoff note. Everything
recorded is DATA: redacted (nothing machine-private or secret reaches another vendor's
lane), then wrapped in the shared ``ddflow-record`` fence (`core.provenance`) whose body
cannot close it. The handoff is written by an earlier lane, so it is always trust
``unknown``, whatever it claims.

``build`` is pure (arguments in, `Seed` out); ``from_state`` reads the folded state and the
rule files to fill a `SeedInput`. This is the one record-pack format: the handoff capsule
(LC-capsule) and the resume pack (CC-resume-pack) reuse ``fence_line``/``Knobs``, they do
not add a third. Priority when the budget is short: item, decisions, rules, lessons,
handoff; but the first decision, rule and lesson are placed before the rest of any, so a long
section never empties the next ones. An entry that does not fit whole is cut, then dropped and named
in ``Seed.dropped``; what is left out is counted in one closing line with the command that shows it.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, fields
from pathlib import Path

from ...config import Config
from ...core.budget import chars_for
from ...core.provenance import DATA_RULE, Origin, decision_origin, fence, lesson_origin
from ...core.textsim import tokens
from ..guidance.kinds import governing
from ..guidance.resolve import resolve
from ..guidance.ruleview import project_rules
from ..redact_report import redactor

#: Section order is priority order.
ORDER = ("decisions", "rules", "lessons", "handoff")
_KIND = {"decisions": "decision", "rules": "rule", "lessons": "lesson", "handoff": "handoff"}
_MARK = "…"
#: How a lane reads the rest of a section, "{item}" being its item.
_REST = {
    "decisions": ("decision(s)", "ddflow decision applicable {item}"),
    "rules": ("rule(s)", "ddflow rule list"),
    "lessons": ("lesson(s)", "ddflow recall --item {item}"),
    "handoff": ("handoff note(s)", "ddflow show {item}"),
}


@dataclass(frozen=True)
class Knobs:
    """Every number of the pack; ``from_config`` is the place a config section feeds them."""

    max_tokens: int = 1500
    max_decisions: int = 8
    max_rules: int = 7
    max_lessons: int = 6
    entry_chars: int = 600  # one decision/rule/lesson, before the fence
    item_chars: int = 1500  # the item body
    handoff_chars: int = 1200

    @classmethod
    def from_config(cls, cfg: Config) -> Knobs:
        """Read the ``[swarm] seed_*`` knobs; one per field, so a new field needs a knob."""
        sw = cfg.swarm
        return cls(**{f.name: getattr(sw, "seed_" + f.name) for f in fields(cls)})


DEFAULT = Knobs()


@dataclass(frozen=True)
class Rec:
    id: str
    title: str = ""
    body: str = ""
    trust: str = "agent"
    by: str = ""


@dataclass(frozen=True)
class SeedInput:
    item_id: str
    item_title: str = ""
    item_body: str = ""
    globs: tuple[str, ...] = ()
    needs: tuple[str, ...] = ()
    decisions: Sequence[Rec] = ()
    rules: Sequence[Rec] = ()
    lessons: Sequence[Rec] = ()  # already ranked, best first
    handoff: str = ""
    handoff_by: str = ""


@dataclass(frozen=True)
class Seed:
    preamble: str
    sections: tuple[tuple[str, str], ...]
    dropped: tuple[str, ...] = ()
    more: str = ""  #: what was left out and how to read it, "" when nothing was


def default_redact() -> Callable[[str], str]:
    """The shared ``upstream`` profile: secrets, private addresses, hostnames, home paths."""
    r = redactor("upstream")
    return lambda s: r.text(s).text


def _cut(s: str, n: int) -> str:
    s = re.sub(r"\s+", " ", s).strip()
    if n <= 0:
        return ""
    return s if len(s) <= n else s[: n - 1] + _MARK


def fence_line(
    kind: str, rec: Rec, redact: Callable[[str], str], cap: int, room: int
) -> str | None:
    """One fenced, single-line record of at most ``room`` chars (no newline), or None.

    Redacts first, then cuts (a key is never cut into a prefix the patterns miss), then
    shrinks the body until the escaped, fenced line fits."""
    head = _cut(redact(rec.title), 120)
    text = f"{head}: {redact(rec.body)}" if head and rec.body else head or redact(rec.body)
    origin = Origin(rec.trust, by=redact(rec.by))
    n = cap
    while True:
        line = fence(kind, redact(rec.id), _cut(text, n), origin)
        if len(line) <= room:
            return line
        if n == 0:
            return None
        n = max(0, n - max(1, len(line) - room))


def _head(name: str) -> int:
    """Chars a section header costs in `render`: newline, ``## name``, newline."""
    return len(name) + 5


def build(
    inp: SeedInput,
    knobs: Knobs = DEFAULT,
    *,
    redact: Callable[[str], str] | None = None,
) -> Seed:
    red = redact or default_redact()
    room = chars_for(knobs.max_tokens) - len(DATA_RULE)
    sections: list[tuple[str, str]] = []

    brief = Rec(inp.item_id, inp.item_title, inp.item_body, trust="unknown")
    meta = ""
    if inp.globs:
        meta += " writes: " + ", ".join(inp.globs) + "."
    if inp.needs:
        meta += " needs: " + ", ".join(inp.needs) + "."
    brief = Rec(brief.id, brief.title, f"{brief.body}{meta}", trust="unknown")
    line = fence_line("item", brief, red, knobs.item_chars, room - _head("item"))
    if line is None:
        raise ValueError(
            f"max_tokens={knobs.max_tokens} cannot hold the data notice and the item brief"
        )
    sections.append(("item", line))
    room -= _head("item") + len(line)

    pools = {
        "decisions": (inp.decisions[: knobs.max_decisions], knobs.entry_chars),
        "rules": (inp.rules[: knobs.max_rules], knobs.entry_chars),
        "lessons": (inp.lessons[: knobs.max_lessons], knobs.entry_chars),
    }
    # what each section has in all; one a knob switched off is not advertised
    total = {n: len(getattr(inp, n)) for n in pools if pools[n][0]}
    if inp.handoff:
        total["handoff"] = 1
        pools["handoff"] = (
            (Rec("handoff", "", inp.handoff, trust="unknown", by=inp.handoff_by),),
            knobs.handoff_chars,
        )
    shown, dropped = _fill(pools, room, red)
    more = _rest_line(inp.item_id, total, shown)
    reserve = len(more) + 1
    # the line needs room of its own: fill again beside it, and again while it grows
    while more and reserve <= room:
        again, dropped_again = _fill(pools, room - reserve, red)
        line = _rest_line(inp.item_id, total, again)
        if len(line) < reserve:
            shown, dropped, more = again, dropped_again, line
            break
        reserve = len(line) + 1
    else:
        more = ""  # the line alone does not fit
    sections += [(n, "\n".join(shown[n])) for n in ORDER if n in shown]
    return Seed(DATA_RULE, tuple(sections), tuple(dropped), more)


def _fill(
    pools: Mapping[str, tuple[Sequence[Rec], int]], room: int, red: Callable[[str], str]
) -> tuple[dict[str, list[str]], list[str]]:
    """(the lines of each section, the ids that found no room): the first decision, rule and lesson,
    each with a fair share of ``room``, then the rest in priority order."""
    lines: dict[str, dict[int, str]] = {}
    dropped: list[str] = []

    def place(name: str, i: int, limit: int) -> int:
        """Lay entry ``i`` in at most ``limit`` characters; how many it took, 0 when none."""
        recs, cap = pools[name]
        cost = 1 if name in lines else _head(name)
        got = fence_line(_KIND[name], recs[i], red, cap, limit - cost)
        if got is None:
            return 0
        lines.setdefault(name, {})[i] = got
        return cost + len(got)

    def size(name: str, body: int) -> int:
        recs, _cap = pools[name]
        return len(fence_line(_KIND[name], recs[0], red, body, sys.maxsize) or "") + _head(name)

    # in priority order, the first entries whose smallest form fits beside each other
    least: dict[str, int] = {}
    for name in _REST:
        if name != "handoff" and pools[name][0]:
            bare = size(name, 0)
            if sum(least.values()) + bare <= room:
                least[name] = bare
    # each gets that and a fair share of the rest; the shortest first leaves more to the longer
    extra = room - sum(least.values())
    first = sorted(least, key=lambda n: size(n, pools[n][1]) - least[n])
    for left, name in zip(range(len(first), 0, -1), first, strict=True):
        took = place(name, 0, least[name] + extra // left)
        extra -= took - least[name]
        room -= took
    for name in ORDER:
        for i, rec in enumerate(pools.get(name, ((), 0))[0]):
            if i in lines.get(name, {}):
                continue
            used = place(name, i, room)
            room -= used
            if not used and rec.id not in dropped:
                dropped.append(rec.id)
    ordered = {n: [text for _i, text in sorted(found.items())] for n, found in lines.items()}
    return ordered, dropped


def _rest_line(item: str, total: Mapping[str, int], shown: Mapping[str, Sequence[str]]) -> str:
    """What of ``total`` is not ``shown``, and the command for each kind; "" when all is."""
    left = {n: count - len(shown.get(n, ())) for n, count in total.items()}
    said = [
        f"{n} more {_REST[name][0]}: `{_REST[name][1].format(item=item)}`"
        for name, n in left.items()
        if n > 0
    ]
    return "Not shown here: " + "; ".join(said) + "." if said else ""


def render(seed: Seed) -> str:
    out = [seed.preamble]
    for name, text in seed.sections:
        out.append(f"## {name}\n{text}")
    if seed.more:
        out.append(seed.more)
    return "\n".join(out)


def _rec(ident: str, title: str, body: str, origin: Origin) -> Rec:
    """A `Rec` with the author and trust the shared provenance rules give the record."""
    return Rec(ident, title, body, origin.trust, origin.by)


def from_state(
    state, repo: Path, item_id: str, *, handoff: str = "", handoff_by: str = ""
) -> SeedInput:
    """Fill a `SeedInput` from the folded ``state`` and the rule files of ``repo``.

    The decisions and rules are those that govern the item's files (`guidance.resolve`, as at every
    other door): the newest decision first, a decision of these files before a project-wide one; the
    rules by priority. A lesson has to share a word with the item. Decisions and lessons carry the trust `core.provenance` gives them; a rule file records
    no author trust, so it is shown as an agent's (never promoted to operator)."""
    item = state.items[item_id]
    scoped, always = governing(state, list(item.globs))
    body = f"{getattr(item, 'body', '') or ''} {' '.join(item.globs)}"
    text = set(tokens(item.title, body))

    def says(les) -> str:
        """The rule, or for a lesson recorded without one its why and how."""
        return les.rule or " ".join(x for x in (les.why, les.how) if x)

    def shared(les) -> int:
        return len(text & set(tokens(les.title, f"{says(les)} {' '.join(les.tags)}")))

    lessons = sorted(
        (les for les in state.lessons.values() if les.live and shared(les)),
        key=lambda les: (-shared(les), les.id),
    )

    def newest(found):
        return sorted(found, key=lambda d: d.at, reverse=True)

    rules = resolve(project_rules(repo), globs=item.globs, categories=item.tags)
    return SeedInput(
        item_id=item.id,
        item_title=item.title,
        item_body=getattr(item, "body", "") or "",
        globs=tuple(item.globs),
        needs=tuple(item.needs),
        decisions=tuple(
            _rec(d.id, d.title, d.decision, decision_origin(d))
            for d in [*newest(scoped), *newest(always)]
        ),
        rules=tuple(
            Rec(
                a.record.id,
                a.record.title,
                a.record.body,
                "agent",
                str(a.record.provenance.get("by", "")),
            )
            for a in rules
        ),
        lessons=tuple(_rec(les.id, les.title, says(les), lesson_origin(les)) for les in lessons),
        handoff=handoff,
        handoff_by=handoff_by,
    )
