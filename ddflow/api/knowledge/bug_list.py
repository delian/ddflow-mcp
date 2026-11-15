"""The bug list's knowledge-level facets: severity, the fix-task edge, severity order."""

from __future__ import annotations

from pathlib import Path

from ...core import outcome as O
from ...core.records import BLOCKED, SIGHTINGS_THAT_CONFIRM
from .._base import _load
from ..viewers import view_list

BUG_SEVERITIES = ("low", "medium", "high", "critical")
#: Where each declared severity ranks (0 first); anything else -- "" for a bug filed
#: without one -- ranks after every declared severity (`severity_rank`).
SEVERITY_RANK = {sev: i for i, sev in enumerate(reversed(BUG_SEVERITIES))}


def severity_rank(severity: str) -> int:
    """0 first: `critical`. A severity that is not one of `BUG_SEVERITIES` -- an empty
    one included -- ranks after every declared severity."""
    return SEVERITY_RANK.get((severity or "").strip().lower(), len(SEVERITY_RANK))


def _whole_bug_set(repo: Path, filters: dict) -> tuple[list[dict], dict]:
    """Every matched bug row, past the engine's cap: `(rows, dict)` -- rows is the whole
    set, dict is the first page's base data (`total` from there is the whole match
    count). The read surfaces echo `agent` under the flag's own name `owner`
    (`api/viewers._filters`); the engine kwarg is `agent`, so the MCP path's `owner` in
    `filters` must map back, or the re-fetch happens with a kwarg `view_list` does not
    take."""
    filters = {
        ("agent" if k == "owner" and "agent" not in filters else k): v
        for k, v in dict(filters).items()
    }
    fresh = view_list(repo, "bug", **filters, limit=0, offset=0)
    full = list(fresh.data["rows"])
    # The engine normalizes `limit=0` to its cap before the rows come back (a
    # successful page's limit is never 0), so one call tops out at the cap while `total`
    # keeps the whole match count: page the rest at the stride the engine advertised, so
    # an offset at or past the cap is not an unreachable empty page `next` refuses to
    # move off.
    stride = fresh.data["limit"]
    while len(full) < fresh.data["total"]:
        more = view_list(repo, "bug", **filters, limit=stride, offset=len(full))
        chunk = list(more.data["rows"])
        if not chunk:
            break  # said the cap, gave less: what it gave stands
        full.extend(chunk)
    return full, dict(fresh.data)


def _page_from_whole(repo: Path, data: dict, st, severity: str, sort: str) -> O.Outcome:
    """The whole matched set, narrowed by `severity` and ordered per `sort`, paged at the
    caller's offset/limit. The engine's page was already cut newest-first; the severity
    filter narrows BEFORE the cut, so `total` is the filtered count, never the
    unfiltered one."""
    full, basis = _whole_bug_set(repo, dict(data["filters"]))
    for r in full:
        _row_edges(r, st)
    if severity:
        full = [r for r in full if (r.get("severity") or "").strip().lower() == severity]
        basis["total"] = len(full)
        basis["filters"] = {**basis.get("filters", {}), "severity": severity}
    if sort == "severity":
        full.sort(key=lambda r: r["id"])
        full.sort(key=lambda r: severity_rank(r.get("severity") or ""))
    base = dict(basis)
    off, lim = data["offset"], data["limit"]
    base["offset"] = off
    base["limit"] = lim
    base["rows"] = full[off:] if not lim else full[off : off + lim]
    base["shown"] = len(base["rows"])
    base["truncated"] = base["total"] > off + base["shown"]
    base["next"] = off + base["shown"] if base["truncated"] else None
    if not base["rows"]:
        return O.nothing("view.list", f"No bugs with severity {severity}.", **base)
    return O.ok("bug", **base)


