"""The queue commands, declared once: init, phase and task add, split, resolve and update.

`surfaces/parsers/queue.py` registers their command-line half and `surfaces/tools/` takes
their MCP entries (D-unify 4, B-uni-cmd-migrate.5-lifecycle). `init` has no tool of its own:
`ddflow_setup` covers it.
"""

from __future__ import annotations

import re

from ...core.defaults import DEFAULT_PRIORITY
from ...core.outcome import OK
from ..argtypes import GLOBS_HELP, _Globs
from ..registry import CliPolicy, Command, Param, by_tool
from ..tools._common import _answer, _api, _list_or_none
from . import queue_cli as L
from .answer import ANSWER_FLAG_EXEMPT, ANSWER_PARAMS


def _raw_globs(a: dict, key: str) -> list[str] | None:
    """A globs argument as the api reads it (`globspec.parse`): None when absent, else the
    values whole -- a list as given, a single string as one value."""
    v = a.get(key)
    return None if v is None else list(v) if isinstance(v, list) else [v]


def _parent_of(a: dict) -> str | None:
    """`update --parent` / `--phase` (one field): None when neither is given."""
    parent, phase = a.get("parent"), a.get("phase")
    if parent is not None and phase is not None and parent != phase:
        raise ValueError("--phase and --parent are the same field: give one")
    return parent if parent is not None else phase


def item_edit(a: dict):
    """The `ItemEdit` for `update`'s arguments: the ONE encoding, used by the MCP call and
    by `ddflow update` alike, so a field cannot be threaded through one and forgotten in
    the other (DX-update-cli-api-duplicate). `a` maps parameter name -> value."""
    return _api().ItemEdit(
        title=a.get("title"),
        body=a.get("body"),
        append_body=a.get("append_body"),
        needs=_list_or_none(a, "needs"),
        add_needs=_list_or_none(a, "add_needs"),
        remove_needs=_list_or_none(a, "remove_needs"),
        allow_unknown_needs=bool(a.get("allow_unknown_needs")),
        add_tags=_list_or_none(a, "add_tags"),
        remove_tags=_list_or_none(a, "remove_tags"),
        # Raw, for the api's single read: split on commas here first, a JSON
        # array (or a glob holding a comma inside one) was lost (roborev).
        globs=_raw_globs(a, "globs"),
        add_globs=_raw_globs(a, "add_globs"),
        remove_globs=_raw_globs(a, "remove_globs"),
        tags=_list_or_none(a, "tags"),
        priority=a.get("priority"),
        line=a.get("line"),
        resources=_list_or_none(a, "resources"),
        worktree=a.get("worktree"),
        queue=bool(a.get("queue")),
        landed=a.get("landed"),
        landed_paths=_raw_globs(a, "landed_paths"),
        parent=_parent_of(a),
        kind=a.get("kind"),
        set=_list_or_none(a, "set"),
    )


