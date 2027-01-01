"""`ddflow task|phase|bug|research list` -- the CLI over `api.viewers.view_list`.

Rendering only: which rows, in what order and under which filters is the engine's
(`services/viewers.py`). This module adds the two things that are CLI policy -- the
`bug list` default of open bugs, and the done/total column of `phase list` -- and keeps
the parser wiring in one place so `cli.py` needs a single `register` call.
"""

from __future__ import annotations

import argparse
import re
import sys
from importlib import import_module
from typing import TYPE_CHECKING, Any

from ...api import surf_reporting as R
from ...api._base import _load
from ...api.viewers import annotate_phase_rows, empty_list, phase_status, view_list
from ...core.cli_words import BUG_SEVERITIES
from ...core.outcome import NOTHING, OK, REFUSED
from ..declared.knowledge import BY_TOOL as KNOWLEDGE_BY_TOOL
from ..registry import Command, Param, add_commands
from ..render import emit_json
from . import cmd_bug_show, cmd_decision, cmd_research_show
from .identify import COMMAND as IDENTIFY
from .viewers_search import COMMAND as SEARCH
from .viewers_search import cmd_search, one_load
from .viewers_sessions import cmd_session_list

if TYPE_CHECKING:
    from ..context import Ctx

_HELP = {
    "state": "only rows in this state",
    "phase": "only rows under this phase id",
    "tag": "only rows carrying this tag",
    "owner": "only rows leased by this agent (not --agent, which is who YOU are)",
    "since": "only rows last changed at or after this ISO date or timestamp",
    "match": "only rows whose id or title contains this text (case-insensitive); use it instead of `| grep`, which sees one page only",
}
_LISTS = {
    "task": "tasks (and sub-tasks), newest change first",
    "phase": "phases with done/ready/total progress",
    "bug": "bugs: the open ones unless --all or --state",
    "research": "research notes with their verdicts",
    "lesson": "lessons, newest first: the live ones unless --all or --state",
}
#: `research` has no subcommands (`research add` is the verb form), so its list lives
#: behind `research list` as the optional verb.
_ALL_HELP = {
    "bug": "include fixed and invalid bugs, and list every row (up to the most a list gives)",
    "lesson": "include superseded lessons, and list every row (up to the most a list gives)",
    "": "list every row, not one page (up to the most a list gives)",
}
_SHARED_FLAGS = ("state", "phase", "tag", "owner", "since", "match")
_PRIORITY_PARAM = Param(
    "priority",
    type="boolean",
    cli_only=True,
    help="include the stored priority column in text output (JSON rows always carry it; no reordering)",
)


#: Phases are few and a page of them hides most (199 phases, 50 shown, the oldest-touched
#: ones off the page), so `phase list` shows every row unless `--limit` says otherwise.
_UNPAGED = frozenset({"phase"})


def _default_limit(kind: str) -> str:
    return f"all rows, up to {R.LIST_MAX_LIMIT}" if kind in _UNPAGED else str(R.LIST_DEFAULT_LIMIT)


