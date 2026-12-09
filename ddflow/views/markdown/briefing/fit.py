"""Fitting the brief's sections into the token budget, and `brief` itself. (split from briefing.py, r-small-files)."""

from __future__ import annotations

import re
from pathlib import Path

from ....config import Config
from ....core import provenance as PV
from ....core.model import State
from ....core.schedule import Plan
from .recovery import _brief_recovery
from .sections import (
    _brief_current,
    _brief_decisions,
    _brief_jobs,
    _brief_lessons,
    _brief_memories,
    _brief_ready,
    _brief_skills,
)

#: Each section's share of the brief's budget, in the brief's order, when the whole does
#: not fit (B1472311a63). Cutting from the bottom alone let any long section -- other
#: items' jobs, leftovers, blocked items, eight decisions of 7309 characters -- take the
#: space of everything after it, so the rules and lessons never reached the agent. A
#: section that needs less leaves the rest to the sections that need more, in proportion
#: to their shares.
_SECTION_SHARE: dict[str, float] = {
    "recovery": 0.10,
    "jobs": 0.05,
    "current": 0.20,
    "ready": 0.12,
    "decisions": 0.25,
    "memories": 0.08,
    "rules": 0.02,
    "lessons": 0.15,
    "skills": 0.03,
}

#: Where the rest of a trimmed section is.
_SECTION_MORE: dict[str, str] = {
    "recovery": "`ddflow recover`",
    "jobs": "`ddflow job list`",
    "current": "`ddflow show {item}`",
    "ready": "`ddflow next`",
    "decisions": "`ddflow decision applicable {item}`",
    "memories": "`ddflow memory list`",
    "rules": "the rules file",
    "lessons": "`ddflow recall <topic>`",
    "skills": "`ddflow recall <topic>`",
}

#: The words a trimmed section ends with.
SECTION_TRIMMED = "cut to fit session.brief_max_tokens"

#: The least a section is allowed when trimmed: its heading and a line or two.
_SECTION_FLOOR = 160
#: How many left-out records a trimmed section names; the rest are counted.
_SECTION_NAMED = 6


def _record_id(line: str) -> str:
    """The id of the fenced record a brief line quotes, "" for none."""
    m = re.search(rf'<{PV.TAG} kind="[^"]*" id="([^"]*)"', line)
    return m.group(1) if m else ""


def _trim_section(name: str, lines: list[str], room: int, item: str) -> list[str]:
    """``lines`` cut at a line boundary to ``room`` characters, ending with one line that
    says how much is missing and where it is. Records left out are NAMED: an agent may
    not know a binding decision's text, but it must know the decision exists."""
    where = _SECTION_MORE.get(name, "`ddflow brief`").format(item=item or "<id>")
    kept: list[str] = []
    used = 0
    for i, line in enumerate(lines):
        rest = lines[i:]
        seen = {_record_id(k) for k in kept}
        ids = list(dict.fromkeys(r for r in map(_record_id, rest) if r and r not in seen))
        entries = sum(1 for ln in rest if ln.startswith("- ")) or len([ln for ln in rest if ln])
        named = f": {', '.join(ids[:_SECTION_NAMED])}" if ids else ""
        if len(ids) > _SECTION_NAMED:  # bounded: hundreds of ids would overrun the share
            named += f" and {len(ids) - _SECTION_NAMED} more"
        marker = f"- _[{entries} more {SECTION_TRIMMED}{named}; {where}]_"
        # The heading (and the blank lines around it) stays: a section cut to nothing
        # would read as a section with nothing in it.
        heading = not any(k.startswith("#") for k in kept) and (
            not line.strip() or line.startswith("#")
        )
        if used + len(line) + 1 + len(marker) + 1 > room and not heading:
            if any(ln.strip() for ln in rest):
                kept.append(marker)
            return kept
        kept.append(line)
        used += len(line) + 1
    return kept


