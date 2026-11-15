"""One record surface, the generated half: the CLI verbs and the MCP tool of a `RecordKind`.

`api.records` answers its verbs (seven, then the five of `api.record_lifecycle`) for any family of records. This module turns a
`RecordKind` into the commands that offer them (D-unify 4, B-uni-record-surface), so a
family declares its fields once and gets, with nothing hand-written on either surface:

* ``ddflow <name> list|show|add|edit|remove|search|revise|history|supersede|merge|split|restore`` -- one `Command` per verb
  the kind offers, each carrying only the parameters its verb takes;
* one MCP tool, ``ddflow_<name>``, with a ``verb`` argument -- the budget for ~8 more
  tools does not exist (`tests/test_mcp_tool_budget.py`), and the per-verb CLI commands
  declare ``via=(tool, verb)`` so the parity test sees them served;
* the same dispatch behind both (`dispatch`): the CLI handler builds the arguments from
  the parsed line, the tool receives them as they came, and both reach `api.records`.

The kind's fields become parameters of the same name (an array repeats; a boolean is
``--flag/--no-flag``). The duplicate-check answer is the one every add takes: the flags
``--new --extends ID --duplicate-of ID --related ID --check`` (`dedupe_flags`), and on the
tool ``relation`` and ``check_only``. A narrowing is ``--where field=value``, repeatable.

Nothing here is registered with the CLI or the tool table: a family wires its kind in
when it moves onto this (B-rules-cli, B-quota-surfaces ...), so no tool is added and no
byte of ``tools/list`` or ``--help`` changes by this module.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from collections.abc import Callable, Mapping
from typing import Any

from ..api import _dedupe as DD
from ..api import record_lifecycle as LC
from ..api import records as R
from ..core import outcome as O
from . import dedupe_flags
from .context import Ctx
from .declared.answer import ANSWER_CLI_PARAMS
from .registry import AS_AGENT, Alias, Command, Param, add_commands
from .render import emit_json

#: The control arguments a verb takes beside a kind's fields (one list, for the generated
#: commands and for the generic `record` tool).
CONTROL_ARGS = (
    "id",
    "query",
    "mode",
    "where",
    "all",
    "limit",
    "reason",
    "unset",
    "relation",
    "check_only",
)
#: Parameter names the surface itself uses; a field may not take one.
RESERVED = frozenset(
    {
        "verb",
        *CONTROL_ARGS,
        "new",
        "extends",
        "duplicate_of",
        "related",
        "check",
        "diff",
        "ids",
        "into",
        "take",
        "part",
        "from_file",
        "superseded_by",
        "merged_text",
        "allow_weaken",
        "to_version",
        AS_AGENT,
    }
)
#: The answer flags on the CLI's add, and the same two ideas on the tool.
_ANSWER_CLI = ("new", "extends", "duplicate_of", "related", "merge_into", "check")
_ANSWER_TOOL = ("relation", "check_only")
#: What each verb takes beyond the kind's fields.
_TAKES: dict[str, tuple[str, ...]] = {
    "list": ("where", "all", "limit"),
    "show": ("id",),
    "add": ("id", *_ANSWER_TOOL),
    "edit": ("id", "unset"),
    "remove": ("id", "reason"),
    "search": ("query", "mode", "where", "all", "limit"),
    "revise": ("id", "reason"),
    "history": ("id", "diff", "limit"),
    "supersede": ("id", "superseded_by", "reason"),
    "merge": ("ids", "into", "reason", "merged_text", "take", "allow_weaken"),
    "split": ("id", "part", "from_file", "reason"),
    "restore": ("id", "to_version", "reason"),
    "ack": ("id",),
}
#: Verbs that carry the kind's fields.
_WITH_FIELDS = frozenset({"add", "edit", "revise"})
_DONE = {
    "add": "added",
    "edit": "edited",
    "remove": "removed",
    "revise": "revised",
    "supersede": "superseded",
    "merge": "merged into",
    "split": "split",
    "restore": "restored",
    "ack": "acknowledged",
}
_HELP = {
    "list": "List the {n} records, narrowed by --where field=value.",
    "show": "Show one {n} whole, with its history.",
    "add": "File a new {n}; checked for duplicates like every add.",
    "edit": "Change some fields of a {n}; the rest are kept.",
    "remove": "Retire a {n}: kept with its history, no longer in force. Needs a reason.",
    "search": "Search the {n} records by their text: ranked, exact or regex.",
    "revise": "Replace a {n} whole, with a reason; a retired one comes back.",
    "history": "The whole chain of a {n}: who, when, why, session; --diff shows before and after.",
    "supersede": "Replace a {n} by another; both stay and each names the other.",
    "merge": "Fold {n}s into one: lists unioned, one unit, sources point at the target.",
    "split": "Replace a {n} by two or more parts, in one unit; the original is retired.",
    "restore": "Bring back a retired, superseded or merged {n} as an earlier version.",
    "ack": "The operator acknowledges an agent's weakening of a {n}.",
}


# -- parameters ------------------------------------------------------------------------


def _field_param(spec: R.FieldSpec, *, required: bool) -> Param:
    """A field as a parameter. Required only where the verb needs it (an edit names the
    fields it changes); ``None`` on the CLI means not given."""
    kw: dict[str, Any] = {"type": spec.type, "help": spec.help, "choices": spec.choices}
    if spec.type == "array":
        kw["repeat"] = True
    if spec.type == "boolean":
        kw["action"] = argparse.BooleanOptionalAction
    return Param(spec.name, required=required, **kw)


def _common(name: str, kind: R.RecordKind) -> Param:
    """The surface's own parameters, by name."""
    word = kind.name
    return {
        "id": Param("id", help=f"The {word}'s id.", positional=True),
        "query": Param("query", help="What to look for.", positional=True),
        "mode": Param(
            "mode",
            help="ranked (default) | exact | regex.",
            choices=R.MODES,
            schema_enum=True,
        ),
        "where": Param(
            "where", type="array", help="Narrow by field=value; repeatable.", repeat=True
        ),
        "all": Param("all", type="boolean", help="Include retired records."),
        "limit": Param(
            "limit",
            type="integer",
            help=f"Rows shown (default {R.DEFAULT_LIMIT}; 0 = the most); history: the newest N.",
        ),
        "reason": Param("reason", help="Why; kept in the history.", required=True),
        "unset": Param("unset", type="array", help="Fields to remove.", repeat=True),
        "diff": Param("diff", type="boolean", help="Show each field's before and after."),
        "ids": Param(
            "ids",
            type="array",
            help="Records to merge.",
            positional=True,
            nargs="*",
        ),
        "into": Param("into", help="Target; it stays.", required=True),
        "take": Param(
            "take",
            type="array",
            repeat=True,
            help="Keep field=id's scalar.",
        ),
        "merged_text": Param("merged_text", flag="--text", help="Merged text."),
        "allow_weaken": Param("allow_weaken", type="boolean", help="Allow a weaker target."),
        "superseded_by": Param(
            "superseded_by", flag="--by", required=True, help="The replacing record."
        ),
        "part": Param(
            "part",
            type="array",
            repeat=True,
            help="newid:field=value[,..] (a|b: array); repeat.",
        ),
        "from_file": Param("from_file", help="TOML file of [[part]] tables."),
        "to_version": Param(
            "to_version",
            flag="--to",
            help="Version number, or lamport:N.",
        ),
        "relation": Param(
            "relation",
            help="Answer to a 'possible duplicate' refusal: new | extends:ID | duplicate_of:ID | "
            "related:ID. Omit at first.",
            mcp_only=True,
        ),
        "check_only": Param(
            "check_only",
            type="boolean",
            help="Dry run: write nothing, return the candidates.",
            mcp_only=True,
        ),
    }[name]


