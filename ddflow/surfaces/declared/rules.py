"""The project-rule commands, declared once: rule add, edit, list, search, show, remove, sync.

`ddflow rule` alone lists them. The CLI half runs on the executor (`surfaces/cliexec.py`):
`call` is the operation, `payload` the --json body and `render` the human line.
"""

from __future__ import annotations

from ...core import outcome as O
from ..registry import Command, Param, by_tool
from ..tools._common import _api, _list_or_none, _rule_answer

ENFORCEMENT_HELP = "advisory | warn | block: how hard the rule binds (default advisory)."
PIN_FLAG_EXEMPT = {
    "--pin": "shorthand for enforcement=block on a rule with no globs: MCP `enforcement`"
}
PIN_HELP = (
    "pin it: enforcement block for ALL work (no globs), so it is handed over whole "
    "whatever the budget (the rules charter's pinned rules)"
)


def _enforcement(a) -> str:
    """The enforcement the arguments ask for: --pin is `block` (for all work), else
    --enforcement, else "" (leave it / the kind's default)."""
    return "block" if a.get("pin") else (a.get("enforcement") or "")


def _pin_refusal(a, kind: str):
    """--pin means block for ALL work: a glob or another enforcement alongside it contradicts
    it. None when fine."""
    if not a.get("pin"):
        return None
    if _list_or_none(a, "globs"):
        return O.failed(
            kind,
            "--pin applies a rule to all work: it cannot also carry --globs",
            id=a.get("id", ""),
        )
    if a.get("enforcement") not in (None, "", "block"):
        return O.failed(
            kind,
            f"--pin is enforcement block: it cannot also say --enforcement {a['enforcement']}",
            id=a.get("id", ""),
        )
    return None


def _rule_add(repo, a, agent):
    refused = _pin_refusal(a, "rule.added")
    if refused is not None:
        return refused
    return _api().rule_add(
        repo,
        _api().Rule(
            id=a["id"],
            title=a["title"],
            content=a.get("content", "") or "",
            tags=_list_or_none(a, "tags") or [],
            scope=a.get("scope", "project") or "project",
            priority=50 if a.get("priority") is None else int(a["priority"]),
            globs=_list_or_none(a, "globs") or [],
            enforcement=_enforcement(a),
        ),
        agent=agent,
        check_dedup=True,
        dedup_answer=_rule_answer(a, ("new", "extends", "duplicate_of", "related")),
    )


def _rule_line(r: dict) -> str:
    return f"{r['id']}  [{r.get('scope', '')}] {r.get('title', '')}"


def _rows(out, a) -> str:
    return "\n".join(_rule_line(r) for r in out.data.get("rows", []))


def _check_note(out, done: str = "filed") -> str:
    """What a filed or edited rule's result says about the duplicate check: that it could
    not run (``done`` UNCHECKED), or the records it reads like (a warning)."""
    if why := out.data.get("dedupe_unavailable"):
        return f"\n  {done} UNCHECKED: the duplicate check could not run ({why})"
    shown = [c for c in out.data.get("candidates", []) if c.get("kind") != "rule"]
    if not shown:
        return ""
    return "\n  It reads like: " + "; ".join(
        f"{c['id']} ({c.get('kind', '')}, score {c['score']:.2f})" for c in shown
    )


def _show(out, a) -> str:
    d = out.data
    return (
        f"{d.get('id')}  {d.get('title')}\n  scope {d.get('scope')}  priority "
        f"{d.get('priority')}  tags {d.get('tags')}  globs {d.get('globs')}\n\n"
        f"{d.get('content', '')}"
    )


def _added(out, a) -> str:
    if a.get("check"):
        return "\n".join(str(x) for x in out.data.get("candidates", []))
    if out.data.get("extended"):
        return (
            f"rule text added to {out.data['extended']} ({out.data.get('extended_kind', '')}); "
            f"no rule {a['id']} filed"
        )
    said = {"related": "related to", "duplicate_of": "duplicate of", "extends": "extends"}
    linked = next((f" ({said[r]} {out.data[r]})" for r in said if out.data.get(r)), "")
    return f"added rule {a['id']}{linked}{_check_note(out)}"


def _edited(out, a) -> str:
    fields = sorted(
        k
        for k in ("title", "content", "scope", "tags", "globs", "priority", "enforcement", "pin")
        if (a.get(k) if k == "pin" else k in a)
    )
    related = out.data.get("related")
    return (
        f"updated {a['id']}: {', '.join(fields) or 'nothing'}"
        + (f" (related to {related})" if related else "")
        + _check_note(out, "edited")
    )


def _synced(out, a) -> str:
    said = (
        ("recorded", "recorded"),
        ("updated", "hand edit(s) recorded"),
        ("restored", "file(s) written from the log"),
    )
    parts = [
        f"{len(out.data[k])} {w}: {', '.join(out.data[k])}" for k, w in said if out.data.get(k)
    ]
    return "; ".join(parts) or "rule files and the log agree"