def _filter_params(kind: str) -> tuple[Param, ...]:
    """The list flags of ``kind``: the filters its engine takes, the limit, and what only
    bugs and lessons have."""
    # `None` defaults, so `research add --state x` (a list flag on the add form) is
    # detectable and refused instead of silently dropped.
    out = [
        # The engine calls the leaseholder filter `agent`; the CLI cannot, because the
        # global `--agent` (identity) is mirrored onto every subparser under that name.
        Param(flag, default=None, help=_HELP[flag])
        for flag in _SHARED_FLAGS
        if ("agent" if flag == "owner" else flag) in R.list_filters(kind)
    ]
    out.append(
        Param(
            "limit",
            type="integer",
            default=None,
            help=f"most rows to show (default {_default_limit(kind)}; 0 or above {R.LIST_MAX_LIMIT} = the {R.LIST_MAX_LIMIT} a list gives at most)",
        )
    )
    out.append(Param("offset", type="integer", default=None, help="skip this many rows (paging)"))
    # Every kind takes --all so one command line works for any kind; only bugs and lessons
    # narrow by default, so for the others it changes nothing.
    out.append(Param("all", type="boolean", help=_ALL_HELP.get(kind, _ALL_HELP[""])))
    if kind == "task":
        out.append(_PRIORITY_PARAM)
    if kind == "bug":
        out.append(
            Param("item", default=None, help="only bugs filed in or against this queue item id")
        )
        out.append(
            Param(
                "severity",
                default=None,
                choices=BUG_SEVERITIES,
                help="only rows of this severity (one of critical/high/medium/low)",
            )
        )
        out.append(
            Param(
                "sort",
                default=None,
                choices=("severity",),
                help="order the rows by severity (critical first, id as the tiebreak); "
                "default: newest change first",
            )
        )
    if kind == "phase":
        out.append(
            Param(
                "tasks",
                default=None,
                help="one phase id: expand it into its task list instead of the phase list, "
                "each task's dependencies (needs) inline",
            )
        )
    return tuple(out)


#: Terminal control sequences a record's raw text must not replay to a terminal: the ANSI
#: CSI (e.g. an SGR like `\x1b[31m`) and OSC (`\x1b]0;...BEL`) an operator stored in a
#: title, their 8-bit C1 single-byte forms (`\x9b` CSI, `\x9d` OSC), and the bare C0/C1
#: controls (CR drives the cursor back to column 0, LF injects rows). Strip them when a
#: bare text line is rendered (B-B743bfde582).
_CONTROL = re.compile(
    "\x1b\\[[0-9;:?]*[ -/]*[@-~]"  # ANSI CSI, 7-bit (SGR \x1b[31m, ...)
    "|\x1b\\][^\x07\x1b\x9c]*(?:\x07|\x9c)"  # ANSI OSC, 7-bit \x1b]... BEL/ST
    "|\x9b[0-9;:?]*[ -/]*[@-~]"  # ANSI CSI, 8-bit C1 \x9b...
    "|\x9d[^\x07\x9c]*(?:\x07|\x9c)"  # ANSI OSC, 8-bit C1 \x9d...
    "|[\x00-\x1f\x7f-\x9f]"  # a bare C0/C1 control (CR, LF, TAB, the lone ESC, ...)
)


def _line(kind: str, r: dict[str, Any], *, priority: bool = False) -> str:
    parts = [f"  {r['id']:<18} {r['state']:<10}"]
    if kind == "phase":
        parts.append(f" {r['done']}/{r['total']:<4}")
        parts.append(f" ready {r['ready']:<3}")
    if priority:
        parts.append(f" {r['priority']:>8}")
    parts.append(f" {_CONTROL.sub('', r['title'])}")
    if plan := r.get("complexity_estimate"):
        parts.append(f"  [{plan['size']}, ~{plan['lines']} lines]")
    tail = [x for x in (r["owner"] and f"@{r['owner']}", r["updated"][:10]) if x]
    if tail:
        parts.append("  [" + " ".join(tail) + "]")
    if kind == "bug":
        # The facts worth extra marks: the bug's domain facets are the engine's deferred
        # knowledge half (severity, the fix task, that task's dependency edges); the
        # lesson the close recorded, and how many regression tests guard it (the names
        # themselves are one `ddflow show <id>` away).
        marks = []
        if r.get("severity"):
            marks.append(r["severity"])
        if r.get("tags"):
            marks.append(f"tags: {', '.join(r['tags'])}")
        if r.get("lesson"):
            marks.append(f"lesson {r['lesson']}")
        fix = r.get("fix_task") or ""
        if fix:
            marks.append(f"fix {fix}")
        deps = r.get("needs") or []
        if deps:
            marks.append(f"needs: {', '.join(deps)}")
        tests = r.get("regression_tests") or []
        if tests:
            marks.append(f"{len(tests)} test" + ("s" if len(tests) != 1 else ""))
        if marks:
            parts.append("  {" + "; ".join(marks) + "}")
    return "".join(parts)


