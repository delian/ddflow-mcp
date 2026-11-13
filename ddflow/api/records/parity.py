"""The record parity audit (rule r-record-parity): every record kind against every capability.

One engine, the `RecordKind` descriptor, is meant to give every kind the same capabilities, so
that a capability added once exists everywhere. This module measures how far that is true:

- a declared kind (`api.records.KINDS`) is read from its descriptor and from the generic
  `record` surface that serves it;
- a kind that is not declared yet (`LEGACY`: tasks, bugs, decisions ... and the stored
  definition kinds) is read from the commands, MCP actions, search kinds and recall sources
  that exist for it today, so the matrix cannot drift from the code.

`EXEMPT` is the shared exemption list: a gap is allowed only with a reason that names the task
that closes it. It is a ratchet: an exemption for a capability that now exists, or for a kind
that no longer lacks it, is itself a failure, so the list only shrinks. The test is
`tests/test_record_parity.py`; the matrix and its reading are in
`docs/ddflow/research/record-parity.md`.
"""

from __future__ import annotations

import argparse
import functools
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from ...core import defs as D
from . import KINDS, VERBS

#: The capabilities, in the order the matrix lists them.
CAPABILITIES = (
    "create",
    "edit",
    "append",
    "filter",
    "revise",
    "supersede",
    "correct",
    "merge",
    "split",
    "delete",
    "restore",
    "history",
    "search",
    "recall",
    "export",
    "change_feed",
    "context",
    "mcp",
    "agent_permission",
)

#: Capabilities another lane is delivering: reported, never failed, in either state, so that
#: the lane that merges it does not have to touch this list (`ddflow correct`, REC-correct-surface).
PENDING = {
    "correct": "REC-correct-surface",
    "agent_permission": "REC-correct-surface",
}

#: Capability -> the descriptor verb that provides it, for a declared kind.
_VERB = {
    "create": "add",
    "edit": "edit",
    "append": "append",
    "revise": "revise",
    "supersede": "supersede",
    "merge": "merge",
    "split": "split",
    "delete": "remove",
    "restore": "restore",
    "history": "history",
}

#: What each legacy kind has today, as probes. ``cli``: capability -> a command path (and an
#: option that must exist on it); ``mcp``: the (family tool, action) of its MCP group; ``search``
#: and ``recall``: the search kind name and recall source table, if any.


@dataclass(frozen=True)
class Legacy:
    """A record kind that is not a `RecordKind` yet, and the surface it has instead."""

    name: str
    cli: dict[str, tuple[tuple[str, ...], str]]
    mcp: tuple[str, str] | None = None
    search: str | None = None
    recall: str | None = None


def _c(*path: str, opt: str = "") -> tuple[tuple[str, ...], str]:
    return (path, opt)


_ITEM = {
    "edit": _c("update"),
    "append": _c("update", opt="--append-body"),
    "revise": _c("update"),
    "delete": _c("remove"),
    "filter": _c("list", opt="--state"),
}

