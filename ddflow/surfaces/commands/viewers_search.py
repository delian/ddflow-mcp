"""`ddflow search "<text>"` -- one search across everything the project records.

Rendering only: what matches, in what order, and the redaction of every snippet belong
to `services/search.py`. The parser and handler live here so `cli.py` needs a single
`register` call.
"""

from __future__ import annotations

import functools
import sys
from collections.abc import Callable
from typing import TYPE_CHECKING

from ...api import surf_reporting as R
from ...api._base import load_scope, read_memo
from ...api.viewers import view_read
from ...core.outcome import NOTHING, OK, REFUSED
from ..registry import Command, Param
from ..render import emit_json, id_cell

if TYPE_CHECKING:
    from ..context import Ctx


def one_load(handler: Callable[..., int]) -> Callable[..., int]:
    """``handler`` with one read and one fold of the log for all its readers: the scope
    `cliexec.run` opens for a declared command, which a viewer's own handler never reaches
    (PP-list-in-load-scope)."""

    @functools.wraps(handler)
    def scoped(a, c: Ctx) -> int:
        with read_memo(), load_scope():
            return handler(a, c)

    return scoped


def view_head(c: Ctx, out) -> int | None:
    """What `search` and `session list` do first with a `view_read` answer: a refusal is
    its reason on stderr (and, under --json, in the body, which keeps the list envelope with
    no rows), and --json is the body whole with the answer's own exit.
    None when the human rendering goes on."""
    if out.exit == REFUSED:
        if c.json:
            emit_json({"rows": [], "total": 0, **out.data, "reason": out.reason})
        print(out.reason, file=sys.stderr)
        return REFUSED
    if c.json:
        emit_json(out.data)
        return out.exit  # ok with rows, nothing without
    return None


@one_load
def cmd_search(a, c: Ctx) -> int:
    mode = "exact" if a.exact else "regex" if a.regex else "ranked"
    out = view_read(
        c.repo,
        "search",
        query=a.query,
        mode=mode,
        sources=a.kind,
        source=a.source,
        state=a.state,
        phase=a.phase,
        owner=a.owner,
        since=a.since,
        limit=a.limit,
    )
    if (done := view_head(c, out)) is not None:
        return done
    d = out.data
    if not d["rows"]:
        which = f" under {d['filters']}" if d["filters"] else ""
        what = "No matches" if not d["note"] else "No matches yet"
        print(f"{what} for {d['query']!r} ({d['mode']}){which}; searched {d['searched']} records.")
        if d["note"]:
            print(d["note"])
        return NOTHING
    for r in d["rows"]:
        print(
            f"  {r['kind']:<9} {id_cell(r['id'], cut=r['kind'] == 'log')} {r['state']:<12.12s} {r['date'][:10]:<10}  "
            f"{r['snippet']}"
        )
    if d["truncated"]:
        print(
            f"\n(showing {len(d['rows'])} of {d['total']}; raise --limit, at most {R.SEARCH_MAX_LIMIT})"
        )
    if d["note"]:
        print(f"\n({d['note']})")
    return OK


#: `ddflow search`: the CLI half of `ddflow_list` for `search`.
COMMAND = Command(
    path=("search",),
    summary="search tasks, phases, bugs, research, decisions, lessons, sessions, prompts, "
    "rules, skills, agents, jobs, schedules and the log (exit 2 = no match)",
    params=(
        Param("query", positional=True, help="the text to look for"),
        Param(
            "exact",
            type="boolean",
            help="case-insensitive substring, not ranked",
            exclusive="mode",
        ),
        Param(
            "regex",
            type="boolean",
            help="a regular expression (unsafe ones are refused)",
            exclusive="mode",
        ),
        Param(
            "kind",
            default="",
            help=f"comma-separated kinds of row to search (default all): {', '.join(R.SEARCH_KINDS)}",
        ),
        Param(
            "source",
            default="",
            help=f"comma-separated sources to search (default all): {', '.join(R.search_source_names())}",
        ),
        Param("state", default="", help="only hits in this state"),
        Param("phase", default="", help="only hits under this phase id"),
        Param(
            "owner",
            default="",
            help="only hits by this agent (lease holder, session or event agent); "
            "not --agent, which is who YOU are",
        ),
        Param("since", default="", help="only hits dated at or after this ISO date"),
        Param("limit", type="integer", default=R.SEARCH_DEFAULT_LIMIT, help="most hits to show"),
    ),
    handler=cmd_search,
    via=("ddflow_list", "search"),
)