#: What "not --all" narrows to, per kind: the state that means "still live". The engine
#: has no opinion here -- it is CLI policy, set once, and named so the two callers (the
#: CLI and `view_read`) cannot drift.
_NARROW_TO = {"bug": "open", "lesson": "live"}


def _limit(a, kind: str) -> int:
    """`--limit`, else the most a list gives for `--all` or a kind that is not paged, else
    the page size."""
    if a.limit is not None:
        return a.limit
    if getattr(a, "all", False) or kind in _UNPAGED:
        return R.LIST_MAX_LIMIT
    return R.LIST_DEFAULT_LIMIT


def _query(a, kind: str) -> tuple[dict[str, Any], bool]:
    """The engine's arguments for a parsed `<kind> list`, and whether the default narrowing
    (open bugs, live lessons) was applied because the line gave no state and no --all."""
    state = getattr(a, "state", "") or ""
    defaulted = kind in _NARROW_TO and not state and not getattr(a, "all", False)
    if defaulted:
        state = _NARROW_TO[kind]
    return {
        "state": state,
        "phase": getattr(a, "phase", "") or "",
        "tag": getattr(a, "tag", "") or "",
        "agent": getattr(a, "owner", "") or "",
        "since": getattr(a, "since", "") or "",
        "item": getattr(a, "item", "") or "",
        "match": getattr(a, "match", "") or "",
        "limit": _limit(a, kind),
        "offset": getattr(a, "offset", None) or 0,
    }, defaulted


def _json_body(out) -> dict[str, Any]:
    body = {**out.data, "reason": out.reason} if out.exit != OK else dict(out.data)
    # Echo the filter under the flag's own name: replaying `agent` would be identity.
    if "agent" in body.get("filters", {}):
        body["filters"] = {("owner" if k == "agent" else k): v for k, v in body["filters"].items()}
    return body


def cut_notice(d: dict[str, Any]) -> str:
    """The one-line notice of a cut list: how many of how many, and how to see the rest."""
    more = (
        f"the next page: --limit {d['limit']} --offset {d['next']}"
        if d["next"] is not None
        else "no further page"
    )
    # `--all` only raises the page to the most a list gives: past that, only narrowing helps.
    ways = "narrow with --match TEXT or a filter"
    if d["limit"] < R.LIST_MAX_LIMIT:
        ways += ", or see the rest with --all"
    return f"(PARTIAL LIST: showing {d['shown']} of {d['total']} from {d['offset']}; {ways}, or {more})"


def _warn_cut(out, c: Ctx) -> None:
    """A cut list says so on stderr too when stdout is a pipe: `| grep` swallows the stdout
    notice and a miss would read as 'no such row' (Bd515797884)."""
    if out.data.get("truncated") and not sys.stdout.isatty():
        print(cut_notice(out.data), file=sys.stderr)


def _print_notices(kind: str, out, defaulted: bool) -> None:
    d = out.data
    if d["clamped_from"]:
        print(f"\n(--limit {d['clamped_from']} cut to {d['limit']}, the most a list gives)")
    if d["truncated"]:
        print("\n" + cut_notice(d))
    if defaulted:
        what = "fixed and invalid" if kind == "bug" else "superseded"
        print(f"\n({_NARROW_TO[kind]} {kind}s only; --all includes {what})")


def _print_rows(kind: str, out, defaulted: bool, *, priority: bool = False) -> None:
    for r in out.data["rows"]:
        print(_line(kind, r, priority=priority))
    _print_notices(kind, out, defaulted)