def finish_bug_list(repo: Path, out: O.Outcome, sort: str = "", severity: str = "") -> O.Outcome:
    """The bug facets the shared list engine defers to the domain (`services/viewers.py`
    renders the row's id/state/title/owner/updated and the newest-first page): severity,
    the fix-task edge and that task's dependency edges. One function, so the CLI
    (`viewers_lists.cmd_list`) and the MCP `ddflow_list` shaping (`surfaces/mcp.py`) can
    never drift on which fields a bug row carries.

    ``sort`` is "" (the engine's own order, newest change first) or "severity": stable
    severity order -- `severity_rank`, id ascending as the tiebreak -- with the page
    re-cut from the whole matched set, fetched at the engine's cap in cap-sized pages,
    so the order decides the page, not the page the order. Any other word raises
    `ValueError`: an order the surface does not declare is refused, never silently
    dropped.

    ``severity`` is "" (no severity filter) or one of `BUG_SEVERITIES`: the whole
    matched set narrowed to that severity BEFORE paging and before any ``sort`` order,
    so `total` counts what survived the filter, not what filters on top of an
    already-cut page."""

    data = out.data
    sort = (sort or "").strip().lower()
    severity = (severity or "").strip().lower()
    if sort and data.get("record_kind") != "bug":
        # The same refusal the CLI parser gives every other kind (--sort is a bug-only
        # selector there): MCP declares one schema for the whole ddflow_list tool, so the
        # runtime check is the one place both surfaces can share.
        raise ValueError(
            f"sort takes 'severity' for kind=bug only, not {data.get('record_kind')!r}"
        )
    if data.get("record_kind") != "bug":
        return out
    if sort not in ("", "severity"):
        raise ValueError(f"sort takes 'severity' (default: newest change first), got {sort!r}")
    if severity and severity not in BUG_SEVERITIES:
        raise ValueError(f"severity takes one of {', '.join(BUG_SEVERITIES)}, got {severity!r}")
    _log, _cfg, st = _load(repo)
    if severity or (sort == "severity" and out.exit == 0):
        return _page_from_whole(repo, data, st, severity, sort)
    if out.exit == 0:
        for r in data.get("rows") or []:
            _row_edges(r, st)
    return out


def bug_search(repo: Path, text: str = "") -> O.Outcome:
    """Case-insensitive full-text search of the bug store, the dedupe-before-filing read.

    `ddflow bug list --match` matches only a bug's id or title; an agent deciding whether
    to file a duplicate needs the BODY too, and the scope, globs and tags the bug was
    filed with. `bug search <text>` full-text matches summary + title + scope + globs +
    tags (case-insensitive), so "is there already a bug about this symptom?" is one read
    rather than a guess -- which is how duplicates were filed (B86b90e25b4). Every bug is
    searched, open and closed alike: a FIXED duplicate is as complete an answer as an
    open one, and its record names the regression test that guards it. Read-only; no log
    mutation. Rows come back newest change first (ties by id), each naming the fields
    that held the needle under ``matched``. Nothing matching is a successful empty answer
    (exit 0, `rows` []): for the dedupe-before-filing read the ANSWER is "no duplicate",
    not "nothing to do", so a caller reading the empty list is not told the search did
    not run.

    ``text`` is a required parameter on both surfaces, so an empty one never reaches this
    (the refusal is belt-and-braces for a caller that reaches it directly)."""
    needle = " ".join((text or "").split()).lower()
    if not needle:
        return O.refused("bug.search", "bug search needs some text to match")
    _log, _cfg, st = _load(repo)
    rows = _bug_search_rows(st.bugs.values(), needle)
    rows.sort(key=lambda r: r["id"])
    rows.sort(key=lambda r: r["updated"], reverse=True)  # newest change first, id tiebreak
    return O.ok("bug.search", query=text, rows=rows, total=len(rows))


