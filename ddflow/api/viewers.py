"""List viewers over the folded state (read-only): one Outcome per request."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..adapters import clock as CLOCK
from ..core import limits as LIM
from ..core import outcome as O
from ..core import progress as PR
from ..core.complexity import configured_model, estimate
from ..core.plain import plain
from ..core.schedule import blocking_dependencies
from ..services import search as S
from ..services import session_view as SV
from ..services import viewers as V
from ._base import _load


def empty_list(kind: str, limit: int = V.DEFAULT_LIMIT) -> dict[str, Any]:
    """The list payload with no rows: what a refused list carries, so `.rows` always exists.
    Its `limit` is the one the engine would have used: 0 is the most, a larger one is cut."""
    cap = LIM.max_limit(kind)
    limit = cap if limit == 0 else min(limit, cap)
    return {
        "record_kind": kind,
        "rows": [],
        "total": 0,
        "shown": 0,
        "limit": limit,
        "truncated": False,
        "filters": {},
        "offset": 0,
        "next": None,
        "clamped_from": None,
    }


def view_list(  # noqa: PLR0913 -- one reader carries every viewer filter
    repo: Path,
    kind: str,
    *,
    state: str = "",
    phase: str = "",
    tag: str = "",
    agent: str = "",
    since: str = "",
    item: str = "",
    match: str = "",
    limit: int = V.DEFAULT_LIMIT,
    offset: int = 0,
    requested_agent: str = "",
    _loaded: tuple[Any, Any, Any] | None = None,
) -> O.Outcome:
    """Filtered, bounded rows of `kind` (task|phase|bug|research|lesson|session)."""
    _log, cfg, st = _loaded if _loaded is not None else _load(repo, requested_agent)
    try:
        view = V.list_view(
            st,
            cfg,
            kind,
            state=state,
            phase=phase,
            tag=tag,
            agent=agent,
            since=since,
            item=item,
            match=match,
            limit=limit,
            offset=offset,
        )
    except V.ViewError as exc:
        # A refusal keeps the list shape (no rows), so a reader of `.rows` never meets a
        # missing key.
        return O.refused("view.list", str(exc), **empty_list(kind, limit))
    rows = view.rows
    if kind == "task":
        model = configured_model(cfg.metrics.estimate_model)
        rows = [
            {**row, "complexity_estimate": plain(estimate(task, model=model))}
            if (task := st.items.get(row["id"])) is not None
            else row
            for row in rows
        ]
    data: dict[str, Any] = {
        "record_kind": view.kind,
        "rows": rows,
        "total": view.total,
        "shown": len(view.rows),
        "limit": view.limit,
        "truncated": view.truncated,
        "filters": view.filters,
        "offset": view.offset,
        "next": view.next,
        "clamped_from": view.clamped_from,
    }
    if not view.rows:
        which = f" matching {view.filters}" if view.filters else ""
        return O.nothing("view.list", f"No {kind} records{which}.", **data)
    return O.ok("view.list", **data)


def phase_progress(st: Any, phase_id: str) -> tuple[int, int]:
    """(done, total) of the tasks below a phase: ``core.progress.phase_tally``, so an
    abandoned task is out of the total as on the board (B01281f654e)."""
    n = PR.phase_tally(st, phase_id)
    return n.done, n.live


def annotate_phase_rows(
    st: Any, cfg: Any, rows: list[dict[str, Any]], *, agent: str = "", now: float | None = None
) -> list[dict[str, Any]]:
    """Add done/ready/total using one planner read in the caller's agent context."""
    at = CLOCK.DEFAULT.wall() if now is None else now
    ready, _blocked = V.phase_view_tally(st, cfg, [r["id"] for r in rows], now=at, agent=agent)
    for row in rows:
        row["done"], row["total"] = phase_progress(st, row["id"])
        row["ready"] = ready.get(row["id"], 0)
    return rows


