"""Family tool schemas and routing (MTD-family-schema, D-mcp-tool-families).

A family is ONE advertised tool with an ``action`` enum. Its ``inputSchema`` is the union of
its members' arguments, each name once (the longest description wins, cut to `LISTED_TEXT_MAX`),
``as_agent`` once, and
only ``action`` required: what an action needs is checked per action, by the member's own
declaration, with errors that name the action (`route`, then the engine's `_check_call`). The
description lists the actions and the arguments each one requires, so a model reads the
per-action shape without the union's noise. Everything is derived from `TOOLS` and
`families.FAMILIES`; nothing here lists a tool.
"""

from __future__ import annotations

import re
from typing import Any, NamedTuple

from ..registry import AS_AGENT, AS_AGENT_SPEC, Param, params_schema
from ..vocabulary import provide
from . import DECLARED, TOOLS
from .families import FAMILIES, Family, named_tools
from .rare import RARE_TOOLS

__all__ = (
    "family_entry",
    "family_listing",
    "member_of",
    "member_props",
    "missing_required",
    "route",
)

ACTION = "action"
#: A member that has an argument of its own called ``action`` (queue, ci, prompts, hooks,
#: export) is given it as ``op`` in its family, where ``action`` picks the member.
OP = "op"
#: The longest argument text a family lists. A family's schema is the union of its members'
#: arguments, paid for by every session that loads it, so the listing keeps the opening of a
#: long text; the member, its `--help` and the flat profile keep all of it.
LISTED_TEXT_MAX = 120
CUT_MARK = " ..."
_SENTENCE_END = re.compile(r"[.;](?=\s)")

#: One clause per family, after the action list.
_BLURB = {
    "gate": "Quality gates of a work item",
    "bug": "Bug records",
    "decision": "Architectural decisions",
    "memory": "Lessons, memories, recall and record links",
    "rule": "Project rules",
    "session": "The session log",
    "job": "Background jobs",
    "ship": "Versions and promotions",
    "workflow": "Workflows and the flow",
    "reviewers": "Reviews, reviewers, companions and pull requests",
    "task": "Tasks, phases and research notes",
    "lease": "Leases on items",
    "view": "Read the queue, history and reports",
    "doctor": "Health, repair and hooks",
    "admin": "Setup, configuration, import, export and upgrade",
}


class Routed(NamedTuple):
    """A family call resolved to its member, with any dropped-argument warning."""

    tool: str
    args: dict[str, Any]
    display: str
    warning: str = ""


def member_props(tool: str) -> dict[str, tuple[str, str, bool]]:
    props = dict(TOOLS[tool]["properties"])
    if not TOOLS[tool].get("identify"):
        props[AS_AGENT] = AS_AGENT_SPEC
    return props


def unlisted_arg(tool: str, arg: str, required: bool, rare: frozenset[str] = RARE_TOOLS) -> bool:
    """Omit optional arguments of rare tools and advanced declaration options.

    A joined per-action argument stays listed by `_union`. The direct tool and its help
    retain every option, and the family router accepts them. Required arguments stay listed.
    """
    if required or arg == ACTION:
        return False
    if tool in rare:
        return True
    declared = DECLARED.get(tool)
    return bool(declared and any(p.name == arg and not p.listed_in_family for p in declared.params))


def _union(family: Family, rare: frozenset[str] = RARE_TOOLS) -> dict[str, tuple[set[str], str]]:
    """``{argument: (types, description)}`` over the members, the longest description kept.

    A member's own ``action`` argument is ``op`` here, its description naming the action it
    belongs to (the members' meanings differ, so they are joined, not picked between). A
    parameter whose bounded values differ per action (`_joined_params`) is joined the same
    way, so each action is told its own values instead of the union keeping one (`view` in
    `metrics` versus `lanes`: bug B-family-view-param-one-help)."""
    joined = _joined_params(family)
    union: dict[str, tuple[set[str], str]] = {}
    for act, tool in family.members.items():
        for arg, (kind, text, req) in member_props(tool).items():
            if unlisted_arg(tool, arg, req, rare) and arg not in joined:
                continue
            if arg == ACTION:
                types, said = union.get(OP, (set(), ""))
                union[OP] = (types | {kind}, f"{said} {act}".strip())
                continue
            types, best = union.get(arg, (set(), ""))
            if arg in joined:
                choices = None
                cmd = DECLARED.get(tool)
                if cmd is not None:
                    param = next((p for p in cmd.params if p.name == arg), None)
                    if param is not None:
                        choices = param.choices
                clause = f"{act}: {','.join(map(str, choices))}" if choices else f"{act}: {text}"
                union[arg] = (types | {kind}, f"{best} {clause}".strip())
            else:
                union[arg] = (types | {kind}, text if len(text) > len(best) else best)
    return union