LEGACY: tuple[Legacy, ...] = (
    Legacy(
        "task",
        {**_ITEM, "create": _c("task", "add"), "merge": _c("task", "fold"), "split": _c("split")},
        ("ddflow_task", "add"),
        "task",
        "items",
    ),
    Legacy(
        "phase",
        {**_ITEM, "create": _c("phase", "add")},
        ("ddflow_task", "phase_add"),
        "phase",
        "items",
    ),
    Legacy(
        "bug",
        {
            "create": _c("bug", "found"),
            "revise": _c("bug", "fixed"),
            "delete": _c("bug", "invalid"),
            "restore": _c("bug", "reopen"),
            "merge": _c("bug", "duplicate"),
            "filter": _c("bug", "list"),
        },
        ("ddflow_bug", "found"),
        "bug",
        "bugs",
    ),
    Legacy(
        "decision",
        {
            "create": _c("decision", "add"),
            "supersede": _c("decision", "supersede"),
            "filter": _c("decision", "list"),
        },
        ("ddflow_decision", "add"),
        "decision",
        "decisions",
    ),
    Legacy(
        "lesson",
        {"create": _c("lesson", "add"), "filter": _c("lesson", "list")},
        ("ddflow_memory", "lesson_add"),
        "lesson",
        "lessons",
    ),
    Legacy(
        "memory",
        {
            "create": _c("memory", "add"),
            "delete": _c("memory", "forget"),
            "filter": _c("memory", "list"),
        },
        ("ddflow_memory", "add"),
        None,
        "memories",
    ),
    Legacy(
        "research",
        {"create": _c("research"), "filter": _c("research", "list")},
        ("ddflow_task", "research_add"),
        "research",
        "research",
    ),
    Legacy(
        "session",
        {"create": _c("session", "note"), "filter": _c("session", "list")},
        ("ddflow_session", "note"),
        "session",
        "prompts",
    ),
    Legacy("gate", {"filter": _c("gate", "list")}, ("ddflow_gate", "list")),
    Legacy(
        "job",
        {"create": _c("job", "add"), "delete": _c("job", "end"), "filter": _c("job", "list")},
        ("ddflow_job", "add"),
        "job",
    ),
    Legacy("template", {"filter": _c("prompts", "list")}),
    Legacy("lens", {}),
    Legacy("role", {}),
    Legacy("pack", {}),
)

#: Gaps allowed, each with the task that closes it. Key: (scope, capability) where scope is
#: ``@engine`` (every declared kind), a declared kind's name, ``@legacy:<name>`` (all of a legacy
#: kind's gaps: its task declares it as a RecordKind and its row goes) or ``@defs`` (the stored
#: definition kinds nobody declared yet). ``*`` as capability: all of the scope's gaps.
EXEMPT: dict[tuple[str, str], str] = {
    **{
        ("@engine", cap): "RP-gap-surface-lifecycle-verbs: the API has the verb, the generic "
        "record surface does not offer it"
        for cap in ("merge", "split", "supersede", "restore")
    },
    ("@engine", "append"): "RP-gap-append-verb: no append verb exists in the engine",
    ("@engine", "export"): "B-rc-rag-export: no kind declares an ExportSpec yet",
    ("@engine", "change_feed"): "B-rc-changes: no kind declares a FeedSpec yet",
    ("@engine", "context"): "B-rc-context: no kind declares where it applies yet",
    (
        "proposal",
        "history",
    ): "RP-gap-proposal-history: the proposal descriptor does not list the verb",
    ("rule", "*"): "B-rules-onto-record-surface: rules keep their own CLI and MCP tool until "
    "they move onto the record surface",
    **{
        (f"@legacy:{row.name}", "*"): f"RP-engine-{row.name}: not a RecordKind yet"
        for row in LEGACY
    },
    ("@defs", "*"): "RP-engine-defkinds: stored definition kinds without a descriptor",
}


# -- reading the code ----------------------------------------------------------------------


@functools.cache
def _parser() -> argparse.ArgumentParser:
    from ...surfaces import cli

    return cli.build_parser()


def _walk(parser: argparse.ArgumentParser, path: tuple[str, ...]) -> argparse.ArgumentParser | None:
    for word in path:
        subs = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
        nxt = subs[0].choices.get(word) if subs else None
        if nxt is None:
            return None
        parser = nxt
    return parser


def has_command(path: tuple[str, ...], opt: str = "") -> bool:
    """Whether the CLI has ``path`` (and, if given, that option on it)."""
    sub = _walk(_parser(), path)
    if sub is None:
        return False
    return not opt or any(opt in a.option_strings for a in sub._actions)


def _surface_verbs() -> tuple[str, ...]:
    from ...surfaces.declared import recordkinds

    return tuple(recordkinds.VERBS)


def _mcp_action(family: str, action: str) -> bool:
    from ...surfaces.tools import families

    fam = families.FAMILIES.get(family)
    return fam is not None and action in fam.members


def _search_kinds() -> set[str]:
    from ...services import search

    return set(search.kind_names())