def _rule_edit(repo, a, agent):
    """`rule edit`: only the fields that were given change; --pin means block for ALL work."""
    refused = _pin_refusal(a, "rule.updated")
    if refused is not None:
        return refused
    fields: dict = {}
    for name in ("title", "content", "scope"):
        if a.get(name):
            fields[name] = a[name]
    if "tags" in a:
        fields["tags"] = _list_or_none(a, "tags") or []
    if a.get("priority") is not None:
        fields["priority"] = int(a["priority"])
    if a.get("pin"):
        fields["globs"] = []
    elif "globs" in a:
        fields["globs"] = _list_or_none(a, "globs") or []
    if enforcement := _enforcement(a):
        fields["enforcement"] = enforcement
    return _api().rule_update(
        repo, a["id"], dedup_answer=_rule_answer(a, ("new", "related")), agent=agent, **fields
    )


def _inventory(out, a) -> str:
    d = out.data
    lines = [
        f"{r['path']}  [{r['kind']}] {r['load']}  {r['bytes']}B  <- {', '.join(r['loaded_by'])}"
        for r in d.get("rows", [])
    ]
    for agent, v in d.get("agents", {}).items():
        lines.append(
            f"{agent}{' (adopted)' if v['adopted'] else ''}: always-loaded {v['always_bytes']}B "
            f"(~{v['always_tokens_approx']} tokens)"
        )
    if d.get("agents"):
        lines.append(f"tokens are {d.get('tokens_note', 'approximate')}")
    lines += [f"note: {n['text']}" for n in d.get("notes", [])]
    if d.get("doctor_note"):
        lines.append(f"note: {d['doctor_note']}")
    return "\n".join(lines) or "no rule files found"


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("rule", "add"),
        tool="ddflow_rule_add",
        flag_exempt=PIN_FLAG_EXEMPT,
        render=_added,
        description="Add a project rule; duplicate-checked like every add (answer new | extends:ID | duplicate_of:ID | related:ID).",
        call=lambda repo, a, agent: (
            _api().rule_dedup_check_dry_run(
                repo,
                a.get("content", "") or "",
                title=a.get("title", "") or "",
                rule_id=a.get("id", "") or "",
                agent=agent,
            )
            if bool(a.get("check"))
            else _rule_add(repo, a, agent)
        ),
        payload=(
            "id",
            "candidates",
            "related",
            "options",
            "extended",
            "extended_kind",
            "relation",
            "dedupe_unavailable",
        ),
        params=(
            Param("id", help="Rule id, e.g. r-naming.", cli_help="", required=True),
            Param("title", help="One-line rule statement.", cli_help="", required=True),
            Param(
                "content", help="Rule text (may be empty for check_only).", cli_help="", default=""
            ),
            Param("tags", help="Comma-separated tags.", cli_help="", default=""),
            Param(
                "scope",
                help="project (default) | phase | task | global.",
                cli_help="",
                default="project",
            ),
            Param("priority", type="integer", help="Priority 0-100 (default 50).", cli_help=""),
            Param("globs", help="Comma-separated globs it governs.", cli_help="", default=""),
            Param("enforcement", help=ENFORCEMENT_HELP, cli_help="", default=""),
            Param("pin", type="boolean", help="", cli_help=PIN_HELP, cli_only=True),
            Param(
                "new",
                type="boolean",
                help="Dedup answer: a different record.",
                cli_help="a different rule, file it",
                exclusive="answer",
            ),
            Param(
                "extends",
                help="Dedup answer: extends record ID.",
                cli_help="",
                default="",
                metavar="ID",
                exclusive="answer",
            ),
            Param(
                "duplicate_of",
                help="Dedup answer: same as record ID.",
                cli_help="",
                default="",
                metavar="ID",
                exclusive="answer",
            ),
            Param(
                "related",
                help="Dedup answer: related to ID.",
                cli_help="",
                default="",
                metavar="ID",
                exclusive="answer",
            ),
            Param(
                "check",
                type="boolean",
                help="Dry run: list duplicates only.",
                cli_help="dry run: list duplicates only",
                exclusive="answer",
            ),
        ),
    ),
    Command(
        path=("rule", "edit"),
        tool="ddflow_rule_edit",
        flag_exempt=PIN_FLAG_EXEMPT,
        render=_edited,
        description="Change fields of an existing rule; omitted fields stay. Recorded in the manifest "
        "and, as a def.updated, in the log; no add-time duplicate check runs because the id "
        "already names the record. An explicit related ID is validated.",
        call=_rule_edit,
        payload=("id", "candidates", "related", "options", "dedupe_unavailable"),
        params=(
            Param("id", help="Rule id to edit.", cli_help="", positional=True),
            Param("title", help="New title.", cli_help=""),
            Param("content", help="New content.", cli_help=""),
            Param("tags", help="Comma-separated tags.", cli_help=""),
            Param("scope", help="New scope.", cli_help=""),
            Param("globs", help="Comma-separated globs.", cli_help=""),
            Param("priority", type="integer", help="New priority.", cli_help=""),
            Param("enforcement", help="New enforcement: advisory | warn | block.", cli_help=""),
            Param("pin", type="boolean", help="", cli_help=PIN_HELP, cli_only=True),
            Param(
                "new",
                type="boolean",
                help="Answer: different.",
                cli_help="answer the duplicate check: different",
                exclusive="answer",
            ),
            Param(
                "related",
                help="Answer: related ID.",
                cli_help="answer it: related to ID",
                default="",
                metavar="ID",
                exclusive="answer",
            ),
        ),
        tool_order=(
            "id",
            "title",
            "content",
            "tags",
            "scope",
            "priority",
            "globs",
            "enforcement",
            "new",
            "related",
        ),
    ),
    Command(
        path=("rule", "list"),
        tool="ddflow_rule_list",
        render=_rows,
        deprecated={"json": "the result is always JSON", "limit": "the list is not truncated"},
        description="List the project's rules, filtered by tag or scope: what governs the current work.",
        call=lambda repo, a, agent: _api().rule_list(
            repo,
            tag=a.get("tag") or None,
            scope=a.get("scope") or None,
        ),
        payload=("rows", "count"),
        params=(
            Param("tag", help="Filter by this tag.", cli_help="", default=""),
            Param("scope", help="Filter by this scope.", cli_help="", default=""),
            Param("json", type="boolean", help="", mcp_only=True),
            Param("limit", type="integer", help="", mcp_only=True),
        ),
    ),
    Command(
        path=("rule", "search"),
        tool="ddflow_rule_search",
        render=_rows,
        description="Search rules by title or content, ranked by relevance, for an area or topic.",
        call=lambda repo, a, agent: _api().rule_search(
            repo,
            a["query"],
            limit=10 if a.get("limit") is None else int(a["limit"]),
            exact=bool(a.get("exact")),
            regex=bool(a.get("regex")),
            tag=a.get("tag") or None,
            scope=a.get("scope") or None,
        ),
        payload=("rows", "count", "query"),
        params=(
            Param("query", help="Search query (keywords or regex).", cli_help="", positional=True),
            Param(
                "limit",
                type="integer",
                help="Maximum results to return (default 10).",
                cli_help="",
                default=10,
            ),
            Param("exact", type="boolean", help="Exact phrase.", cli_help=""),
            Param("regex", type="boolean", help="Query is a regex.", cli_help=""),
            Param("tag", help="Filter results by this tag.", cli_help="", default=""),
            Param("scope", help="Filter results by this scope.", cli_help="", default=""),
        ),
        tool_order=("query", "exact", "regex", "tag", "scope", "limit"),
    ),
    Command(
        path=("rule", "show"),
        tool="ddflow_rule_show",
        render=_show,
        description="One rule with all its metadata: title, content, tags, scope, priority, globs, timestamps.",
        call=lambda repo, a, agent: _api().rule_get(
            repo,
            a["id"],
        ),
        payload=(
            "id",
            "title",
            "content",
            "tags",
            "scope",
            "priority",
            "globs",
            "enforcement",
            "created",
            "updated",
        ),
        params=(Param("id", help="Rule id to retrieve.", cli_help="", positional=True),),
    ),
    Command(
        path=("rule", "remove"),
        tool="ddflow_rule_remove",
        render=lambda out, a: f"removed {a['id']}",
        deprecated={"reason": "a removal takes no reason"},
        description="Delete a rule file and regenerate the DDFLOW.md manifest. The rule's definition "
        "in the log is retired (def.retired; its history stays); a retirement the log "
        "cannot take fails. A removal takes no reason.",
        call=lambda repo, a, agent: _api().rule_remove(repo, a["id"], agent=agent),
        payload=("id",),
        params=(
            Param("id", help="Rule id to remove.", cli_help="", positional=True),
            Param("reason", help="", mcp_only=True),
        ),
    ),
    Command(
        path=("rule", "inventory"),
        summary="every agent's rule and command files: who loads what, always-loaded cost, restated workflow",
        tool="ddflow_rule_inventory",
        family="ddflow_view",
        action="rules_inventory",
        tier="all",
        help_group="view",
        render=_inventory,
        description="Read-only inventory of the native rule, cross-agent and command files: per "
        "file which agents load it and when (always / by path / on request), per agent the "
        "always-loaded bytes and approximate tokens, and rules restating ddflow-owned workflow "
        "as notes. Nothing is edited.",
        call=lambda repo, a, agent: _api().rules.rule_inventory(repo, agent=agent),
        payload=("rows", "count", "agents", "adopted", "notes", "doctor_note", "tokens_note"),
        params=(),
        wire_shape=(["rule", "inventory"], {}),
    ),
    Command(
        path=("rule", "sync"),
        summary="record hand-edited rule files in the log; write the files the log has and the disk lacks",
        tool="ddflow_rule_sync",
        render=_synced,
        description="Sync rule files with the log: record hand edits and new files, restore missing ones.",
        call=lambda repo, a, agent: _api().rule_sync(repo, agent=agent),
        payload=("recorded", "updated", "restored", "failed"),
        params=(),
    ),
)


BY_TOOL = by_tool(COMMANDS)