def _joined_params(family: Family) -> set[str]:
    """Parameters whose bounded ``choices`` differ between members, joined per action in the
    union rather than 'the longest description wins' (bug B-family-view-param-one-help). A
    member that declares the name without ``choices`` is free-form there, counted as its own
    value shape, so a parameter bounded in one action and free-form in another is joined too."""
    values: dict[str, set[tuple[str, ...] | None]] = {}
    for tool in family.members.values():
        cmd = DECLARED.get(tool)
        if cmd is None:
            continue
        for p in cmd.params:
            values.setdefault(p.name, set()).add(tuple(p.choices) if p.choices else None)
    return {n for n, seen in values.items() if len(seen) > 1}


def _joined_choices(family: Family, arg: str) -> tuple[str, ...]:
    """All bounded choices a joined parameter can take across its actions."""
    choices: set[str] = set()
    for tool in family.members.values():
        cmd = DECLARED.get(tool)
        if cmd is None:
            continue
        param = next((p for p in cmd.params if p.name == arg), None)
        if param is not None:
            choices.update(param.choices or ())
    return tuple(sorted(choices))


def _listed(text: str) -> str:
    """``text`` as a family lists it: whole when short, else cut at the last sentence end that
    fits, or at a word, and marked as cut."""
    if len(text) <= LISTED_TEXT_MAX:
        return text
    room = LISTED_TEXT_MAX - len(CUT_MARK)
    # one past ``room``: the whitespace after a sentence that ends exactly at the limit
    ends = [m.end() for m in _SENTENCE_END.finditer(text, 0, room + 1)]
    head = text[: ends[-1]] if ends else text[:room].rsplit(" ", 1)[0]
    return head + CUT_MARK


def _requires(tool: str) -> list[str]:
    """What the member requires, by the name its family gives each argument (``op``)."""
    return [
        OP if n == ACTION else n for n, (_t, _d, req) in TOOLS[tool]["properties"].items() if req
    ]


def missing_required(routed: Routed) -> list[str]:
    """The arguments the routed member requires and the call lacks, by their family names.

    Missing is absent, ``None`` or ``""`` -- what the engine's own check calls missing -- while
    ``0`` and ``False`` are values. An argument given under an old spelling the member still
    accepts (``arg_aliases``) is given."""
    spec = TOOLS[routed.tool]
    olds = {a.new: old for old, a in (spec.get("arg_aliases") or {}).items()}
    return [
        OP if n == ACTION else n
        for n, (_t, _d, req) in spec["properties"].items()
        if req
        and routed.args.get(n) in (None, "")
        and routed.args.get(olds.get(n, n)) in (None, "")
    ]


def _description(family: Family) -> str:
    acts = ", ".join(
        f"{a}({','.join(r)})" if (r := _requires(t)) else a for a, t in family.actions().items()
    )
    noun = family.name.removeprefix("ddflow_")
    return f"{_BLURB[noun]}. Set `action`; required arguments in brackets: {acts}."


def family_entry(name: str, rare: frozenset[str] = RARE_TOOLS) -> dict[str, Any]:
    """The ``tools/list`` entry of family ``name``."""
    family = FAMILIES[name]
    union = _union(family, rare)
    joined = _joined_params(family)
    params = tuple(
        Param(
            n,
            type="string" if len(types) > 1 else next(iter(types)),
            help=_listed(text),
        )
        for n, (types, text) in union.items()
    )
    schema = params_schema(params)
    for n, (types, _text) in union.items():
        if len(types) > 1:
            schema["properties"][n]["type"] = sorted(types)
        if n in joined:
            choices = _joined_choices(family, n)
            if choices:
                schema["properties"][n]["enum"] = list(choices)
    schema["properties"][ACTION] = {
        "type": "string",
        "enum": list(family.actions()),
        "description": "See the tool description.",
    }
    if name in TOOLS:
        schema.pop("required", None)  # a self-named tool called with no action is the legacy one
    else:
        schema["required"] = [ACTION]
    return {"name": name, "description": _description(family), "inputSchema": schema}