def _recall_tables() -> set[str]:
    from ...infra.store import _search

    return {t for t, _label, _hint in _search.recall_sources()}


# -- the matrix ----------------------------------------------------------------------------


def declared_row(name: str) -> dict[str, bool | str]:
    """What a declared kind has: True, False, or a descriptor-declared reason (a declined verb)."""
    kind = KINDS[name]
    surface = set(VERBS) if kind.surfaced else set(_surface_verbs())
    row: dict[str, bool | str] = {}
    for cap, verb in _VERB.items():
        if verb in kind.declined:
            row[cap] = f"declined: {kind.declined[verb]}"
        else:
            row[cap] = verb in kind.verbs and verb in surface
    row["filter"] = bool(kind.filters)
    row["search"] = kind.search and "search" in kind.verbs
    row["recall"] = kind.recall and kind.stored_kind
    row["export"] = kind.export is not None
    row["change_feed"] = kind.feed is not None
    row["context"] = bool(kind.applies)
    row["mcp"] = kind.surfaced or _has_tool("ddflow_record")
    row["correct"] = has_command(("correct",))
    row["agent_permission"] = row["correct"]
    return row


def _has_tool(name: str) -> bool:
    from ...surfaces.tools import TOOLS

    return name in TOOLS


def legacy_row(row: Legacy) -> dict[str, bool | str]:
    out: dict[str, bool | str] = {
        cap: cap in row.cli and has_command(*row.cli[cap]) for cap in CAPABILITIES
    }
    out["search"] = row.search is not None and row.search in _search_kinds()
    out["recall"] = row.recall is not None and row.recall in _recall_tables()
    out["mcp"] = row.mcp is not None and _mcp_action(*row.mcp)
    for cap in ("export", "change_feed", "context", "correct"):
        out[cap] = False
    out["correct"] = has_command(("correct",))
    out["agent_permission"] = out["correct"]
    return out


def undeclared_def_kinds() -> list[str]:
    """Stored definition kinds that have no descriptor and no legacy row."""
    named = {r.name for r in LEGACY} | set(KINDS)
    return [k for k in D.DEF_KINDS if k not in named]


def legacy_def_row(name: str) -> dict[str, bool | str]:
    out: dict[str, bool | str] = dict.fromkeys(CAPABILITIES, False)
    out["search"] = name in _search_kinds()
    out["correct"] = has_command(("correct",))
    out["agent_permission"] = out["correct"]
    return out


def matrix() -> dict[str, dict[str, bool | str]]:
    """Every record kind against every capability, keyed by kind name."""
    out: dict[str, dict[str, bool | str]] = {n: declared_row(n) for n in KINDS}
    for row in LEGACY:
        if row.name not in KINDS:  # a declared kind is read from its descriptor
            out[row.name] = legacy_row(row)
    for name in undeclared_def_kinds():
        out[name] = legacy_def_row(name)
    return out


def scopes(name: str) -> tuple[str, ...]:
    """The exemption scopes that can cover ``name``."""
    if name in KINDS:
        return ("@engine", name)
    if name in {r.name for r in LEGACY}:
        return (f"@legacy:{name}",)
    if name in undeclared_def_kinds():
        return ("@defs",)
    return ()


def _exemption(name: str, cap: str) -> str:
    for scope in scopes(name):
        for key in ((scope, cap), (scope, "*")):
            if key in EXEMPT:
                return EXEMPT[key]
    return ""


def audit(rows: dict[str, dict[str, bool | str]] | None = None) -> list[str]:
    """The problems, each one line: a gap with no exemption, an exemption with no reason or
    no task named, a stale one (the capability is there), and a legacy row that was declared."""
    rows = rows if rows is not None else matrix()
    problems: list[str] = []
    for key, why in EXEMPT.items():
        if not re.match(r"^[A-Za-z][\w.]*-[\w.-]+:\s*\S", str(why)):
            problems.append(f"exemption {key} has no reason that names a task")
    for name, row in rows.items():
        for cap in CAPABILITIES:
            have = row.get(cap)
            if cap in PENDING:
                continue
            if isinstance(have, str):  # a descriptor-declared reason
                continue
            reason = _exemption(name, cap)
            if not have and not reason:
                problems.append(f"{name}: lacks {cap} and no exemption names the task")
            if have and reason and _exact(name, cap):
                problems.append(f"{name}: has {cap}, delete its exemption ({reason.split(':')[0]})")
    problems += _stale(rows)
    return problems