@one_load
def cmd_list(a, c: Ctx) -> int:
    kind = a.list_kind
    if kind == "phase" and getattr(a, "tasks", None):
        return _print_phase_tasks(a, c)
    query, defaulted = _query(a, kind)
    loaded = _load(c.repo, c.requested_agent) if kind == "phase" else None
    out = view_list(c.repo, kind, _loaded=loaded, **query)
    if kind == "bug":
        # The bug's domain facets (severity, its fix task, that task's dependency
        # edges) and the `--sort` order are the engine's deferred knowledge half,
        # attached before the rows are rendered.
        out = import_module("ddflow.api.knowledge.bugs").finish_bug_list(
            c.repo,
            out,
            sort=getattr(a, "sort", None) or "",
            severity=getattr(a, "severity", None) or "",
        )
    if loaded is not None and "rows" in out.data:
        # The rows' own load, as over MCP: counting tasks needs no search index.
        log, cfg, st = loaded
        annotate_phase_rows(st, cfg, out.data["rows"], agent=log.agent_id)
    if c.json:
        emit_json(_json_body(out))
        if out.exit not in (OK, NOTHING):
            print(out.reason, file=sys.stderr)
        _warn_cut(out, c)
        return out.exit
    if out.exit != OK:
        print(out.reason, file=sys.stdout if out.exit == NOTHING else sys.stderr)
        return out.exit
    _print_rows(kind, out, defaulted, priority=getattr(a, "priority", False))
    _warn_cut(out, c)
    return OK


def _print_phase_tasks(a, c: Ctx) -> int:
    """Expand one phase through the existing task view, retaining filters and paging."""
    query, _defaulted = _query(a, "task")
    query["phase"] = a.tasks
    out = view_list(c.repo, "task", **query)
    if c.json:
        emit_json(_json_body(out))
        if out.exit not in (OK, NOTHING):
            print(out.reason, file=sys.stderr)
        _warn_cut(out, c)
        return out.exit
    if out.exit != OK:
        print(out.reason, file=sys.stdout if out.exit == NOTHING else sys.stderr)
        return out.exit
    for row in out.data["rows"]:
        line = f"  {row['id']:<18} {row['state']:<10} {_CONTROL.sub('', row['title'])}"
        if needs := row.get("needs") or []:
            line += f"  needs: {', '.join(needs)}"
        print(line)
    _print_notices("task", out, False)
    _warn_cut(out, c)
    return OK


def cmd_phase_status(a, c: Ctx) -> int:
    out = phase_status(
        c.repo,
        getattr(a, "id", "") or "",
        agent=getattr(c, "requested_agent", "") or "",
        all_phases=bool(getattr(a, "all", False)),
    )
    if c.json:
        emit_json(_json_body(out))
        if out.exit not in (OK, NOTHING):
            print(out.reason, file=sys.stderr)
        return out.exit
    if out.exit != OK:
        print(out.reason, file=sys.stdout if out.exit == NOTHING else sys.stderr)
        return out.exit
    for row in out.data["phases"]:
        line = (
            f"  {row['id']:<18} {row['state']:<10} "
            f"{row['done']}/{row['total']:<4} ready {row['ready']:<3} "
            f"blocked {row['blocked']:<3}  {_CONTROL.sub('', row['name'])}"
        )
        if row.get("next_blocking_dep"):
            line += f"  next {row['next_blocking_dep']}"
        print(line)
    return OK


_EXPANSION_FLAG_EXEMPT = {
    "--tasks": "MCP uses the existing task view: action=list, kind=task, phase=P; no new list schema property"
}

#: `<kind> list` for the kinds whose group another module declares: the CLI half of `ddflow_list`.
#: `bug show`: `show`, for a bug. Over MCP the same reader is ddflow_show, which takes a bug id.
BUG_SHOW = Command(
    path=("bug", "show"),
    summary="read one bug: its text, where it was found, its fix task and its closure",
    params=(Param("id", positional=True, help="bug id"),),
    handler=cmd_bug_show,
    reason="over MCP the same reader is ddflow_show, which takes a bug id: a second tool for "
    "the same read would cost every agent's tools/list bytes",
)