def _into_specs(raw) -> list[str]:
    """The MCP `into` string as split specs (B3c5a0dc18d). One spec per LINE when the string
    has line breaks: unambiguous, a title may hold anything. Otherwise a list with no `=` is
    bare ids, cut at every comma; a list with titles is cut only before the next `<id>=` (a
    non-empty id, or `=` right after the comma for an auto-numbered part), so any other comma
    stays in its title. A title holding `, word=` cannot be told from a new part in one line:
    give one spec per line for it. A lone word glued after a title comma (`A=one,B,C=three`),
    or an id-shaped one after a comma and space (`A=one, P1.b, C=x`), may be a bare child id,
    so it is refused rather than folded into the title."""
    text = str(raw or "")
    if "\n" in text.strip():
        parts = text.splitlines()
    elif "=" not in text:
        parts = text.split(",")
    else:
        parts = re.split(r",(?=\s*[^,=\s]+\s*=|=)", text)
        for part in parts:
            title = part.partition("=")[2]
            # a lone word right after a comma, or an id-shaped one (a digit, `.`, `-`, `_`)
            # after a comma and a space: `A=one,B,C=x` / `A=one, P1.b, C=x`
            glued = re.search(r",([^,=\s]+)\s*(?:,|$)", title) or re.search(
                r",\s+([^,=\s]*[\d._-][^,=\s]*)\s*(?:,|$)", title
            )
            if glued:
                raise ValueError(
                    f"into: is {glued.group(1)!r} part of a title or a bare child id? "
                    "Give one spec per line."
                )
    return [p.strip() for p in parts if p.strip()]


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("init",),
        reason="covered by ddflow_setup",
        via=("ddflow_setup",),
        summary="create .ddflow/ in this repository",
        params=(),
    ),
    Command(
        path=("phase", "add"),
        tool="ddflow_phase_add",
        flag_exempt=ANSWER_FLAG_EXEMPT,
        description="Add a phase to the queue. A phase is a unit of REVIEW: it gets its own "
        "research, its own whole-phase test pass and live smoke run, and it merges "
        "as one coherent feature. Group tasks into a phase when they only make "
        "sense shipped together.",
        call=lambda repo, a, agent: _api().phase_add(
            repo,
            a["id"],
            title=a.get("title", "") or "",
            needs=a.get("needs", "") or "",
            globs=a.get("globs", "") or "",
            body=a.get("body", "") or "",
            tags=a.get("tags", "") or "",
            priority=int(DEFAULT_PRIORITY if a.get("priority") is None else a["priority"]),
            line=a.get("line", "") or "",
            readd=bool(a.get("readd")),
            answer=_answer(a),
            agent=agent,
            allow_unknown_needs=bool(a.get("allow_unknown_needs")),
            needs_apply=a.get("needs_apply", "") or "",
        ),
        payload=("id", "warning"),
        params=(
            Param("id", help="Short stable id, e.g. 'P2' or 'auth'.", cli_help="", positional=True),
            Param("title", help="One-line description.", cli_help="", default=""),
            Param("needs", help="Comma-separated ids this phase depends on.", cli_help=""),
            Param(
                "needs_apply",
                help="phase | tasks: who the needs bind.",
                cli_help="'phase' or 'tasks' (default: [phases].needs_apply_default)",
                default="",
            ),
            Param(
                "globs",
                help="Comma-separated path globs this phase writes: what lets two agents work different phases in parallel; the phase's needs bind the phase itself; its tasks inherit them only with --needs-apply tasks (or a task's inherit flag).",
                cli_help=GLOBS_HELP,
                action=_Globs,
            ),
            Param("tags", help="Comma-separated tags.", cli_help=""),
            Param("body", help="Detail, acceptance criteria, context.", cli_help=""),
            Param(
                "priority",
                type="integer",
                help="Lower is offered first (default 100).",
                cli_help="",
                default=DEFAULT_PRIORITY,
            ),
            Param(
                "line",
                help="Release line this lands on (a name from [flow.lines], or the current line). Omit for the current line; tasks inherit a phase's line.",
                cli_help="release line (default: the current one)",
                default="",
            ),
            Param(
                "readd",
                type="boolean",
                help="File a REMOVED item's id again with this definition. An id still in the queue is always refused -- change that item with ddflow_update.",
                cli_help="file a REMOVED item's id again. An id still in the queue is always refused: change it with `ddflow update`",
            ),
            Param(
                "allow_unknown_needs",
                type="boolean",
                help="Accept needs that name no id in the queue (an id that will exist later, or a repo:ID dependency). Off, an unknown id is refused naming the nearest id.",
                cli_help="accept needs that name an id not in the queue (one that will exist later, or `repo:ID`)",
            ),
            *ANSWER_PARAMS,
        ),
        tool_order=(
            "id",
            "title",
            "needs",
            "needs_apply",
            "globs",
            "body",
            "tags",
            "priority",
            "line",
            "readd",
            "allow_unknown_needs",
            "relation",
            "check_only",
        ),
    ),
    Command(
        path=("phase", "close"),
        summary="close a phase whose every task is done or abandoned",
        tool="ddflow_phase_close",
        description="Close a phase whose every task is done or abandoned, without a phase "
        "gate pipeline. The default (no `imported`) is the WORKED door: it checks every "
        "task's recorded merge sha is an ancestor of `base` (or a landing equivalent is "
        "recorded), refuses with a numbered list of what is missing, else records "
        "`item.completed` with the evidence summary; `--dry-run` prints the same check "
        "without writing. `imported` is the door for a phase `ddflow import` created.",
        call=lambda repo, a, agent: _api().phase_close(
            repo,
            a["id"],
            imported=bool(a.get("imported")),
            base=a.get("base", "main"),
            dry_run=bool(a.get("dry_run")),
            agent=agent,
        ),
        payload=("id", "evidence", "tasks", "done", "dry_run", "problems"),
        render=L.phase_close_text,
        params=(
            Param("id", help="The phase to close.", cli_help="", positional=True),
            Param(
                "imported",
                type="boolean",
                help="Close an IMPORTED phase: its import is the evidence.",
                cli_help="close an IMPORTED phase (its imported source is the evidence recorded)",
            ),
            Param(
                "base",
                help="The base ref a worked phase's merge shas must be ancestors of.",
                cli_help="the base ref a worked phase's merge shas must be ancestors of (default main)",
                default="main",
            ),
            Param(
                "dry_run",
                type="boolean",
                help="Run the worked-door checks; write nothing.",
                cli_help="run the checks and print the result, writing nothing",
            ),
        ),
        tool_order=("id", "imported", "base", "dry_run"),
    ),
    Command(
        path=("task", "add"),
        tool="ddflow_task_add",
        flag_exempt=ANSWER_FLAG_EXEMPT,
        description="Add a task to a phase. ALWAYS set globs to the paths this task will write: "
        "they are what lets two agents work in parallel safely, and an unset glob "
        "means the conflict detector cannot protect you.",
        call=lambda repo, a, agent: _api().task_add(
            repo,
            _api().items.TaskDraft(
                a["id"],
                title=a.get("title", "") or "",
                parent=a.get("parent") or a.get("phase", "") or "",
                needs=a.get("needs", "") or "",
                globs=a.get("globs", "") or "",
                body=a.get("body", "") or "",
                tags=a.get("tags", "") or "",
                priority=None if a.get("priority") is None else int(a["priority"]),
                line=a.get("line", "") or "",
                lines=a.get("lines", "") or "",
                port_of=a.get("port_of", "") or "",
                resources=a.get("resources", "") or "",
                kind=a.get("kind", "") or "",
                readd=bool(a.get("readd")),
                answer=_answer(a),
                allow_unknown_needs=bool(a.get("allow_unknown_needs")),
            ),
            agent=agent,
        ),
        payload=("id", "line", "ports", "port_strategy", "defaulted"),
        params=(
            Param("id", help="Short stable id, e.g. 'P2.T1'.", cli_help="", positional=True),
            Param("title", help="One-line description.", cli_help="", default=""),
            Param("needs", help="Comma-separated ids this task depends on.", cli_help=""),
            Param(
                "globs",
                help="Comma-separated path globs this task writes.",
                cli_help=GLOBS_HELP,
                action=_Globs,
            ),
            Param("tags", help="Comma-separated tags.", cli_help=""),
            Param("body", help="Detail and acceptance criteria.", cli_help=""),
            Param(
                "kind",
                help="Work kind: task (default), doc, research or job (its gate pipeline).",
                cli_help="what kind of work: task (default), doc, research or job. A kind runs "
                "the gate pipeline [gates].kind_pipelines gives it (doc ships without the code "
                "gates), so docs-only work completes without unit_tests",
            ),
            Param(
                "resources",
                help="Resources it runs on: gpu:4,vllm.",
                cli_help="physical resources the work RUNS on, as `ddflow update --resources` "
                "takes them: 'gpu:4,vllm-fleet'",
            ),
            Param(
                "priority",
                type="integer",
                help="Lower is offered first (default 100).",
                cli_help="lower is offered first (default 100; a task tagged dx or a bug fix gets its [schedule] band)",
            ),
            Param(
                "line",
                help="Release line (a [flow.lines] name). Omit for the current one; tasks inherit a phase's.",
                cli_help="release line (default: the current one)",
                default="",
            ),
            Param(
                "readd",
                type="boolean",
                help="File a REMOVED item's id again with this definition. An id still in the queue is always refused -- change that item with ddflow_update.",
                cli_help="file a REMOVED item's id again. An id still in the queue is always refused: change it with `ddflow update`",
            ),
            Param(
                "allow_unknown_needs",
                type="boolean",
                help="Accept needs that name no id in the queue (an id that will exist later, or a repo:ID dependency). Off, an unknown id is refused naming the nearest id.",
                cli_help="accept needs that name an id not in the queue (one that will exist later, or `repo:ID`)",
            ),
            *ANSWER_PARAMS,
            Param(
                "phase",
                help="Owning phase id. Give this OR `parent`.",
                cli_help="owning phase",
                default="",
            ),
            Param(
                "parent",
                help="Owning phase id, or a TASK id (makes this a SUB-TASK with its own globs and needs, run parallel to its siblings). Same field as `phase`.",
                cli_help="owning phase OR task — a task parent makes this a SUB-TASK, which carries its own globs and dependencies like any other task",
                default="",
            ),
            Param(
                "lines",
                help="Release lines a FIX must reach, e.g. '1,2,3': written where [flow].port_strategy says, plus a port task `<id>@<line>` per other line.",
                cli_help="a FIX for several release lines, e.g. 1,2,3: written where [flow].port_strategy says, with a port task <id>@<line> generated for each other line",
                default="",
            ),
            Param(
                "port_of",
                help="Earlier fix this follows up: reuses the lines it reached.",
                cli_help="a FOLLOW-UP to an earlier fix: takes the lines that fix reached, so its own ports carry what this one lands",
                default="",
            ),
        ),
        tool_order=(
            "id",
            "phase",
            "parent",
            "title",
            "needs",
            "globs",
            "body",
            "tags",
            "resources",
            "priority",
            "line",
            "lines",
            "port_of",
            "readd",
            "allow_unknown_needs",
            "relation",
            "check_only",
            "kind",
        ),
    ),
    Command(
        path=("split",),
        summary="split an item into sub-tasks in place, keeping its id and history",
        tool="ddflow_split",
        description="Split an item into sub-tasks IN PLACE when the work turns out to be two things -- the moment you discover it; mid-task discovery is normal. The original keeps its id and history and becomes an umbrella that completes when its children do; closing it and opening two new ones would lose the thread between what was planned and what happened. Children inherit the parent's globs: give each its own afterwards if they write different files, or they cannot run in parallel.",
        call=lambda repo, a, agent: _api().split(
            repo,
            a["id"],
            # The MCP argument is ONE comma-separated string; the CLI takes repeated
            # `--into`, a list. Split the string here rather than in the api, so the api
            # keeps the shape that cannot lose a spec containing a comma in its title.
            into=(
                list(a["into"]) if isinstance(a.get("into"), list) else _into_specs(a.get("into"))
            ),
            globs=a.get("globs", "") or "",
            needs=a.get("needs", "") or "",
            agent=agent,
        ),
        payload=("item", "created"),
        render=L.split_text,
        cli=CliPolicy(shown=(OK,)),
        params=(
            Param("id", help="The item to split.", cli_help="", positional=True),
            Param(
                "into",
                help="2+ 'sub-id=title' pairs by comma; by line if a title has ', x='.",
                cli_help="repeatable: 'sub-id=title', or just 'sub-id'",
                tool_required=True,
                action="append",
                default=[],
            ),
            Param(
                "globs",
                help="Globs for the children (default: inherit).",
                cli_help="globs for the children (default: inherit the parent's); " + GLOBS_HELP,
                action=_Globs,
                default="",
            ),
            Param(
                "needs",
                help="Dependencies for the FIRST child. The others chain from it if you set theirs with ddflow_update.",
                cli_help="dependencies for the FIRST child",
                default="",
            ),
        ),
    ),
    Command(
        path=("resolve",),
        summary="settle a CONTESTED item (rival adds or claims from two clones), on the record",
        tool="ddflow_resolve",
        description="Settle a CONTESTED item: two clones each added the same id with different content, or each claimed it, and a merge brought both in (`ddflow_doctor` names them, `ddflow_show` lists the rivals, `ddflow_next` withholds them). `keep` names the definition (event id or agent) and/or the lease holder to keep; the losing claim is released in the same transaction; a losing DEFINITION comes back in `lost`: re-add it under a new id with `refile_as`, or it stays only in the log. Refused (exit 3) when not contested.",
        call=lambda repo, a, agent: _api().resolve(
            repo, a["id"], keep=a["keep"], refile_as=a.get("refile_as", "") or "", agent=agent
        ),
        payload=("id", "kept_definition", "kept_holder", "lost", "refiled", "released"),
        render=L.resolved_text,
        cli=CliPolicy(shown=(OK,)),
        params=(
            Param("id", help="The contested item.", cli_help="", positional=True),
            Param(
                "keep",
                help="Event id (or a 6+ character prefix), agent, or lease holder to keep.",
                cli_help="the definition's event id (or a 6+ character prefix), or the agent / lease holder, to keep — `ddflow show <id>` lists them",
                required=True,
            ),
            Param(
                "refile_as",
                help="Comma-separated new ids, one per definition NOT kept, in `show` order: each is re-added under its new id in the same transaction.",
                cli_help="re-add each definition NOT kept under these new ids (comma-separated, in `show` order) in the same transaction",
                default="",
            ),
        ),
    ),
    Command(
        path=("update",),
        summary="change the fields of any record (task, phase, bug, lesson, research, decision, memory, session, rule, schedule, trigger ...)",
        tool="ddflow_update",
        description="Change a record's fields; id may be kind:id. MOST IMPORTANT USE: widening `globs` when your "
        "work turns out to touch files outside what you claimed. Do that BEFORE "
        "writing them: the conflict detector and commit hook work from the declared "
        "globs, so an undeclared file is unprotected and the commit is refused.",
        # Typed, and the argv lambda that used to sit here is GONE rather than kept
        # "in case". The `api` branch runs first, so it was unreachable -- a second
        # encoding of the same operation that no test could have caught drifting,
        # because nothing executed it. That is the duplicate-then-drift shape, and
        # keeping a dead fallback is how it starts.
        #
        # `None` means leave alone and `[]` means clear, which is what
        # `_opt(clearable=True)` existed to rebuild after argv flattened both to an
        # empty string. Here the distinction is simply the values themselves.
        call=lambda repo, a, agent: _api().update(
            repo,
            a["id"],
            item_edit(a),
            agent=agent,
        ),
        params=(
            Param("id", help="Item id.", cli_help="", positional=True),
            Param("title", help="New title.", cli_help=""),
            Param("body", help="New detail / acceptance criteria. REPLACES the body.", cli_help=""),
            Param(
                "append_body",
                help="Text to ADD after the item's current body (a blank line between); the original is kept. Use it for a note or a decision instead of re-sending the body.",
                cli_help="ADD this text after the item's current body; the original is kept",
            ),
            Param(
                "needs",
                help="Comma-separated ids it depends on. Pass an EMPTY string to clear them — that is how you break a dependency cycle the loop detector found.",
                cli_help="",
            ),
            Param(
                "add_needs",
                help="",
                cli_help="ADD these comma-separated ids to the item's needs; the rest are kept",
                cli_only=True,
            ),
            Param(
                "remove_needs",
                help="",
                cli_help="REMOVE these comma-separated ids from the item's needs",
                cli_only=True,
            ),
            Param(
                "allow_unknown_needs",
                type="boolean",
                help="Accept needs that name no id in the queue (an id that will exist later, or a repo:ID dependency). Off, an unknown id is refused naming the nearest id.",
                cli_help="accept needs that name an id not in the queue (one that will exist later, or `repo:ID`)",
            ),
            Param("tags", help="Comma-separated tags.", cli_help=""),
            Param(
                "add_tags",
                help="",
                cli_help="ADD these comma-separated tags to the item's tags; the rest are kept",
                cli_only=True,
            ),
            Param(
                "remove_tags",
                help="",
                cli_help="REMOVE these comma-separated tags from the item's tags",
                cli_only=True,
            ),
            Param("line", help="Move it to another release line.", cli_help=""),
            Param(
                "resources",
                help="Physical resources the work RUNS on, beside its files: 'gpu:4,vllm-fleet'. `next` withholds and `claim` refuses while live claims use up the capacity ([schedule] resources). Empty clears.",
                cli_help="",
            ),
            Param(
                "globs",
                help="Path globs this item writes, comma-separated or a JSON array. REPLACES the list (a claimed item's lease too); the result names what it dropped. Empty: none, and a fix task then takes none from its bug.",
                cli_help="REPLACES the item's globs (and a claimed item's lease) with these -- the "
                "whole list, not an addition (see --add-globs); an empty value means none, and a fix "
                "task then takes none from its bug; " + GLOBS_HELP,
                action=_Globs,
            ),
            Param(
                "add_globs",
                help="",
                cli_help="ADD these comma-separated globs to the item's current ones (and a "
                "claimed item's lease); the rest are kept",
                cli_only=True,
                action=_Globs,
            ),
            Param(
                "remove_globs",
                help="",
                cli_help="REMOVE these comma-separated globs from the item's current ones (and "
                "a claimed item's lease)",
                cli_only=True,
                action=_Globs,
            ),
            Param(
                "priority",
                type="integer",
                help="Lower is offered first (default 100).",
                cli_help="",
            ),
            Param(
                "queue",
                type="boolean",
                help="Queue a refused request (FIFO per file).",
                cli_help="keep a refused --globs widening in the first-in-first-out line for its files",
            ),
            Param(
                "landed",
                help="Record work already on main: a commit, or <before>..<after>; verified as ancestors of the base touching the item's globs. For work merged outside `ddflow merge`.",
                cli_help="record the commit (or <before>..<after>) on the base that holds this item's work merged outside `ddflow merge`; refused unless it is on the base and touches the item's globs",
            ),
            Param(
                "landed_paths",
                help="With `--landed`, or alone after a landing is recorded: the item's own paths (globs) inside that commit, for work that landed in a MIXED commit. Verified inside its declared globs and the landing's changed files; the pipeline judges those alone.",
                cli_help="restrict the recorded landing to the item's own paths (comma-separated globs, verified inside the item's declared globs and the landing's changed files), so a commit that also changed code does not force the code pipeline on a docs-only item",
                action=_Globs,
            ),
            Param(
                "parent",
                help="Move the task under this phase (or task); empty makes it top level. Refused for a finished item, a missing parent, or a dependency cycle.",
                cli_help="move the task under this phase or task ('' = top level)",
            ),
            Param(
                "phase",
                help="",
                cli_help="same as --parent",
                cli_only=True,
            ),
            Param(
                "kind",
                help="Work kind: task, doc, research or job (its gate pipeline).",
                cli_help="change the work kind: task, doc, research or job (the gate pipeline [gates].kind_pipelines gives it)",
            ),
            Param(
                "set",
                type="array",
                repeat=True,
                help="field=value items for a record that is not a task: its own fields (lesson why, bug severity, ...) and add_tags / remove_tags / add_globs / remove_globs / add_needs / remove_needs. `id` may be kind:id.",
                cli_help="field=value, repeatable: the record's own fields (lesson why, bug severity ...); the fields each kind has are listed by `ddflow help update`",
            ),
            Param(
                "worktree",
                help="Rebind the item and your live lease to this linked worktree (absolute, or repo-relative) and its branch: the way out of a wrong-tree binding.",
                cli_help="rebind the item (and your live lease on it) to this linked worktree and the branch checked out there -- the way out of a binding to the wrong tree",
            ),
        ),
        flag_exempt={
            "--add-globs": "CLI only: over MCP `globs` replaces the list (tools/list byte budget)",
            "--remove-globs": "CLI only: over MCP `globs` replaces the list (tools/list byte budget)",
            "--add-tags": "CLI only: over MCP `tags` replaces the list (tools/list byte budget)",
            "--remove-tags": "CLI only: over MCP `tags` replaces the list (tools/list byte budget)",
            "--add-needs": "CLI only: over MCP `needs` replaces the list (tools/list byte budget)",
            "--remove-needs": "CLI only: over MCP `needs` replaces the list (tools/list byte budget)",
            "--phase": "CLI only: the same field as `parent` (tools/list byte budget)",
        },
        tool_order=(
            "id",
            "globs",
            "needs",
            "allow_unknown_needs",
            "title",
            "body",
            "append_body",
            "tags",
            "priority",
            "line",
            "resources",
            "queue",
            "landed",
            "landed_paths",
            "parent",
            "kind",
            "set",
            "worktree",
        ),
    ),
)


BY_TOOL = by_tool(COMMANDS)