def _exact(name: str, cap: str) -> bool:
    """Whether an exemption names exactly this capability for this kind alone (a kind-scoped
    one; ``@engine`` is checked across all declared kinds by `_stale`, and a blanket ``*``
    exemption of a kind by the same)."""
    return any((scope, cap) in EXEMPT for scope in scopes(name) if scope != "@engine")


def _engine_done(rows: dict[str, dict[str, bool | str]], cap: str) -> bool:
    """Whether every declared kind that does not decline ``cap`` has it (a kind that declines
    the verb with a reason is not waiting for the engine), and every declared kind is in rows."""
    if not all(n in rows for n in KINDS):
        return False
    open_ = [rows[n][cap] for n in KINDS if not isinstance(rows[n].get(cap), str)]
    return bool(open_) and all(v is True for v in open_)


def _stale_scope(scope: str, cap: str, rows: dict[str, dict[str, bool | str]]) -> str:
    """The problem with one exemption key, or "" (the scope is a special one: ``@...``)."""
    legacy = {r.name for r in LEGACY}
    if scope.startswith("@legacy:"):
        gone = scope.split(":", 1)[1] not in legacy
        return f"exemption {scope} names a legacy row that is gone" if gone else ""
    if scope == "@engine":
        done = cap != "*" and _engine_done(rows, cap)
        return f"@engine exempts {cap}, which every declared kind now has" if done else ""
    if scope == "@defs" and not undeclared_def_kinds():
        return "@defs exempts nothing: every definition kind is declared"
    return ""


def _stale_kind(scope: str, cap: str, rows: dict[str, dict[str, bool | str]]) -> str:
    """The problem with an exemption scoped to one declared or stored kind, or ""."""
    if scope.startswith("@"):
        return ""
    known = set(KINDS) | {r.name for r in LEGACY} | set(undeclared_def_kinds())
    if scope not in known:
        return f"exemption {(scope, cap)} names a kind that is gone"
    if scope in KINDS and cap == "*" and _complete(rows.get(scope, {})):
        return f"{scope} lacks nothing now: delete its blanket exemption"
    return ""


def _stale(rows: dict[str, dict[str, bool | str]]) -> list[str]:
    found = [
        problem
        for scope, cap in EXEMPT
        for problem in (_stale_scope(scope, cap, rows), _stale_kind(scope, cap, rows))
        if problem
    ]
    found += [
        f"{r.name} is a declared RecordKind now: delete its LEGACY row"
        for r in LEGACY
        if r.name in KINDS
    ]
    return found


def _complete(row: dict[str, bool | str]) -> bool:
    return all(bool(row.get(c)) for c in CAPABILITIES if c not in PENDING)


def render(rows: dict[str, dict[str, bool | str]] | None = None) -> str:
    """The matrix as a markdown table (the research note's table is this output)."""
    rows = rows if rows is not None else matrix()
    head = "| kind | " + " | ".join(CAPABILITIES) + " |"
    lines = [head, "|" + "---|" * (len(CAPABILITIES) + 1)]
    for name, row in rows.items():
        cells = [
            "pending"
            if cap in PENDING and not row[cap]
            else "declined"
            if isinstance(row[cap], str)
            else "yes"
            if row[cap]
            else "-"
            for cap in CAPABILITIES
        ]
        lines.append(f"| {name} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def _unused(_: Iterable[Any], __: Callable[..., Any]) -> None:  # pragma: no cover
    """Keep the typing imports honest for tools that read the module's public names."""