PHASE_STATUS = Command(
    path=("phase", "status"),
    summary="one phase's name, state, done/ready/total, blocked count and next blocking dependency",
    params=(
        Param(
            "id",
            positional=True,
            nargs="?",
            default=None,
            help="phase id (or --all for every phase)",
        ),
        Param(
            "all", type="boolean", default=False, help="every phase (give id or --all, not both)"
        ),
    ),
    handler=cmd_phase_status,
    reason="over MCP the same reader is ddflow_view action=phase_status, not an always-listed tool",
)


COMMANDS = (
    *(
        Command(
            path=(kind, "list"),
            summary=f"list {_LISTS[kind]}",
            params=_filter_params(kind),
            handler=cmd_list,
            defaults={"list_kind": kind},
            via=("ddflow_list", kind),
            flag_exempt=_EXPANSION_FLAG_EXEMPT,
        )
        for kind in ("task", "phase", "bug", "lesson")
    ),
    BUG_SHOW,
    PHASE_STATUS,
)


_DECISION_LIST = KNOWLEDGE_BY_TOOL["ddflow_decision_list"]

#: `list` kinds whose CLI form is a verb of its own, not a `list` filter set: the word is
#: answered by that verb's existing owner rather than duplicating its filters or result shape.
_OTHER_VIEWERS = (_DECISION_LIST.path[0], "session", "search")


#: The `list` flags each such verb takes (the rest of `list`'s flags are refused, not dropped).
_OTHER_OWN = {
    _DECISION_LIST.path[0]: {p.name for p in _DECISION_LIST.params},
    "session": {"state", "owner", "since", "limit"},
    "search": {"query", "state", "phase", "owner", "since", "limit"},
}


def _refuse(a, c: Ctx, reason: str) -> int:
    if c.json and a.kind != _DECISION_LIST.path[0]:
        emit_json({**empty_list(a.kind), "reason": reason})
    print(reason, file=sys.stderr)
    return REFUSED


def _other_viewer(a, c: Ctx) -> int:
    """Route a generic list kind to the verb that already owns its read contract."""
    stray = []
    for p in (*_union_params(), Param("query")):
        value = getattr(a, p.name, None)
        if p.name not in _OTHER_OWN[a.kind] and value is not None and value is not False:
            stray.append(f"--{p.name}")
    if stray:
        return _refuse(
            a, c, f"{a.kind} has no {', '.join(stray)} (`list {a.kind}` does not take it)"
        )
    if a.kind == _DECISION_LIST.path[0]:
        a.decision_cmd = _DECISION_LIST.path[1]
        return cmd_decision(a, c)
    if a.kind == "search":
        if not a.query:
            return _refuse(a, c, "`list search` needs `--query TEXT` (or use `ddflow search TEXT`)")
        ns = argparse.Namespace(**vars(a))
        ns.exact = ns.regex = False
        ns.kind = ns.source = ""
        for name in ("state", "phase", "owner", "since"):
            setattr(ns, name, getattr(a, name, None) or "")
        ns.limit = R.SEARCH_DEFAULT_LIMIT if a.limit is None else a.limit
        return cmd_search(ns, c)
    for name, default in (("state", ""), ("owner", ""), ("since", ""), ("limit", None)):
        if getattr(a, name, None) is None:
            setattr(a, name, default if default is not None else R.SESSION_DEFAULT_LIMIT)
    return cmd_session_list(a, c)


def cmd_list_any(a, c: Ctx) -> int:
    """`ddflow list <kind>`: the same reader as `<kind> list`, the kind given as a word."""
    if a.kind in _OTHER_VIEWERS:
        return _other_viewer(a, c)
    if getattr(a, "query", None) is not None:
        return _refuse(a, c, f"{a.kind} has no --query (only `list search` takes it)")
    a.list_kind = a.kind
    own = {p.name for p in _filter_params(a.kind)}
    stray = [
        f"--{p.name}"
        for p in _union_params()
        if p.name not in own and getattr(a, p.name, None) not in (None, False, "")
    ]
    if stray:
        reason = f"{a.kind} has no {', '.join(stray)} (`{a.kind} list` does not take it)"
        if c.json:
            emit_json({**empty_list(a.kind, _query(a, a.kind)[0]["limit"]), "reason": reason})
        print(reason, file=sys.stderr)
        return REFUSED
    return cmd_list(a, c)