def phase_status(
    repo: Path,
    phase_id: str = "",
    *,
    agent: str = "",
    all_phases: bool = False,
    now: float | None = None,
) -> O.Outcome:
    """Name, state, done/ready/total, blocked count, and next ready blocking dependency."""
    log, cfg, st = _load(repo, agent)
    if phase_id and all_phases:
        return O.refused(
            "view.phase_status",
            "--all lists every phase: give either --all or one id, not both",
            phases=[],
            total=0,
        )
    if phase_id:
        it = st.items.get(phase_id)
        if it is None or it.removed or it.kind != "phase":
            return O.refused("view.phase_status", f"no phase {phase_id!r}", phases=[], total=0)
        phases = [it]
    elif not all_phases:
        return O.refused(
            "view.phase_status",
            "give a phase id, or --all for every phase",
            phases=[],
            total=0,
        )
    else:
        phases = list(st.phases())

    if not phases:
        return O.nothing("view.phase_status", "No phases.", phases=[], total=0)
    me = log.agent_id
    at = CLOCK.DEFAULT.wall() if now is None else now
    ready, blocked = V.phase_view_tally(st, cfg, [ph.id for ph in phases], now=at, agent=me)
    upstream = blocking_dependencies(st, cfg, [ph.id for ph in phases], agent=me, now=at)
    rows: list[dict[str, Any]] = []
    for ph in phases:
        done, total = phase_progress(st, ph.id)
        blocked_count = blocked.get(ph.id, 0)
        next_deps = upstream.get(ph.id, [])
        rows.append(
            {
                "id": ph.id,
                "name": V._item_row(st, ph, cfg)["title"],
                "state": ph.state,
                "done": done,
                "ready": ready.get(ph.id, 0),
                "total": total,
                "blocked": blocked_count,
                "next_blocking_dep": next_deps[0].id if next_deps else "",
            }
        )
    return O.ok("view.phase_status", phases=rows, total=len(rows))


#: The selector arguments each kind takes, beyond the state/owner/since filters, which the
#: engines check themselves; any other one that is set is refused.
_TAKES: dict[str, frozenset[str]] = {
    "task": frozenset({"phase", "tag", "all", "offset", "match"}),
    "phase": frozenset({"tag", "all", "offset", "match"}),
    "bug": frozenset({"phase", "tag", "all", "item", "offset", "match"}),
    "research": frozenset({"phase", "tag", "all", "offset", "match"}),
    "lesson": frozenset({"tag", "all", "offset", "match"}),
    "session": frozenset({"id"}),
    "search": frozenset({"query", "mode", "sources", "source", "phase"}),
}

#: What `view_read` answers: the list kinds, plus a text search.
#: `V.KINDS[:4]` is task/phase/bug/research; lesson was inserted after research, so it is
#: named explicitly rather than sliding the slice.
READ_KINDS = ("task", "phase", "bug", "research", "lesson", "session", "search")


def _finish_list_read(out: O.Outcome, kind: str, loaded: tuple[Any, Any, Any] | None) -> O.Outcome:
    if "filters" in out.data:
        out.data["filters"] = _filters(out.data["filters"])
    if kind != "phase" or "rows" not in out.data:
        return out
    assert loaded is not None  # kind=phase loaded above; one snapshot for rows and tally.
    log, cfg, st = loaded
    annotate_phase_rows(st, cfg, out.data["rows"], agent=log.agent_id)
    return out


