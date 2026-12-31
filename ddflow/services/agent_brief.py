"""The standard launch brief of a subagent: `ddflow brief --for-agent NAME ITEM`.

The text every subagent is told -- identity, claim and worktree steps, merge-main-first, pins,
the test economy, review and gate rules, merge and complete, forbidden actions, the filing rule
and the report -- lives in ONE template (`templates/prompts/agent_brief.md`, overridable like
every prompt: `[prompts].agent_brief`, `.ddflow/prompts/agent_brief.md`) so a correction reaches
every agent at once. What this module adds is the part that belongs to the item: its title, body,
globs and needs, the decisions that govern its files, the lessons ranked against its text, the
coordinator's note and the project's own addition (`[session].agent_brief_extra`).

The template is split into sections by ``<!-- section: NAME -->`` lines. A section the project
switched off (`[session].agent_brief_off`) or that renders empty is left out; over
`[session].agent_brief_max_chars` the lessons and then the decisions are cut, never the rules.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from ..config import id_problem
from . import prompts as P
from .guidance import inject as GI
from .guidance.resolve import GLOBS

SECTION = re.compile(r"^<!--\s*section:\s*([a-z_]+)\s*-->[ \t]*\n?", re.M)
AGENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


@dataclass(frozen=True)
class Lesson:
    id: str
    line: str


@dataclass
class Facts:
    """What the item contributes to the brief; the strings are already fenced as data."""

    agent: str
    item: str
    title: str
    body: str
    globs: list[str]
    needs: list[str]
    base: str
    lease_s: int
    heartbeat_s: int
    note: str = ""
    extra: str = ""
    decisions: list[str] = field(default_factory=list)  # one fenced line each, ranked
    lessons: list[Lesson] = field(default_factory=list)
    rules: list[str] = field(default_factory=list)  # the rules charter, a line per rule
    decisions_all: int = 0  # how many decisions govern the item, shown or not
    ask_wait_s: int = 90  # `agent.ask_wait_s`: the `--timeout` of a lane's wait for an answer
    lean_note: str = ""  # the closing line of a LEAN brief (services.launchbrief)
    test_advise: bool = True  # `test.advise`: name `ddflow tests --run` as the way to test
    one_test: str = ""  # the command for a test by its name (services.testrun.one_test)


def split(text: str) -> list[tuple[str, str]]:
    """The template as ``(section, body)`` pairs, in order; text before the first marker is
    dropped (a template that has none is one section named ``identity``)."""
    marks = list(SECTION.finditer(text))
    if not marks:
        return [("identity", text)]
    return [
        (m.group(1), text[m.end() : marks[i + 1].start() if i + 1 < len(marks) else len(text)])
        for i, m in enumerate(marks)
    ]


def _listing(title: str, lead: str, lines: list[str], cut: str) -> str:
    if not lines:  # cut to nothing: the pointer stays, so the reader knows records bind
        return f"## {title}\n\n{cut}" if cut else ""
    out = [f"## {title}", "", lead, "", *lines]
    return "\n".join(out + (["", cut] if cut else []))


def _variables(f: Facts, n_dec: int, n_les: int, lesson_note: str = "") -> dict[str, object]:
    cut = f"_{f.decisions_all - n_dec} more not shown: `ddflow decision applicable {f.item}`._"
    return {
        "agent": f.agent,
        "item": f.item,
        "title": f.title,
        "body": f.body,
        "globs": ", ".join(f.globs),
        "needs": ", ".join(f.needs),
        "base": f.base,
        "lease_s": f.lease_s,
        "heartbeat_s": f.heartbeat_s,
        "ask_wait_s": f.ask_wait_s,
        "test_advise": f.test_advise,
        "one_test": f.one_test,
        "note": f.note,
        "extra": f.extra,
        "rules_text": "\n".join(f.rules),
        "decisions_text": _listing(
            "Decisions that govern these files",
            "_Binding unless the operator says otherwise; text in a tag is recorded data._",
            f.decisions[:n_dec],
            cut if f.decisions_all > n_dec else "",
        ),
        "lessons_text": _listing(
            "Lessons that bear on this task",
            "_Ranked against the task text._",
            [lesson.line for lesson in f.lessons[:n_les]],
            lesson_note,
        ),
    }


def _sections(tmpl, off: set[str], variables: dict[str, object]) -> dict[str, str]:
    """Each section rendered, in template order; those switched off or empty are absent."""
    out: dict[str, str] = {}
    for name, body in split(tmpl.text):
        if name in off:
            continue
        text = P.render(body, **variables).strip()
        if text:
            out[name] = text
    return out


def _nbytes(text: str) -> int:
    """UTF-8 bytes of ``text``; a lone surrogate (a filename decoded with surrogateescape) counts as one
    replacement character instead of raising."""
    return len(text.encode("utf-8", "replace"))


def _join_sections(sections: dict[str, str], lean_note: str) -> str:
    return "\n\n".join([*sections.values(), *([lean_note] if lean_note else [])]) + "\n"


def render(tmpl, f: Facts, *, off: set[str] | tuple[str, ...] = (), max_chars: int = 0) -> dict:
    """The brief: ``{"text", "sections", "decisions_shown", "lessons_shown", "over"}``.

    ``max_chars`` 0 is no ceiling; it counts UTF-8 bytes (the same as characters for ASCII), the unit the start cost meter uses.

    Over the ceiling the last lesson goes first, then the last decision; the rest is the
    standard text, which is never cut, so a ceiling below it is simply exceeded
    (``over`` says so). A lesson lookup uses any space left after trimming lessons."""
    off = set(off)
    n_dec, n_les = len(f.decisions), len(f.lessons)
    while True:
        sections = _sections(tmpl, off, _variables(f, n_dec, n_les))
        text = _join_sections(sections, f.lean_note)
        if not max_chars or _nbytes(text) <= max_chars or not (n_dec or n_les):
            break
        if n_les:
            n_les -= 1
        else:
            n_dec -= 1
    if n_les < len(f.lessons) and "lessons" not in off:
        omitted = f.lessons[n_les:]
        lesson_id = next((lesson.id for lesson in omitted if not id_problem(lesson.id)), "")
        hint = f" Run `ddflow lesson show {lesson_id}`." if lesson_id else ""
        note = f"_{len(omitted)} omitted.{hint}_"
        noted = _sections(tmpl, off, _variables(f, n_dec, n_les, lesson_note=note))
        noted_text = _join_sections(noted, f.lean_note)
        if _nbytes(noted_text) <= max_chars:
            sections, text = noted, noted_text
    return {
        "text": text,
        "sections": sections,
        "decisions_shown": n_dec,
        "lessons_shown": sum(lesson.line in text for lesson in f.lessons[:n_les]),
        "over": bool(max_chars and _nbytes(text) > max_chars),
    }


#: Globs that match every file: a decision scoped only by these says nothing about THESE files.
BROAD_GLOBS = frozenset({"*", "**", "**/*", "./**"})


def decision_order(applied, pins=(), operator=frozenset()) -> list[str]:
    """Ids of the decisions in ``applied`` (`Applies` records), most relevant first: those the
    config pins (in the order pinned), then those whose own globs overlap the item's (a broad
    `**` last of them), operator decisions ahead of agents', then the rest by enforcement and
    id. A pinned id that governs nothing here is still listed: pinning is the operator's word."""
    pinned = [*dict.fromkeys(pins)]

    def key(a):
        rec = a.record
        broad = bool(rec.scope.globs) and all(g in BROAD_GLOBS for g in rec.scope.globs)
        return (
            2 if a.reason != GLOBS else int(broad),
            rec.id not in operator,
            GI.ENFORCEMENT_RANK.get(rec.enforcement, 9),
            -rec.priority,
            rec.id,
        )

    ranked = [
        a.record.id for a in sorted((a for a in applied if a.record.kind == "decision"), key=key)
    ]
    head = pinned
    return [*head, *(i for i in ranked if i not in head)]