def _union_params() -> tuple[Param, ...]:
    """`list`'s flags: each `<kind> list` flag once (a flag the kind lacks is refused by the
    engine, as over MCP)."""
    seen: dict[str, Param] = {}
    for kind in _LISTS:
        for p in _filter_params(kind):
            seen.setdefault(p.name, p)
    return tuple(seen.values())


#: `ddflow list <kind>`: the CLI half of `ddflow_list` for the record kinds.
LIST_COMMAND = Command(
    path=("list",),
    summary="list tasks, phases, bugs, research notes, decisions, lessons or sessions (what `<kind> list` shows); `search --query TEXT` is `ddflow search`",
    params=(
        Param(
            "kind",
            positional=True,
            choices=(*_LISTS, *_OTHER_VIEWERS),
            help="what to list",
            default="task",
            nargs="?",
        ),
        Param("query", default=None, help="the text to look for (kind search)"),
        *_union_params(),
    ),
    handler=cmd_list_any,
    via=("ddflow_list", "task"),
    flag_exempt=_EXPANSION_FLAG_EXEMPT,
    epilog=(
        "For kind=decision: --all includes superseded decisions; "
        "--since keeps only decisions recorded at or after an ISO date; "
        "--limit returns the newest N decisions (default 25; 0 = all)."
    ),
)


def register(s) -> None:
    """Add `list` to the task, phase, bug, lesson and research parsers already on `s`, and
    the sibling `search` viewer (registered here so `cli.py`, a hot file, needs no change)."""
    add_commands(s, [SEARCH, IDENTIFY, LIST_COMMAND, *COMMANDS])
    rs = s.choices["research"]
    verb = next(x for x in rs._actions if x.dest == "verb")
    verb.choices = ["add", "list", "show"]
    verb.help = (
        "optional: `research add` = `research`; `research list` lists the notes; "
        "`research show <id>` reads one"
    )
    # `research show <id>` reads ONE note, so its id is a positional, like `bug show`.
    rs.add_argument(
        "research_id",
        nargs="?",
        default=None,
        metavar="ID",
        help="with `research show`: the note's id",
    )
    for param in _filter_params("research"):
        param.add_to(rs)
    # `list` needs neither field, so argparse cannot require them for the verb-less form.
    required = [x for x in rs._actions if x.required and x.option_strings]
    for x in required:
        x.required = False
        x.default = None  # so "not given" is None, and an empty value still counts as given
    add_fn = rs.get_default("fn")

    def research(a, c: Ctx) -> int:
        if a.verb == "list":
            if a.research_id is not None:
                rs.error("a positional id goes to `research show <id>`")
            a.list_kind = "research"
            return cmd_list(a, c)
        if a.verb == "show":
            if a.research_id is not None:
                if a.id:
                    rs.error("give the id either positionally or via --id, not both")
                a.id = a.research_id
            if not a.id:
                rs.error("`research show <id>` needs the note's id")
            return cmd_research_show(a, c)
        if a.research_id is not None:
            rs.error("a positional id goes to `research show <id>`; `research add` takes --id")
        stray = [
            f"--{f}" for f in (*_SHARED_FLAGS, "limit", "offset") if getattr(a, f, None) is not None
        ]
        if getattr(a, "all", False):
            stray.append("--all")
        if stray:
            rs.error(f"{', '.join(stray)} apply to `research list`, not to recording a finding")
        for x in required:
            if getattr(a, x.dest) is None:
                rs.error(f"the following arguments are required: {x.option_strings[0]}")
        return add_fn(a, c)

    rs.set_defaults(fn=research)