def _answer_params() -> tuple[Param, ...]:
    """The CLI's duplicate-check flags: `dedupe_flags.add_flags` spelled as parameters, with
    its help text (`tests/test_record_surface.py` compares the two, so they cannot drift). Not
    exclusive on the parser: `_handler` refuses two with a message that names them."""
    return tuple(dataclasses.replace(p, exclusive=None) for p in ANSWER_CLI_PARAMS)


def _verb_params(kind: R.RecordKind, verb: str) -> tuple[Param, ...]:
    own = tuple(_common(n, kind) for n in _TAKES[verb] if n not in _ANSWER_TOOL)
    if verb in _WITH_FIELDS:
        need = verb != "edit"
        own += tuple(_field_param(f, required=need and f.required) for f in kind.all_fields)
    if verb == "add":
        own += _answer_params()
    return own


def _tool_params(kind: R.RecordKind) -> tuple[Param, ...]:
    """Every parameter of every verb, once, none required but ``verb``: which are needed
    depends on the verb, and `dispatch` says."""
    seen: dict[str, Param] = {
        "verb": Param(
            "verb",
            help=f"One of {', '.join(kind.verbs)}.",
            required=True,
            choices=kind.verbs,
            schema_enum=True,
        )
    }
    for verb in kind.verbs:
        for name in _TAKES[verb]:
            seen.setdefault(
                name,
                dataclasses.replace(
                    _common(name, kind), required=False, positional=False, nargs=None
                ),
            )
    for spec in kind.all_fields:
        seen.setdefault(spec.name, _field_param(spec, required=False))
    return tuple(p for p in seen.values() if not p.cli_only)