def _bug_search_matched(b, needle: str) -> list[str]:
    """The fields of ``b`` whose text contains ``needle``, by name (empty when none). The
    five fields `bug search` matches: the body, the title, and what a reporter can cite.
    Each value is whitespace-normalized the same way the needle is, so a text that holds
    the words across a newline or several spaces still matches."""
    fields = (
        ("summary", b.summary),
        ("title", b.title),
        ("scope", b.scope),
        ("globs", " ".join(b.globs)),
        ("tags", " ".join(b.tags)),
    )
    return [name for name, value in fields if needle in " ".join(value.split()).lower()]


def _bug_search_row(b, matched: list[str]) -> dict:
    """One match row: what `bug search` shows per bug, plus the fields that held the needle."""
    return {
        "id": b.id,
        "state": b.resolution or "open",
        "title": b.title or b.summary,
        "summary": b.summary,
        "scope": b.scope,
        "globs": list(b.globs),
        "tags": list(b.tags),
        "matched": matched,
        "updated": b.fixed_at or b.invalid_at or b.found_at,
    }


def _bug_search_rows(bugs, needle: str) -> list[dict]:
    """The match rows of ``bugs`` for ``needle``, in iteration order (the caller sorts)."""
    rows: list[dict] = []
    for b in bugs:
        matched = _bug_search_matched(b, needle)
        if matched:
            rows.append(_bug_search_row(b, matched))
    return rows


def _unmet(fix, st) -> bool:
    """The fix task is blocked: its state says so, or a need is not finished (a need
    that is done or abandoned is met; a missing or removed one still blocks)."""
    if fix.terminal:
        return False
    if fix.state == BLOCKED:
        return True
    return any((d := st.items.get(n)) is None or d.removed or not d.terminal for n in fix.needs)


def bug_status(repo: Path) -> O.Outcome:
    """One answer to 'how many open bugs, and where': the open count, the severity
    spread, and the open bugs that are blocked (their fix task is blocked or still has
    unmet needs), unblocked, or have no fix task yet. Read-only; no log mutation."""
    _log, _cfg, st = _load(repo)
    by_sev: dict[str, int] = {}
    blocked = no_task = total = 0
    for bug in st.bugs.values():
        if not bug.open:
            continue
        total += 1
        sev = (bug.severity or "").strip().lower()
        key = sev if sev in BUG_SEVERITIES else ""
        by_sev[key] = by_sev.get(key, 0) + 1
        fix = st.items.get(bug.fix_task) if bug.fix_task else None
        if fix is None or fix.removed:
            no_task += 1
        elif _unmet(fix, st):
            blocked += 1
    return O.ok(
        "bug.status",
        open=total,
        severity={sev: by_sev.get(sev, 0) for sev in (*BUG_SEVERITIES, "")},
        blocked=blocked,
        unblocked=total - blocked - no_task,
        no_fix_task=no_task,
    )


def _row_edges(row: dict, st) -> None:
    """Attach the knowledge-level bug facets to an engine row in place: severity, the
    fix-task edge and that task's dependency edges. A row the fold knows no bug for
    keeps the fields empty (the two surfaces must see the same keys)."""
    b = st.bugs.get(row.get("id") or "")
    row["severity"] = b.severity if b is not None else ""
    row["fix_task"] = b.fix_task if b is not None else ""
    # An open bug whose repro RAN and did not fail ('no') is unconfirmed until a second
    # sighting or a confirming run (DX-bug-repro-verify): a run that failed, or a second
    # sighting -- so far the filing alone ran clean (or no run was had) -- reads "open"
    # again. Only a demonstrated non-failing 'no' is unconfirmed; a '' (no repro command
    # ran) is no evidence either way and stays "open", the SAME predicate as bug_items.
    if b is not None and b.open and b.reproduced == "no" and b.sightings < SIGHTINGS_THAT_CONFIRM:
        row["state"] = "unconfirmed"
        row["reproduced"] = b.reproduced or ""
    elif b is not None:
        row["reproduced"] = b.reproduced
    else:
        row["reproduced"] = ""
    fix = st.items.get(row["fix_task"]) if row["fix_task"] else None
    row["needs"] = list(fix.needs) if fix is not None else []
