"""`build`: the request pack over ONE folded State (PRQ-pack-core).

What exists, what is planned, what governs and where new work would sit, for a request
that has no item yet. Every section reads the same `Ctx` (one similarity index, built
once); a section that raises is `unavailable` with the reason, never empty; the text is
index-first and cut to a character budget, lowest-ranked rows of the longest section
first, and every cut is counted in a `left out` line. Pure: no store, no log, no clock
of its own (``now`` is passed), nothing appended.
"""

from __future__ import annotations

from typing import Any

from ...config_sections.intake import PACK_SECTIONS, QUICK_SECTIONS
from ...core import textsim
from ...core.model import State
from . import sections as S
from .context import EMPTY, UNAVAILABLE, Ctx, Section, Unavailable, cut

QUICK, STANDARD = "quick", "standard"
#: Sections whose lines are a fixed list, not ranked rows: they print no counts.
_LISTS = ("agent_part",)
#: What a section may fail with and still leave the pack standing: bad data in a record
#: (a value, a key, a type), an unreadable file, a fault its own code raised. Anything
#: else (a KeyboardInterrupt, a MemoryError) is not a section's to swallow.
FAULTS = (
    ArithmeticError,
    AttributeError,
    LookupError,
    OSError,
    RuntimeError,
    TypeError,
    ValueError,
)


def depth_of(cfg, asked: str = "") -> str:
    """The depth of this call: what was asked, else `[intake].depth` (`auto` is standard)."""
    depth = asked or cfg.intake.depth
    return STANDARD if depth == "auto" else depth


def wanted(cfg, depth: str, only: list[str] | None = None) -> list[str]:
    """The sections to build, in `PACK_SECTIONS` order: the project's, the depth's, the
    call's (``None``: no narrowing; an empty list is none of them)."""
    names = [s for s in PACK_SECTIONS if s in cfg.intake.sections]
    if depth == QUICK:
        names = [s for s in names if s in QUICK_SECTIONS]
    return names if only is None else [s for s in names if s in only]


def _run(name: str, ctx: Ctx) -> Section:
    """One section, or `unavailable` with why: a section's fault must not cost the others,
    and it must never read as an empty section."""
    try:
        return S.BUILDERS[name](ctx)
    except Unavailable as exc:
        return Section(name, UNAVAILABLE, str(exc))
    except FAULTS as exc:
        return Section(name, UNAVAILABLE, f"{type(exc).__name__}: {exc}")


def _head(sec: Section) -> str:
    note = f"; {sec.note}" if sec.note else ""
    if sec.status == UNAVAILABLE:
        return f"{sec.name}: unavailable: {sec.reason}{note}"
    if sec.status == EMPTY:
        return f"{sec.name}: {sec.reason}{note}"
    if sec.name in _LISTS:
        return f"{sec.name}: {sec.note}"
    more, cut_lines = "", sec.extra.get("cut_lines", 0)
    capped = sec.left_out - sec.extra.get("cut_rows", 0)  # by --rows, not by the budget
    if capped:
        rows = len(sec.rows) + sec.left_out
        more = f" ({sec.knob} = {rows})" if sec.knob else f" (--section {sec.name} --rows {rows})"
    if cut_lines:  # a budget cut comes back with a larger budget, never with more rows
        more += f", {cut_lines} line(s) cut to fit --max-chars"
    return f"{sec.name}: {len(sec.rows)} shown, left out: {sec.left_out}{more}{note}"


def render(head: str, secs: list[Section]) -> str:
    out = [head]
    for sec in secs:
        out.append(_head(sec))
        out += [f"  {line}" for line in [*sec.lines, *sec.tail]]
    return "\n".join(out)


def fit(head: str, secs: list[Section], limit: int) -> str:
    """The text within ``limit`` characters. Rows go first (the last row of whichever
    section prints most), then tail lines one at a time from the last section back; each
    cut is counted (`cut_lines`, and `left_out` for a row) and the heading names the budget.
    The headings stay: a cut pack keeps its shape and says what it dropped."""
    text = render(head, secs)
    while len(text) > limit:
        rowed = [s for s in secs if s.lines]
        tailed = [s for s in reversed(secs) if s.tail]
        if rowed:
            sec = max(rowed, key=lambda s: len(s.lines) / s.share)
            sec.lines.pop()
            if len(sec.rows) > len(sec.lines):  # a row and its line go together
                sec.rows.pop()
            sec.left_out += 1
            sec.extra["cut_rows"] = sec.extra.get("cut_rows", 0) + 1
        elif tailed:
            sec = tailed[0]
            sec.tail.pop()
        else:  # the headings alone are over the budget: the last resort, and it says so
            return text[: limit - 1] + "…" if limit > 1 else text[: max(0, limit)]
        sec.extra["cut_lines"] = sec.extra.get("cut_lines", 0) + 1
        text = render(head, secs)
    return text


def build(  # noqa: PLR0913 -- one keyword per knob a call may override
    cfg,
    st: State,
    text: str,
    *,
    now: float,
    depth: str = "",
    only: list[str] | None = None,
    phase: str = "",
    tag: str = "",
    max_chars: int | None = None,
    rows: int | None = None,
    floor: float | None = None,
    landing=None,
) -> dict[str, Any]:
    """The pack for ``text`` as data: `sections` (each with its rows, status and what it
    left out), the bounded `text`, and which sections were `unavailable`."""
    ik = cfg.intake
    depth = depth_of(cfg, depth)
    floor = ik.relevance_floor if floor is None else float(floor)
    ctx = Ctx(
        cfg,
        st,
        text,
        now,
        rows=ik.section_rows if rows is None else int(rows),
        floor=floor,
        line=ik.line_chars,
        phase=phase,
        tag=tag,
        landing=landing,
    )
    secs = [_run(name, ctx) for name in wanted(cfg, depth, only)]
    digest = textsim.digest(text)
    head = f"plan request {digest}: depth {depth}, floor {floor:g} (a read; `ddflow show <id>`)"
    limit = ik.max_chars if max_chars is None else int(max_chars)
    body = fit(head, secs, limit)
    return {
        # The request is the caller's own text: quoted within the budget, never whole.
        "request": {"hash": digest, "text": cut(text, limit)},
        "depth": depth,
        "floor": floor,
        "sections": [s.as_dict() for s in secs],
        "unavailable": [s.name for s in secs if s.status == UNAVAILABLE],
        "left_out": sum(s.left_out for s in secs),
        "text": body,
    }
