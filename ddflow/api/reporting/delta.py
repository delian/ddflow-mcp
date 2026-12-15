"""`ddflow delta`: what changed since a time, as named sections of data (AE-delta-report).

One call and one fold for what a control session read with five commands and by parsing the
event files. Each section is data (`id`, `title`, `status`, `reason`, `needs_person`,
`data`, `lines`) so a template can select and order them (D-periodic-status-report). The
builders are `delta_sections`; this module picks them, runs them and renders the text.

A section that cannot be read is `unavailable` with the reason, never empty or zero.
Read-only: it writes no event and moves no reader's cursor.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from ...adapters import proc as P
from ...adapters.clock import DEFAULT as CLOCK
from ...core import clock
from ...core import outcome as O
from .._base import _load
from .delta_sections import SECTIONS, DeltaContext, DeltaPart, left_to_users

#: What reading a source can raise; anything else is a programming error and surfaces.
_SOURCE_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    LookupError,
    AttributeError,
    ArithmeticError,
    RuntimeError,
    ImportError,
    P.SubprocessError,
)


class _OneRead:
    """The log with its events read once: the guards under the recovery triage and the lane
    ledger each ask for the whole log again, and a report answers from one snapshot of it."""

    def __init__(self, log: Any) -> None:
        self._log = log
        self._events: list | None = None

    def read_all(self, *args: Any, **kwargs: Any) -> list:
        if args or kwargs:
            return self._log.read_all(*args, **kwargs)
        if self._events is None:
            self._events = self._log.read_all()
        return self._events

    def __getattr__(self, name: str) -> Any:
        return getattr(self._log, name)


def _parse_since(text: str, now: float) -> float:
    """``text`` as epoch seconds: a duration back from ``now``, or a date or time (UTC when it
    names no zone). A duration longer than the calendar means from the epoch. ``ValueError``
    when it is neither, or lies in the future."""
    text = (text or "").strip()
    try:
        start = now - clock.parse_duration(text)
    except ValueError:
        try:
            start = clock.parse_ts(text).timestamp()
        except ValueError:
            raise ValueError(
                f"since {text!r}: give a duration such as 90m or 24h, or a date or time such "
                "as 2026-12-14 or 2026-12-14T09:00Z"
            ) from None
    if start > now:
        raise ValueError(f"since {text!r} is in the future")
    return max(start, 0.0)


def _capped(data: dict[str, Any], cap: int) -> dict[str, Any]:
    """``data`` with every list cut to ``cap`` rows, the rest counted as ``<key>_more``
    (0: no cut). The builders list what matters most first, so a cut keeps it."""
    out: dict[str, Any] = {}
    for key, value in data.items():
        cut = cap > 0 and isinstance(value, list) and len(value) > cap
        out[key] = value[:cap] if cut else value
        if cut:
            out[f"{key}_more"] = len(value) - cap
    return out


def _section(ident: str, ctx: DeltaContext) -> dict[str, Any]:
    """One section as data. A builder that raises is `unavailable`: one broken source must not
    cost the reader the others, and must not read as "nothing happened"."""
    title, build = SECTIONS.get(ident, (ident, None))
    if build is None:
        known = ", ".join(SECTIONS)
        part = DeltaPart(reason=f"unknown section (known: {known})")
    else:
        try:
            part = build(ctx)
        except _SOURCE_ERRORS as exc:
            part = DeltaPart(reason=f"{type(exc).__name__}: {exc}")
    return {
        "id": ident,
        "title": title,
        "status": "unavailable" if part.reason else "ok",
        "reason": part.reason,
        "needs_person": part.needs_person,
        "data": part.data,
        "lines": part.lines,
    }


def _trim(sections: list[dict], rows: int, cap: int) -> list[dict]:
    """The sections as sent: the headline plus ``rows`` detail lines, data lists at ``cap``."""
    return [
        s
        if s.get("whole")
        else {**s, "data": _capped(s["data"], cap), "lines": s["lines"][: rows + 1]}
        for s in sections
    ]


def _render_delta(
    since: str, sections: list[dict], rows: int | None, lift: str, heading: str = "#"
) -> str:
    """``rows`` detail lines per section (None: all of them); the first line is the headline.
    ``lift`` names what shows the rest."""
    lines = [f"{heading} since {since}"]  # no age: the same question renders the same text
    for s in sections:
        if s["status"] == "unavailable":
            lines.append(f"{s['title']}: unavailable ({s['reason']})")
            continue
        head, *detail = s["lines"] or ["nothing"]
        lines.append(f"{s['title']}: {head}")
        shown = detail if rows is None or s.get("whole") else detail[:rows]
        lines.extend(f"  {d}" for d in shown)
        if rows and len(detail) > len(shown):
            lines.append(f"  +{len(detail) - len(shown)} more ({lift})")
    return "\n".join(lines) + "\n"


def delta_report(
    repo: Path,
    *,
    since: str = "",
    sections: str = "",
    full: bool = False,
    agent: str = "",
    arrange: Callable[[list[dict], DeltaContext], list[dict]] | None = None,
    heading: str = "#",
    relayed: bool = False,
) -> O.Outcome:
    """What changed since ``since`` (default ``[delta].since``), section by section.

    Each section's data lists are cut at ``[delta].data_rows`` and its lines at
    ``[delta].rows``; ``full`` lifts both, where ``[output].allow_full`` lets it. ``arrange``
    orders, drops or adds sections before the text is made (the periodic status report); a
    section marked ``whole`` is never cut. ``heading`` starts the first line. ``relayed``: the
    text is delivered to whoever reads next, so a user-run session's asks are left to it."""
    log, cfg, st = _load(repo, agent)
    now = CLOCK.wall()
    try:
        start = _parse_since(since or cfg.delta.since, now)
    except ValueError as exc:
        return O.failed("delta", str(exc))
    wanted = [n.strip() for n in (sections or cfg.delta.sections).split(",") if n.strip()]
    full = full and cfg.output.allow_full
    ctx = DeltaContext(
        repo=repo,
        log=_OneRead(log),
        cfg=cfg,
        st=st,
        now=now,
        since=start,
        agent=agent,
        full=full,
        leave=left_to_users(cfg, log, st, now) if relayed else frozenset(),
    )
    built = [_section(ident, ctx) for ident in dict.fromkeys(wanted or SECTIONS)]
    if arrange:
        built = arrange(built, ctx)
    stamp = clock.iso_at(start, timespec="seconds")
    lift = "--full" if cfg.output.allow_full else "[delta].rows"
    text = _render_delta(stamp, built, None if full else cfg.delta.rows, lift, heading)
    data: dict[str, Any] = {
        "since": stamp,
        "now": clock.iso_at(now, timespec="seconds"),
        "sections": built if full else _trim(built, cfg.delta.rows, cfg.delta.data_rows),
        "needs_person": [s["id"] for s in built if s["needs_person"]],
        "text": text,
    }
    if all(s["status"] == "unavailable" for s in built):
        return O.nothing("delta", "every requested section is unavailable", **data)
    return O.ok("delta", **data)