def _allowances(sections: list[tuple[str, list[str]]], sizes: list[int], room: int) -> list[int]:
    """Each section's share of ``room``, raised to the floor, never more than it needs --
    and never more than ``room`` in all (critic): what the floors add is taken back from
    the sections above their floor, in proportion. Floors that cannot all fit fall back to
    the plain shares, which sum to ``room``."""
    want = [
        min(size, max(int(room * _SECTION_SHARE.get(name, 0.05)), _SECTION_FLOOR))
        for (name, _), size in zip(sections, sizes, strict=True)
    ]
    over = sum(want) - room
    if over <= 0:
        return want
    spare = [w - min(size, _SECTION_FLOOR) for w, size in zip(want, sizes, strict=True)]
    if sum(spare) < over:
        return [
            min(size, int(room * _SECTION_SHARE.get(name, 0.05)))
            for (name, _), size in zip(sections, sizes, strict=True)
        ]
    total = sum(spare)
    return [w - -(-over * sp // total) for w, sp in zip(want, spare, strict=True)]


def _fit_sections(
    sections: list[tuple[str, list[str]]], room: int, item: str
) -> tuple[list[str], bool]:
    """The sections joined, each trimmed to its share when the whole exceeds ``room``
    characters. Returns the lines and whether anything was cut."""
    sizes = [len("\n".join(lines)) + 1 if lines else 0 for _, lines in sections]
    if sum(sizes) <= room:
        return [line for _, lines in sections for line in lines], False
    allow = _allowances(sections, sizes, room)
    slack = room - sum(allow)
    # What one section leaves goes to those that still want more, by share; a section
    # that gets all it wants returns the rest to the pool for another pass.
    while slack > 0:
        wanting = [i for i, size in enumerate(sizes) if size > allow[i]]
        if not wanting:
            break
        weight = sum(_SECTION_SHARE.get(sections[i][0], 0.05) for i in wanting)
        given = 0
        for i in wanting:
            share = _SECTION_SHARE.get(sections[i][0], 0.05) / weight
            extra = min(sizes[i] - allow[i], max(1, int(slack * share)), slack - given)
            allow[i] += extra
            given += extra
        slack -= given
    out: list[str] = []
    trimmed = False
    for (name, lines), size, room_i in zip(sections, sizes, allow, strict=True):
        if size <= room_i:
            out += lines
        else:
            out += _trim_section(name, lines, room_i, item)
            trimmed = True
    return out, trimmed


def _assemble(
    prefix: list[str],
    sections: list[tuple[str, list[str]]],
    chars: int,
    note: str,
    charter: str,
    item: str,
) -> str:
    """The brief's text within ``chars``: the sections cut to what the charter (set aside
    first, appended whole) leaves, then the backstop for a heading that alone overran its
    share -- the note counts too, the backstop cuts the sections, never the charter, and
    ``prefix`` (the head and the RESUME slice) is never cut (DX-recover-brief-slice): a
    squeeze takes from the budgeted sections, never from recoverable work. When even the
    note no longer fits after the prefix (a RESUME slice that alone fills the budget),
    the slice stays and the note goes while a trimmed section's own marker still says
    where its rest is. With no marker left the note stays over the cap: the backstop can
    cut the body to nothing, and a pack that ends at its head must still say it was cut."""
    set_aside = len(charter) + 2 if charter else 0
    cap = chars - set_aside
    prefix_text = "\n".join(prefix)
    # Reserve the note's room only when the note could ever be appended (prefix + note
    # must fit below the cap): reserving it unconditionally charged the body for a note
    # that would be dropped, which starved sections that fit without it (duck/critic
    # _assemble findings).
    note_room = len(note) if len(prefix_text) + len(note) + 1 <= cap else 0
    room = chars - len(prefix_text) - note_room - 1 - set_aside
    body_lines, trimmed = _fit_sections(sections, max(1, room), item)
    body = "\n".join(body_lines)
    text = prefix_text + ("\n" + body if body else "")
    if len(text) + (len(note) if trimmed else 0) > cap:
        # The backstop cuts the BODY only: the head and the reserved RESUME slice hold.
        # With no note reserved (prefix + note alone exceed the cap), the body keeps
        # its place; nothing may cut the prefix.
        room = max(0, cap - len(prefix_text) - 1 - (len(note) if note_room else 0))
        if len(body) > room:  # a body already inside the room loses nothing here
            body = body[:room].rsplit("\n", 1)[0]
        text = prefix_text + ("\n" + body if body else "")
        trimmed = True
    if trimmed:
        text += note if len(text) + len(note) <= cap or SECTION_TRIMMED not in body else ""
    return text + ("\n\n" + charter if charter else "")


def _queue_note(text: str, note: str, plan: Plan, chars: int) -> str:
    """Use the existing truncation footer when the queue section was cut entirely."""
    body, footer, after = text.rpartition(note)
    if not footer or len(note) > chars or "\n## Ready now\n" in body:
        return text
    ready = len(plan.ready)
    blocked = len({row.item for row in plan.blocked} - set(plan.capped))
    if not (ready or blocked):
        return text
    lead = f"\n\n_[brief truncated. Ready now: {ready}"
    tail = f". Blocked: {blocked}. `ddflow next --blocked` `ddflow recall`]_"
    first = f" ({plan.ready[0].id})" if ready else ""
    if len(lead) + len(first) + len(tail) > len(note):
        first = ""
    summary = lead + first + tail
    return body + summary + after if len(summary) <= len(note) else text


def brief(  # noqa: PLR0913 -- each section's input, all keyword-only; held/suggested decide the heading
    state: State,
    cfg: Config,
    plan: Plan,
    *,
    repo: Path | None = None,
    item: str = "",
    lessons: list[dict] | None = None,
    skills: list | None = None,
    rules: str = "",
    recovery: list | None = None,
    decisions: list | None = None,
    memories: list | None = None,
    held: list[str] | None = None,
    suggested: bool = False,
    reserve: int = 0,
    loops: list | None = None,
    agent: str = "",
    charter: str = "",
) -> str:
    """The session-start pack, under ``session.brief_max_tokens``.

    Ordered by what an agent must not miss: anything needing rescue first, then what
    it is doing, then what it may do next, then the lessons that bear on it. The RESUME
    slice (recoverable work) is reserved from the section-trimming pass but capped to half
    the budget (``B027549013a``), with the overflow named by a ``ddflow recover`` note;
    when the rest does not fit, each section is cut to its share of the budget
    (``_SECTION_SHARE``, B1472311a63) and says what it left out and where it is; what a
    short section does not use goes to the ones after it, head first, so the
    safety-critical head still survives a squeeze -- and no section ahead of them can
    cut the decisions, rules and lessons out. Cutting from the bottom remains only as
    the backstop.
    """
    sections: list[tuple[str, list[str]]] = [(name, []) for name in _SECTION_SHARE]
    # "recovery" leads _SECTION_SHARE but is no longer a trimmed section: the RESUME
    # slice is reserved and never cut by the budget (DX-recover-brief-slice), so it
    # leaves the budgeted set first (dict order is the literal order: recovery leads).
    sections.pop(0)
    part = dict(sections)
    reserved: list[str] = []
    _brief_recovery(reserved, recovery or [], state=state, cfg=cfg, item=item)
    _brief_jobs(part["jobs"], state, item, agent)
    if item:
        _brief_current(
            part["current"], state, cfg, item, repo, held=held, suggested=suggested, loops=loops
        )
    _brief_ready(part["ready"], plan)
    _brief_decisions(part["decisions"], decisions or [])
    # `memories` is every LIVE one, newest first; how many to show is this view's call.
    shown = (memories or [])[: cfg.memory.brief_items]
    _brief_memories(part["memories"], shown)
    if shown and len(memories or []) > len(shown):
        part["memories"].append(
            f"- _{len(memories or []) - len(shown)} more: `ddflow memory list`, or "
            f"`ddflow recall <topic>`._"
        )
    if rules:
        title = "## Rules for these files" if charter else "## Project rules"
        part["rules"] += ["", title, "", *rules.strip().split("\n")]
    _brief_lessons(part["lessons"], cfg, lessons or [], state)
    _brief_skills(part["skills"], skills or [])

    head: list[str] = ["# ddflow brief", ""]
    if any(PV.TAG in line for _, lines in sections for line in lines):
        head[1:1] = [f"_{PV.DATA_RULE}_", ""]
    # `reserve`: tokens a caller will PREPEND (the new-reports block), so the whole stays
    # inside the budget and it is the bottom that gives way.
    budget = max(1, cfg.session.brief_max_tokens - reserve)
    note = (
        f"\n\n_[brief truncated at {budget} tokens "
        f"(session.brief_max_tokens); `ddflow show <id>` for detail]_"
    )
    # The RESUME slice opens the pack, before even its own heading line (duck #2): a
    # session that starts after a crash must see recoverable work in the first line.
    # B027549013a: the slice is reserved from the budget, but BOUNDED to half of it -- the
    # bound the reports block keeps -- so a focused brief on a busy repo's per-band list of
    # OTHER crashes cannot starve the item's own Current/decisions/lessons down to nothing.
    # (The charter is separately clamped by CH.block's own reserve.) `ddflow recover` lists
    # every entry beyond the bound.
    bound = max(_SECTION_FLOOR, budget * 2)
    if len("\n".join(reserved)) > bound:
        kept: list[str] = []
        used = 0
        for line in reserved:
            if used + len(line) + 1 > bound:
                break
            kept.append(line)
            used += len(line) + 1
        kept.append("")
        kept.append(
            "_more recoverable entries past the slice's bound: `ddflow recover` lists them._"
        )
        kept.append("")
        reserved = kept
    chars = budget * 4
    text = _assemble(reserved + head, sections, chars, note, charter, item)
    return _queue_note(text, note, plan, chars)