def family_listing(rare: frozenset[str] = RARE_TOOLS) -> list[dict[str, Any]]:
    """The ``tools/list`` entries of the 15 family tools, in `FAMILIES` order."""
    return [family_entry(n, rare) for n, f in FAMILIES.items() if not f.single]


def member_of(name: str, args: Any) -> str:
    """The tool a ``tools/call`` of ``name`` runs: the member a family call selects, else ``name``.
    No validation -- `route` refuses a bad call; this only says which tool it WOULD run, for the
    server's choice of worker (a family call to a long gate is a long call)."""
    family = FAMILIES.get(name)
    action = args.get(ACTION) if isinstance(args, dict) else None
    if family is None or family.single or not isinstance(action, str):
        return name
    return family.actions().get(action, name)


def route(name: str, args: dict[str, Any]) -> Routed | str | None:
    """Resolve a family call ``name`` + ``args`` to its member.

    ``None``: ``name`` is no family (a member's own legacy name, a hot single, or an unknown
    tool), or a self-named family tool (``ddflow_doctor``, ``ddflow_workflow``) called with no
    ``action``, which is the legacy tool and stays so. A string: why the call cannot be routed --
    no or an unknown action, a required argument missing, or one the action does not take, each
    said with the action it was asked of.
    """
    family = FAMILIES.get(name)
    if family is None or family.single:
        return None
    action = args.get(ACTION)
    if ACTION not in args and name in TOOLS:
        return None
    acts = ", ".join(family.actions())
    if action in (None, ""):
        return f"{name}: missing required argument: action. Actions: {acts}"
    if not isinstance(action, str):
        return f"{name}: action must be one of: {acts}"
    tool = family.actions().get(action)
    if tool is None:
        return f"{name}: unknown action {action!r}. Actions: {acts}"
    rest = {k: v for k, v in args.items() if k != ACTION}
    if OP in rest and ACTION in TOOLS[tool]["properties"]:
        rest[ACTION] = rest.pop(OP)
    if (pinned := family.pinned.get(action)) is not None:
        rest[pinned[1]] = True
    routed = Routed(tool, rest, f"{name} action={action}")
    return _problem(routed, family) or routed._replace(warning=_ignored_note(routed, family))


def _known(routed: Routed) -> set[str]:
    """Arguments the selected member itself accepts, including old spellings."""
    known = set(member_props(routed.tool))
    known |= set(TOOLS[routed.tool].get("deprecated") or {})
    return known | set(TOOLS[routed.tool].get("arg_aliases") or {})


def _problem(routed: Routed, family: Family) -> str:
    """Why the routed call lacks what its member needs ("" when it has it): a required argument
    missing, or one NO action of the family takes (an argument some other action advertises is
    not unknown -- the union schema offered it, so refusing it here would teach the caller to
    distrust the schema; B34e7a7001f), each said with the action it was asked of."""
    if missing := missing_required(routed):
        return f"{routed.display}: missing required argument(s): {', '.join(missing)}"
    known = _known(routed)
    known |= set(_union(family, frozenset())) - {
        OP
    }  # B34e7a7001f: an argument ANY action advertises is known
    if unknown := sorted(set(routed.args) - known):
        return (
            f"{routed.display}: unknown argument(s): {', '.join(unknown)}. "
            f"Known: {', '.join(sorted(OP if k == ACTION else k for k in known))}"
        )
    return ""


def _ignored_note(routed: Routed, family: Family) -> str:
    """Name cross-action arguments the selected member will not read, and their owners."""
    ignored = sorted(set(routed.args) - _known(routed))
    if not ignored:
        return ""
    named = []
    for arg in ignored:
        owners = sorted(
            action for action, tool in family.actions().items() if arg in member_props(tool)
        )
        named.append(f"`{arg}` (declared by {', '.join(owners)})")
    return f"note: {routed.display}: not read by this action and ignored: {'; '.join(named)}."


provide(tools=named_tools(TOOLS))  # what `doctor` checks tool names against