# -- one dispatch for both surfaces -------------------------------------------------------


def _where(raw: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in raw or ():
        name, sep, value = str(item).partition("=")
        if not sep or not name.strip():
            raise ValueError(f"where takes field=value; got {item!r}")
        out[name.strip()] = value.strip()
    return out


def _fields(kind: R.RecordKind, args: Mapping[str, Any]) -> dict[str, Any]:
    return {f.name: args[f.name] for f in kind.all_fields if args.get(f.name) is not None}


def _stray(kind: R.RecordKind, verb: str, args: Mapping[str, Any]) -> str:
    """The arguments given that ``verb`` does not take, as a refusal sentence, or ""."""
    takes = set(_TAKES[verb]) | (
        {f.name for f in kind.all_fields} if verb in _WITH_FIELDS else set()
    )
    # An absent argument is None, False or empty; a 0 is a value (`limit`).
    given = {
        k
        for k, v in args.items()
        if k not in ("verb", "as_agent") and v is not None and v is not False and v != []
    }
    stray = sorted(given - takes)
    return f"{kind.name} {verb} does not take {', '.join(stray)}" if stray else ""


def answer_of(args: Mapping[str, Any]) -> DD.Answer:
    """The duplicate-check answer a tool call carries (``relation``, ``check_only``)."""
    answer = DD.Answer.parse(str(args.get("relation") or ""))
    return dataclasses.replace(answer, check_only=bool(args.get("check_only")))


#: What each verb cannot run without.
_NEEDS: dict[str, tuple[str, ...]] = {
    "show": ("id",),
    "add": ("id",),
    "edit": ("id",),
    "remove": ("id", "reason"),
    "revise": ("id", "reason"),
    "search": ("query",),
    "history": ("id",),
    "supersede": ("id", "superseded_by", "reason"),
    "merge": ("ids", "into", "reason"),
    "split": ("id", "reason"),
    "restore": ("id", "reason"),
    "ack": ("id",),
}


def _call_list(repo: Any, kind: R.RecordKind, args: Mapping[str, Any], agent: str, _a: Any):
    return R.record_list(
        repo,
        kind,
        filters=_where(args.get("where")),
        all=bool(args.get("all")),
        limit=args.get("limit"),
        agent=agent,
    )


def _call_search(repo: Any, kind: R.RecordKind, args: Mapping[str, Any], agent: str, _a: Any):
    return R.record_search(
        repo,
        kind,
        str(args["query"]),
        mode=args.get("mode") or "ranked",
        filters=_where(args.get("where")),
        all=bool(args.get("all")),
        limit=args.get("limit"),
        agent=agent,
    )


def _call_show(repo: Any, kind: R.RecordKind, args: Mapping[str, Any], agent: str, _a: Any):
    return R.record_show(repo, kind, str(args["id"]), agent=agent)


def _call_remove(repo: Any, kind: R.RecordKind, args: Mapping[str, Any], agent: str, _a: Any):
    return R.record_remove(repo, kind, str(args["id"]), reason=str(args["reason"]), agent=agent)


def _call_add(repo: Any, kind: R.RecordKind, args: Mapping[str, Any], agent: str, answer: Any):
    given = answer if answer is not None else answer_of(args)
    return R.record_add(repo, kind, str(args["id"]), _fields(kind, args), answer=given, agent=agent)


def _call_revise(repo: Any, kind: R.RecordKind, args: Mapping[str, Any], agent: str, _a: Any):
    fields = _fields(kind, args)
    return R.record_revise(
        repo, kind, str(args["id"]), fields, reason=str(args["reason"]), agent=agent
    )


def _call_edit(repo: Any, kind: R.RecordKind, args: Mapping[str, Any], agent: str, _a: Any):
    fields = _fields(kind, args)
    fields.update({str(n): None for n in args.get("unset") or ()})
    return R.record_edit(repo, kind, str(args["id"]), fields, agent=agent)


def _call_history(repo: Any, kind: R.RecordKind, args: Mapping[str, Any], agent: str, _a: Any):
    return LC.record_history(
        repo,
        kind,
        str(args["id"]),
        diff=bool(args.get("diff")),
        limit=args.get("limit"),
        agent=agent,
    )


def _call_supersede(repo: Any, kind: R.RecordKind, args: Mapping[str, Any], agent: str, _a: Any):
    return LC.record_supersede(
        repo,
        kind,
        str(args["id"]),
        by=str(args["superseded_by"]),
        reason=str(args["reason"]),
        agent=agent,
    )


def _call_merge(repo: Any, kind: R.RecordKind, args: Mapping[str, Any], agent: str, _a: Any):
    return LC.record_merge(
        repo,
        kind,
        [str(i) for i in args["ids"]],
        into=str(args["into"]),
        reason=str(args["reason"]),
        text=str(args.get("merged_text") or ""),
        take=args.get("take"),
        allow_weaken=bool(args.get("allow_weaken")),
        agent=agent,
    )


def _call_split(repo: Any, kind: R.RecordKind, args: Mapping[str, Any], agent: str, _a: Any):
    return LC.record_split(
        repo,
        kind,
        str(args["id"]),
        parts=args.get("part") or (),
        from_file=str(args.get("from_file") or ""),
        reason=str(args["reason"]),
        agent=agent,
    )


def _call_restore(repo: Any, kind: R.RecordKind, args: Mapping[str, Any], agent: str, _a: Any):
    return LC.record_restore(
        repo,
        kind,
        str(args["id"]),
        to=args.get("to_version"),
        reason=str(args["reason"]),
        agent=agent,
    )


def _call_ack(repo: Any, kind: R.RecordKind, args: Mapping[str, Any], agent: str, _a: Any):
    return R.record_ack(repo, kind, str(args["id"]), agent=agent)


_CALLS: dict[str, Callable[..., O.Outcome]] = {
    "history": _call_history,
    "supersede": _call_supersede,
    "merge": _call_merge,
    "split": _call_split,
    "restore": _call_restore,
    "ack": _call_ack,
    "list": _call_list,
    "search": _call_search,
    "show": _call_show,
    "add": _call_add,
    "edit": _call_edit,
    "remove": _call_remove,
    "revise": _call_revise,
}


def dispatch(
    repo: Any,
    kind: R.RecordKind,
    args: Mapping[str, Any],
    agent: str = "",
    *,
    answer: DD.Answer | None = None,
) -> O.Outcome:
    """Run the verb ``args["verb"]`` of ``kind``. Raises ValueError (a malformed call, as
    every tool does) for a missing or unknown verb, a missing id, query or reason, or an
    argument that cannot be read; answers a refusal for arguments the verb does not take."""
    verb = args.get("verb")
    if verb not in R.VERBS or verb not in kind.verbs:
        raise ValueError(f"verb must be one of {', '.join(kind.verbs)}; got {verb!r}")
    if stray := _stray(kind, verb, args):
        return O.refused(f"{kind.name}.{verb}", stray)
    for name in _NEEDS.get(verb, ()):
        if not str(args.get(name) or "").strip():
            raise ValueError(f"{verb} needs {name}")
    return _CALLS[verb](repo, kind, args, agent, answer)


# -- the CLI side -----------------------------------------------------------------------


def _row_line(kind: R.RecordKind, row: Mapping[str, Any]) -> str:
    title = row.get(kind.title, "")
    return f"{row['id']}  [{row['status']}] {title}".rstrip()


def _human(kind: R.RecordKind, verb: str, out: O.Outcome) -> str:
    data = out.data
    if verb in ("list", "search"):
        lines = [_row_line(kind, r) for r in data.get("rows", [])]
        if data.get("truncated"):
            lines.append(
                f"(showing {data['shown']} of {data['total']}; --limit 0 shows the most a list gives)"
            )
        return "\n".join(lines)
    if verb == "show":
        head = f"{data.get('id', '')}  [{data.get('status', '')}]"
        prov = data.get("provenance") or {}
        seen = [f"{k} {prov[k]}" for k in ("session", "prompt") if prov.get(k)]
        head += f"  ({', '.join(seen)})" if seen else ""
        body = [f"  {k}: {v}" for k, v in (data.get("fields") or {}).items()]
        hist = [
            f"  {h.get('at', '')}  {h.get('event', '')}  {h.get('by', '')}"
            for h in data.get("history", [])
        ]
        more = data.get("history_total", 0) - len(data.get("history", []))
        tail = [f"  ... {more} earlier entries"] if more > 0 else []
        return "\n".join([head, *body, "history:", *tail, *hist])
    if verb == "history":
        return _history_text(data)
    if verb == "merge":
        return f"merged {', '.join(data.get('merged', []))} into {kind.name} {data.get('id', '')}"
    if verb == "split":
        return f"split {kind.name} {data.get('id', '')} into {', '.join(data.get('parts', []))}"
    if verb == "restore" and data.get("parts_stay"):
        return (
            f"restored {kind.name} {data.get('id', '')}; "
            f"its parts stay: {', '.join(data['parts_stay'])}"
        )
    return f"{_DONE[verb]} {kind.name} {data.get('id', '')}"


def _history_text(data: Mapping[str, Any]) -> str:
    """One line per entry (who, when, why, session), then its field changes: values quoted,
    since they are the record's text and not ours."""
    lines = [f"{data.get('id', '')}: {data.get('total', 0)} entries"]
    if data.get("truncated"):
        lines.append(f"  ... {data['total'] - len(data['entries'])} earlier entries")
    for h in data.get("entries", []):
        v = f" v{h['version']}" if "version" in h else ""
        head = f"  {h['at']}  {h['event']}{v}  {h['by']}"
        for key in (
            "session",
            "reason",
            "weakening",
            "successor",
            "absorbed",
            "supersedes",
            "split_into",
            "split_from",
            "restored_from",
            "digest",
        ):
            if h.get(key):  # json: the reason is a person's text, one line, no control codes
                head += f"  {key}={json.dumps(h[key]) if key == 'reason' else h[key]}"
        lines.append(head)
        for name, ch in (h.get("changes") or {}).items():
            before = json.dumps(ch["before"]) if "before" in ch else "(none)"
            after = json.dumps(ch["after"]) if "after" in ch else "(removed)"
            lines.append(f"      {name}: {before} -> {after}")
    return "\n".join(lines)


def _emit(c: Ctx, kind: R.RecordKind, verb: str, out: O.Outcome) -> int:
    """Print an outcome the way the other record commands do: a failure's reason on
    stderr; a JSON body with a refusal's reason leading it; else the human lines."""
    if out.exit == O.FAIL:
        print(out.reason, file=sys.stderr)
        return out.exit
    if c.json:
        body = out.body()
        if out.exit == O.REFUSED and isinstance(body, dict):
            lead = {"reason": out.reason, "outcome": O.EXIT_NAMES[O.REFUSED], "exit": O.REFUSED}
            body = {"refusal": lead, **body}
        emit_json(body)
    elif out.exit == O.REFUSED:
        print(out.reason, file=sys.stderr)
    elif out.exit == O.NOTHING:
        print(out.reason)
    else:
        print(_human(kind, verb, out))
    return out.exit


def _args_of(a: argparse.Namespace, kind: R.RecordKind, verb: str) -> dict[str, Any]:
    names = {*_TAKES[verb], *(f.name for f in kind.all_fields if verb in _WITH_FIELDS)}
    args = {n: getattr(a, n) for n in names if getattr(a, n, None) is not None}
    return {**args, "verb": verb}


def _handler(kind: R.RecordKind, verb: str) -> Callable[[argparse.Namespace, Ctx], int]:
    def handle(a: argparse.Namespace, c: Ctx) -> int:
        # The REQUESTED agent ("" for the operator at a terminal), not the resolved id: the
        # operator/agent distinction behind `ack` and the weakening flag reads the marker, and
        # passing the resolved id would make a person look like an agent that said so.
        agent = c.requested_agent
        try:
            args = _args_of(a, kind, verb)
            if verb != "add":
                return _emit(c, kind, verb, dispatch(c.repo, kind, args, agent))
            given = [n for n in _ANSWER_CLI if getattr(a, n, None)]
            if len(given) > 1:
                raise ValueError(f"answer one of {', '.join(given)}, not several")
            out = dedupe_flags.run(
                a, c, lambda ans: dispatch(c.repo, kind, args, agent, answer=ans)
            )
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return O.FAIL
        done = dedupe_flags.finish(a, c, out)
        return done if done is not None else _emit(c, kind, verb, out)

    return handle


# -- the declarations -------------------------------------------------------------------


def _check(kind: R.RecordKind) -> None:
    clash = sorted(RESERVED & {f.name for f in kind.fields})
    if clash:
        raise ValueError(
            f"record kind {kind.name!r}: field(s) {', '.join(clash)} take a name the surface uses"
        )


def tool_name(kind: R.RecordKind) -> str:
    return f"ddflow_{kind.name}"


def record_commands(kind: R.RecordKind) -> tuple[Command, ...]:
    """The commands of ``kind``: the MCP tool (no CLI path) first, then one CLI command per
    verb the kind offers, each served by the tool."""
    _check(kind)
    tool = tool_name(kind)
    verbs = ", ".join(kind.verbs)
    cmds = [
        Command(
            path=(),
            tool=tool,
            description=f"{kind.summary[:1].upper()}{kind.summary[1:]}. verb: {verbs}.",
            params=_tool_params(kind),
            call=lambda repo, args, agent, _k=kind: dispatch(repo, _k, args, agent),
            payload="",
        )
    ]
    for verb in kind.verbs:
        cmds.append(
            Command(
                path=(kind.name, verb),
                summary=_HELP[verb].format(n=kind.name),
                params=_verb_params(kind, verb),
                via=(tool, verb),
                handler=_handler(kind, verb),
            )
        )
    return tuple(cmds)


def _group_aliases(kind: R.RecordKind, since: str) -> dict[str, tuple[Alias, ...]]:
    """The old words of the kind's group (`add_commands`' ``group_aliases``), each hidden
    and always callable; ``since`` is the release that renamed them."""
    if not kind.aliases:
        return {}
    return {kind.name: tuple(Alias("command", old, kind.name, since) for old in kind.aliases)}


def add_record_commands(
    subparsers: argparse._SubParsersAction, kind: R.RecordKind, *, since: str
) -> Command:
    """Register the CLI half of ``kind`` under ``subparsers`` (the root's) and return the
    tool-only `Command` whose ``tool_entry()`` the MCP table takes. This is what a family
    calls to move onto the record surface; its group word is ``kind.name`` and ``since``
    dates the hidden old words."""
    commands = record_commands(kind)
    add_commands(
        subparsers,
        commands,
        groups={kind.name: kind.summary},
        group_aliases=_group_aliases(kind, since),
    )
    return commands[0]