def view_read(  # noqa: PLR0913 -- one tool carries every viewer filter
    repo: Path,
    kind: str,
    *,
    id: str = "",
    query: str = "",
    state: str = "",
    phase: str = "",
    tag: str = "",
    owner: str = "",
    since: str = "",
    item: str = "",
    match: str = "",
    limit: int = V.DEFAULT_LIMIT,
    all: bool = False,
    mode: str = "ranked",
    sources: str = "",
    source: str = "",
    offset: int = 0,
    requested_agent: str = "",
) -> O.Outcome:
    """The one read over every viewer (task|phase|bug|research|session|search): the same
    rows and shape as the CLI's `list` / `session list|show` / `search` with `--json`.
    `id` (session only) is one session in full; `query` is what `search` looks for."""
    if kind not in READ_KINDS:
        return O.refused(
            "view.read",
            f"unknown kind {kind!r}: one of {', '.join(READ_KINDS)}",
            **empty_list(kind, limit),
        )
    given = {
        "id": id,
        "query": query,
        "tag": tag,
        "all": all,
        "mode": mode if mode != "ranked" else "",
        "sources": sources,
        "source": source,
        "phase": phase,
        "item": item,
        "offset": offset,
        "match": match,
    }
    stray = sorted(k for k, v in given.items() if v and k not in _TAKES[kind])
    if stray:
        # Refused, not ignored: `kind=session tag=x` returning every session would read as
        # "these carry x", which the log does not say (the engine does the same per kind).
        return O.refused(
            "view.read",
            f"kind={kind} has no {', '.join(stray)} (it takes: {', '.join(sorted(_TAKES[kind]))})",
            **empty_list(kind, limit),
        )
    if kind == "session":
        return _read_session(repo, id, state, owner, since, limit)
    if kind == "search":
        return _read_search(repo, query, mode, sources, state, phase, owner, since, limit, source)
    if kind == "bug" and not state and not all:
        state = "open"
    if kind == "lesson" and not state and not all:
        # Live lessons unless `all`: a superseded one is kept, not current, exactly as a
        # fixed bug is. The same default the CLI applies, so both surfaces agree.
        state = "live"
    loaded = _load(repo, requested_agent) if kind == "phase" else None
    out = view_list(
        repo,
        kind,
        state=state,
        phase=phase,
        tag=tag,
        agent=owner,
        since=since,
        item=item,
        match=match,
        limit=limit,
        offset=offset,
        requested_agent=requested_agent,
        _loaded=loaded,
    )
    return _finish_list_read(out, kind, loaded)


def _filters(given: dict[str, str]) -> dict[str, str]:
    """Echoed under the flag's own name: replaying `agent` would be identity."""
    return {("owner" if k == "agent" else k): v for k, v in given.items()}


def _read_session(
    repo: Path, sid: str, state: str, owner: str, since: str, limit: int
) -> O.Outcome:
    log, cfg, _st = _load(repo)
    try:
        if sid:
            return O.ok(
                "view.session", record_kind="session", **SV.show_session(log.read_all(), cfg, sid)
            )
        view = SV.list_sessions(
            log.read_all(), cfg, state=state, agent=owner, since=since, limit=limit
        )
    except SV.SessionViewError as exc:
        return O.refused("view.session", str(exc), **empty_list("session", limit))
    data: dict[str, Any] = {
        "record_kind": "session",
        "rows": view.rows,
        "total": view.total,
        "shown": len(view.rows),
        "limit": view.limit,
        "truncated": view.truncated,
        "filters": _filters(view.filters),
    }
    if not view.rows:
        return O.nothing(
            "view.session",
            "No sessions" + (f" matching {data['filters']}." if view.filters else "."),
            **data,
        )
    return O.ok("view.session", **data)


def _read_search(
    repo: Path,
    query: str,
    mode: str,
    sources: str,
    state: str,
    phase: str,
    owner: str,
    since: str,
    limit: int,
    source: str = "",
) -> O.Outcome:
    log, cfg, st = _load(repo)
    try:
        res = S.search(
            st,
            log.read_all(),
            cfg,
            query,
            S.Filters(sources, state, phase, owner, since, source),
            mode=mode,
            limit=limit,
            repo=repo,
        )
    except S.SearchError as exc:
        return O.refused("view.search", str(exc), **empty_list("search", limit))
    data: dict[str, Any] = {
        "record_kind": "search",
        "query": res.query,
        "mode": res.mode,
        "rows": res.rows,
        "total": res.total,
        "shown": len(res.rows),
        "limit": res.limit,
        "truncated": res.truncated,
        "searched": res.searched,
        "filters": _filters(res.filters),
        "note": res.note,
    }
    if not res.rows:
        return O.nothing(
            "view.search",
            f"No matches for {res.query!r} ({res.mode}); searched {res.searched} records.",
            **data,
        )
    return O.ok("view.search", **data)
