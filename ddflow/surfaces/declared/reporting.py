"""The reporting commands, declared once: replay, recover, progress, loops, cleanup, rebuild,
render, board, show, status and history, with the tools they have.

`surfaces/parsers/` registers their command-line halves and `surfaces/tools/` takes their MCP
entries (D-unify 4, B-uni-cmd-migrate.6d-reporting). `doctor` is declared with the setup
commands (`declared/setup.py`); `identify` has no command line and stays a hand-written tool.
"""

from __future__ import annotations

import argparse
import importlib

from ...core import outcome as O
from ...core.defaults import DEFAULT_RENDER_DIR
from ...core.resources import FIELDS as RES_FIELDS
from ...views.output_caps import cut_text as _cut_text
from ...views.output_caps import footer_of as _footer_of
from ...views.output_caps import from_args as _cap
from ...views.output_caps import status_args as _status_args
from ..argtypes import _positive_int
from ..registry import Command, Param, by_tool
from ..render import emit_json
from ..tools._common import _api
from .capflags import capped

_CLEANUP_EPILOG = (
    "Each ddflow worktree, branch and ci scratch tree is classified:\n"
    "  merged        fully on the base (or only a landed item's merge/pin leftovers): safe to remove\n"
    "  unmerged      commits nobody landed; for a DONE item --apply merges them, else you decide\n"
    "  dirty         uncommitted edits: they exist nowhere else, so --apply leaves them\n"
    "  unreadable    git could not measure it: never removed on a guess\n"
    "  held          a live lease holds it: an agent is working there\n"
    "  adopted       an agent harness's own tree: the harness removes it\n"
    "  stranded      a removed item whose holder still has its lease and branch\n"
    "  scratch       a ci run's leftover tree: pruned once its owner process is gone\n"
    "  orphan        a tree no item claims, fully merged\n"
    "  stale_branch  a merged ddflow branch with no tree\n"
    "Without --apply nothing changes. --apply removes the merged trees and merged branches,\n"
    "lands the unmerged commits of items the queue calls done, and prunes dead scratch trees; it\n"
    "re-checks every lease under the log lock and never touches a dirty tree, a held or an\n"
    "unreadable one.\n"
    "A tree --apply leaves alone (uncommitted or untracked files, unmerged commits, submodules, a\n"
    "lock, a broken link to the repository, an unfinished merge or rebase) is listed with what\n"
    "it holds and the call that removes it:\n"
    "  ddflow cleanup --item <id>            that one tree: what it holds; changes nothing\n"
    "  ddflow cleanup --item <id> --force    move the tree into the salvage folder\n"
    "  ddflow cleanup --force                the same for every tree an agent may force\n"
    "--force deletes nothing: it MOVES the whole tree, with one rename, to\n"
    ".ddflow/local/salvage/<tree>-<time>/ (tree/, git's own directory for it as gitdir/, a ref on\n"
    "its commit, MANIFEST.json) and prints the path; [worktree].salvage_dir names another place.\n"
    "A branch with unmerged commits is kept. An agent forces by itself when the item is done,\n"
    "abandoned or removed; any other tree (an OPEN item's, or no item's) needs the operator:\n"
    "--force --approval request files the question, they answer in chat, then\n"
    "--force --approval <id>. A tree a live lease holds, one a live process works in, an adopted\n"
    "one and one with another worktree nested inside stay, whatever is passed.\n"
    "Salvage folders are listed with their age; --apply removes one older than\n"
    "[worktree].salvage_keep_days (default 30; 0 keeps them all).\n"
    "--tmp lists what ended lanes left in their temp folders (test runs, ci scratch trees) with\n"
    "its size, and what stays and why; --tmp --apply removes it. Plain --apply removes no test run.\n"
    "With --tmp, --item names one lane's folder.\n"
    "See docs/guide/parallelism.md, 'What `ddflow cleanup` reports and does', and\n"
    "docs/guide/tmp.md, 'What ended lanes left'."
)


def _show(repo, a, agent):
    """`show`: one record, several, or (over MCP) one item's completion report."""
    ids, compact = list(a.get("ids") or []), bool(a.get("compact"))
    if a.get("report"):
        if stray := [f"`{name}`" for name, given in (("ids", ids), ("compact", compact)) if given]:
            return O.refused(
                "show",
                f"`report` is the completion report of `id` alone, not with {' and '.join(stray)}: "
                "ask for the reports with one call per id",
                item=None,
            )
        return _api().show_report(repo, a["id"], agent=agent, brief=bool(a.get("brief")))
    history = bool(a.get("history"))
    if ids or compact:
        return _api().show_many(
            repo, [a["id"], *ids], agent=agent, history=history, compact=compact
        )
    return _api().show(repo, a["id"], agent=agent, history=history)


def cleanup_payload(data: dict) -> tuple[str, ...]:
    """Select the scoped receipt or the existing sweep report on both surfaces."""
    if "lanes" in data:
        return (
            "root",
            "lanes",
            "removed",
            "bytes",
            "measured",
            "whole",
            "may_go",
            "removed_count",
            "cut",
            "unknown",
        )
    if "item" in data:
        return ("item", "performed", "trees") if "trees" in data else ("item", "performed")
    if data.get("forced"):  # a forced sweep: what went and, for each kept tree, its next call
        return "trees", "stale_branches", "orphan_blobs", "salvage", "performed", "forced"
    return "trees", "stale_branches", "orphan_blobs", "salvage"


def _text(out, a) -> str:
    # `digest --ask <id>` with no such entry is `nothing`: its data carries no `text`, so
    # fall back to the reason that names the miss (a `KeyError` here would mask it).
    return out.data.get("text") or out.reason


#: What `digest` sends: the queue, and unless `--queue` what stands below it.
_DIGEST_QUEUE = ("headline", "operator", "lead", "entries", "gaps", "notes")
_DIGEST_AWAY = ("start", "end", "over", "window", "parts", "unreadable", "not_shown")
_DIGEST_BELOW = ("since", "phases", "phase_notes", "next", "held", "sections")


def _status_handler(a, c):
    """`cmd_status` with the `--by-tag` mode: the same sections plus the per-value one.

    `cmd_status` in `surfaces/commands/reporting.py` stays this command's own handler for
    the default mode, so that unchanged. With `--by-tag` the same sections print from ONE
    `status` call (which folded the log once, B-gap-log-scale) followed by the per-value
    lines the API put in `_render['by_tag_lines']` — so the two never disagree (B37).
    """
    from ..commands.reporting import _status_body, cmd_status

    by = getattr(a, "by_tag", "") or ""
    if not by:
        return cmd_status(a, c)
    out = _api().status(c.repo, agent=c.requested_agent, by_tag=by, **_status_args(c.repo, a))
    out = _cap(c.repo, out, "status", a, wire=c.json)
    if c.json:
        emit_json(out.body())
        return out.exit
    d = out.data
    r = d["_render"]
    lines = _status_body(d, r, by_tag_lines=tuple(r.get("by_tag_lines") or ()))
    print(_cut_text(c.repo, "\n".join(lines), "status", a, footer=_footer_of(out)))
    return out.exit


def _recover_call(repo, a, agent):
    """`recover`: the sweep or plan, or with `--adopt` one expired lease taken over."""
    if a.get("adopt"):
        if a.get("plan") or a.get("apply") or a.get("all"):
            return O.refused(
                "recover.adopt",
                "--adopt takes over one lease and does nothing else: drop --plan, --apply and --all",
            )
        return importlib.import_module("ddflow.api.recover_adopt").adopt(
            repo, a.get("item", "") or "", reason=a.get("reason", "") or "", agent=agent
        )
    return _cap(
        repo,
        _api().recover(
            repo,
            item=a.get("item", "") or "",
            apply=bool(a.get("apply")),
            all=bool(a.get("all")),
            plan=bool(a.get("plan")),
            agent=agent,
            owners=a.get("owners", "") or "",
        ),
        "recover",
        a,
    )


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("replay",),
        tool="ddflow_replay",
        summary="reconstruct the decision history from the log",
        description=(
            "Reconstruct the project's whole decision history from the log: every "
            "operator prompt in order, every architectural decision, every research "
            "verdict, every lesson, and the shape of the queue. This is what rebuilds "
            "the project if the code is lost — it reproduces the DECISIONS, not the "
            "bytes."
        ),
        params=(
            Param("out", help="Write a recovery kit to this directory.", default="", cli_help=""),
            Param(
                "verify",
                type="boolean",
                help="Re-resolve every recorded commit sha against this repository and report the ones that are gone: a reconstruction citing unresolvable shas is a narrative, not a record.",
                cli_help="",
            ),
        ),
        call=lambda repo, a, agent: _api().replay(
            repo, out_dir=a.get("out", "") or "", verify=bool(a.get("verify")), agent=agent
        ),
        payload="text",
        prose=True,
        prose_reason="the reconstruction narrative; the whole output is the deliverable",
        kind="replay",
    ),
    Command(
        path=("recover",),
        tool="ddflow_recover",
        summary="find crashed agents' work; --all --plan triages it (exit 2 = nothing)",
        description=(
            "Find work left behind by a crashed agent: expired leases, orphaned "
            "worktrees, items stuck running. Reports what each worktree contains and "
            "never deletes anything. With --all --plan this is the recovery plan: the "
            "pure triage over the lease sweep, orphaned gate-run markers, unended jobs "
            "and queue entries a dead integrator left running. Each item gets one "
            "action, classed SAFE_AUTO (idempotent, loses nothing), PROPOSE (shown, "
            "never done: the exact command) or OPERATOR (a person decides). --apply "
            "runs only SAFE_AUTO and refuses while the kill switch "
            "(.ddflow/local/recovery.stop) is on. Run --all --plan at the start of any "
            "session that follows an interruption."
        ),
        params=(
            Param("item", help="Restrict to one item.", default="", cli_help=""),
            Param(
                "apply",
                type="boolean",
                help="Act on the advice: release the leases and remove the worktrees reported as holding nothing. Only a tree MEASURED as holding no work is touched. With --all: run the plan's SAFE_AUTO actions (gate `unavailable` and job end records, requeue), never PROPOSE or OPERATOR. Only your own lanes unless --owners any.",
                cli_help="",
            ),
            Param(
                "all",
                type="boolean",
                help="Sweep beyond leases: dead gate runs, unended jobs, orphaned merge-queue entries.",
                cli_help="",
            ),
            Param(
                "plan",
                type="boolean",
                help="The triage, dry run: per item the class (SAFE_AUTO/PROPOSE/OPERATOR), the evidence, the exact command and the recovery attempt count. --json emits it as rows.",
                cli_help="",
            ),
            Param(
                "owners",
                help="With --apply: own (default) or any agent's lanes; skipped ones are named.",
                default="",
                cli_help="",
            ),
            Param(
                "adopt",
                type="boolean",
                help="Take over the EXPIRED lease of --item without a force flag or an approval, when its tree is measured to hold no uncommitted file (committed work stays on its branch). Needs --reason; records who took over, from whom and why. A live lease, an unmeasurable tree or uncommitted work refuses.",
                cli_help="",
            ),
            Param(
                "reason",
                help="With --adopt: why the lease is taken over (recorded in the lease note).",
                default="",
                cli_help="",
            ),
            *capped(True),
        ),
        call=_recover_call,
        payload="found",
    ),
    Command(
        path=("progress",),
        tool="ddflow_progress",
        summary="work actually done, aggregated from the log",
        description=(
            "What work has ACTUALLY been done, aggregated from the event log: attempts "
            "per item, wall-clock held, gate runs, commits produced, and who did them. "
            "Use it to answer 'how much effort has gone into this' and to see an item's "
            "full gate history including the outcomes that were not passes."
        ),
        params=(
            Param(
                "id",
                help="One item, with its per-attempt detail.",
                positional=True,
                nargs="?",
                default="",
                cli_help="",
            ),
            Param(
                "limit",
                type="integer",
                help="Rows returned, most effort first (default 25; 0 = all).",
                mcp_only=True,
            ),
        ),
        call=lambda repo, a, agent: _api().progress(repo, a.get("id", "") or ""),
        # The pre-migration body was the ROW ARRAY. Preserved exactly.
        payload="rows",
    ),
    Command(
        path=("loops",),
        tool="ddflow_loops",
        summary="circular references and runtime loops (exit 2 = none)",
        description=(
            "Detect circular references and runtime loops: dependency cycles, an item "
            "claimed and given up over and over, a gate whose verdict keeps flipping, "
            "a gate failing again with identical output (repeated_failure), "
            "work completed and reopened repeatedly, duplicate items writing the same "
            "files, and a queue where events keep arriving but nothing advances. "
            "CALL THIS WHEN WORK FEELS REPETITIVE: stop and re-plan rather than retry "
            "the same thing. [] when nothing is wrong."
        ),
        params=(),
        call=lambda repo, a, agent: _api().loops(repo),
        # The pre-migration body was the findings ARRAY. Preserved exactly.
        payload="findings",
    ),
    Command(
        path=("cleanup",),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_CLEANUP_EPILOG,
        tool="ddflow_cleanup",
        summary="classify ddflow worktrees/branches; --apply lands the safe ones, --force the rest",
        # Every byte here is in tools/list at session start, which has no room left
        # (tests/test_session_start_budget.py): the report itself names each next call.
        description=("Report trees and branches; apply removes the safe, force salvages the rest."),
        params=(
            Param(
                "apply",
                type="boolean",
                help="Do it.",
                cli_help="perform the safe actions listed below (default: report only)",
            ),
            Param(
                "item",
                help="One item's tree.",
                cli_help="only this item's worktree (or the directory name of a tree no item claims): alone, what it holds; with --apply, dispose a finished item's clean tree",
            ),
            Param(
                "force",
                type="boolean",
                help="Salvage.",
                cli_help="remove trees --apply leaves alone by moving each whole into .ddflow/local/salvage/",
                listed_in_family=False,
            ),
            Param(
                "approval",
                help="'request', then the id.",
                cli_help="with --item --force on an OPEN item's tree: 'request' asks the operator in chat; then the approval id they answered",
                listed_in_family=False,
            ),
            Param(
                "tmp",
                type="boolean",
                help="Lane temp.",
                cli_help="what ended lanes left in their temp folders instead: list it, with --apply remove it",
                listed_in_family=False,
            ),
        ),
        call=lambda repo, a, agent, called_from=None: _api().cleanup(
            repo,
            apply=bool(a.get("apply")),
            item=a.get("item"),
            force=bool(a.get("force")),
            approval=a.get("approval") or "",
            tmp=bool(a.get("tmp")),
            called_from=called_from,
            agent=agent,
        ),
        wants_called_from=True,
        payload=cleanup_payload,
    ),
    Command(
        path=("rebuild",),
        tool="ddflow_rebuild",
        summary="re-derive the index from the log",
        description=(
            "Re-derive the search index from the event log. The index is a "
            "disposable cache; this is never a data-loss operation."
        ),
        params=(),
        call=lambda repo, a, agent: _api().rebuild(repo, agent=agent),
        payload=("events", "items"),
    ),
    Command(
        path=("render",),
        tool="ddflow_render",
        summary="regenerate the human-readable views",
        description=(
            "Regenerate the human-readable markdown views (queue, lessons, the "
            "one-paragraph lessons summary, research) under docs/ddflow/."
        ),
        params=(
            Param(
                "out",
                help="Directory for the generated views (default: docs/ddflow).",
                default=DEFAULT_RENDER_DIR,
                cli_help="",
            ),
            Param(
                "show",
                help="Print ONE view instead of writing files: lessons, lessons-summary, research, or board. This is what the ddflow:// resources are served from.",
                default="",
                cli_help="print ONE view to stdout instead of writing files: lessons, lessons-summary, research, board",
            ),
        ),
        call=lambda repo, a, agent: _api().render(
            repo,
            show=a.get("show", "") or "",
            out_dir=a.get("out") or _api().DEFAULT_RENDER_DIR,
            agent=agent,
        ),
        # Two shapes, both pre-existing: `--show` returned the DOCUMENT and without it
        # the answer was the list of files written. A predicate, because which one it
        # is cannot be known until the call.
        payload=lambda a: "text" if a.get("show") else ("files",),
        prose=lambda a: bool(a.get("show")),
        prose_reason="with --show it returns the rendered view itself, to read or commit",
        kind="render",
    ),
    Command(
        path=("board",),
        tool="ddflow_board",
        description="The whole work queue as a readable board, with the critical path.",
        params=(
            Param("phase", help="Restrict to one phase.", default="", cli_help=""),
            *capped(False),
        ),
        call=lambda repo, a, agent: _cap(
            repo, _api().board(repo, phase=a.get("phase", "") or "", agent=agent), "board", a
        ),
        payload="text",
        prose=True,
        prose_reason="a rendered markdown board, meant to be shown or committed as-is",
        kind="board",
    ),
    Command(
        path=("show",),
        tool="ddflow_show",
        description=(
            "Everything known about one item (state, needs, globs, lease, worktree, every gate's "
            "outcome with evidence), or one bug, research note, decision, lesson, memory or rule. "
            "Check your work with it before ddflow_complete."
        ),
        params=(
            Param(
                "id",
                help="Item, bug or other record id.",
                positional=True,
                required=True,
                cli_help="",
            ),
            Param(
                "ids",
                type="array",
                help="More ids (one queue load).",
                positional=True,
                nargs="*",
                default=[],
                metavar="ID",
                cli_help="more ids, read from the same single load of the queue",
            ),
            Param(
                "compact",
                type="boolean",
                help="One row per id.",
                default=False,
                cli_help="one line per id: state, phase, needs, holder, gate step",
            ),
            Param(
                "history",
                type="boolean",
                help="List every correction of the record, in order.",
                default=False,
                cli_only=True,
                cli_help="list every correction of the record, in order (default: the latest per field)",
            ),
            Param(
                "report",
                type="boolean",
                help="Its completion report.",
                default=False,
                mcp_only=True,
            ),
            Param(
                "brief",
                type="boolean",
                help="With report: the 8-line form.",
                default=False,
                mcp_only=True,
            ),
        ),
        call=_show,
        payload="item",
        flag_exempt={
            "--history": (
                "CLI text view only: the MCP show body always carries every correction in "
                "`corrections`, so nothing is withheld"
            )
        },
    ),
    Command(
        path=("status",),
        tool="ddflow_status",
        summary="one answer to 'what is the state of this project?'",
        description=(
            "The state of the whole project in one answer: how many tasks are done and "
            "which, what is in flight and who holds it, what is ready to start, what is "
            "blocked, how many agent-hours and commits went in, and whether anything is "
            "looping or waiting to be recovered. This is the tool for 'what is the "
            "status of this project?' and 'what has been completed?'. ``by_tag`` "
            "(``--by-tag KEY``) adds per-value counts for a label namespace."
        ),
        handler=_status_handler,
        params=(
            Param(
                "by_tag",
                help=(
                    "Group the live items by this label namespace (e.g. 'wave' or 'track'): "
                    "per value the state counts and the dependencies blocking most items."
                ),
                default="",
                cli_help=(
                    "also print per-value counts for this label namespace, e.g. wave or "
                    "track, with the top blockers per value"
                ),
            ),
            *capped(False),
        ),
        call=lambda repo, a, agent: _cap(
            repo,
            _api().status(
                repo, agent=agent, by_tag=a.get("by_tag", "") or "", **_status_args(repo, a)
            ),
            "status",
            a,
        ),
        # The whole object. `_render` is stripped by `Outcome.body`.
        payload="",
    ),
    Command(
        path=("history",),
        tool="ddflow_history",
        summary="one timeline of everything that happened (exit 2 = nothing)",
        description=(
            "ONE timeline of everything that happened: claims, releases, gates, bugs, "
            "decisions, lessons, completions. Other views say what is true now; this says "
            "how it got that way.\n\n"
            "Filter with `item` (one task's life), `kind` (a family: 'gate', "
            "'lease.acquired', 'decision,bug'), `since`, `by_agent`. Exit 2 means nothing "
            "matched: an answer, not a failure."
        ),
        params=(
            Param(
                "item",
                help="Restrict to one item's timeline.",
                default="",
                cli_help="restrict to one item",
            ),
            Param(
                "positional_item",
                positional=True,
                nargs="?",
                default="",
                metavar="ITEM",
                cli_only=True,
                cli_help="restrict to one item (alias for --item)",
            ),
            Param(
                "kind",
                help="Comma-separated event kinds or families: 'gate', 'lease.acquired', 'decision,bug'.",
                default="",
                cli_help="comma-separated event kinds or families: 'gate', 'lease.acquired', 'decision,bug'",
            ),
            Param(
                "since",
                help="ISO timestamp lower bound.",
                default="",
                cli_help="ISO timestamp lower bound",
            ),
            Param(
                "limit",
                type="integer",
                help="Most recent N entries (default 40).",
                default=40,
                cli_help="",
            ),
            Param(
                "by_agent",
                flag="--by-agent",
                additional_flags=("--agent",),
                metavar="LOG_AGENT",
                help="Only this agent's events.",
                default="",
                cli_help="only this agent's shard",
            ),
            Param(
                "tail",
                type="integer",
                help="Last N entries, oldest first (overrides limit).",
                default=0,
                cli_type=_positive_int,
                cli_help="the last N events, oldest first",
            ),
        ),
        tool_order=("item", "kind", "since", "limit", "tail", "by_agent"),
        call=lambda repo, a, agent: _api().history(
            repo,
            item=a.get("item", "") or "",
            kind=a.get("kind", "") or "",
            since=a.get("since", "") or "",
            limit=int(a.get("limit") or 40),
            agent=agent,
            by_agent=a.get("by_agent", "") or "",
            tail=int(a.get("tail") or 0),
        ),
        payload=("total", "shown", "events"),
    ),
    Command(
        path=("digest",),
        tool="ddflow_digest",
        tier="all",
        family="ddflow_view",
        action="digest",
        wire_shape=(["digest"], {}),
        help_group="Reading the queue",
        summary="what waits for the operator, oldest and most urgent first, with how to answer each",
        description=(
            "What waits on the operator: approvals, questions, DECIDE tasks, proposed decisions, "
            "red main, credentials; ranked, each with its default and answer command. `ask=<id>`: "
            "the exact question to put to them. Read-only."
        ),
        params=(
            Param(
                "ask",
                help="One entry id (kind:key): its question for the operator.",
                default="",
                cli_help="one entry id (kind:key): print the exact question to put to the operator",
            ),
            Param(
                "all",
                type="boolean",
                help="Also what a lead can do.",
                default=False,
                cli_help="also list what a lead can do without the operator; with --away, the whole report",
            ),
            Param(
                "queue",
                type="boolean",
                help="Only the queue: fast, exit 2 when empty.",
                default=False,
                cli_help="print only what waits: fast, and exit 2 when nothing does",
            ),
            Param(
                "since",
                help="Window of what happened, e.g. 3h (default: [delta].since).",
                default="",
                cli_help="what happened since: 90m, 24h or a date (default: [delta].since)",
            ),
            Param(
                "away",
                type="boolean",
                help="The last away window instead: shipped, decided for you, not done.",
                default=False,
                cli_help="report on the last away window instead (or on --since): what was shipped, what waits for you, what was decided without you, what is not done",
            ),
        ),
        call=lambda repo, a, agent: _api().reporting.digest_queue(
            repo,
            ask=a.get("ask", "") or "",
            every=bool(a.get("all")),
            only_queue=bool(a.get("queue")),
            since=a.get("since", "") or "",
            away=bool(a.get("away")),
            agent=agent,
        ),
        payload=lambda data: (
            _DIGEST_AWAY
            if "parts" in data
            else ("id", "entries", "input")
            if "input" in data
            else (*_DIGEST_QUEUE, *(_DIGEST_BELOW if "phases" in data else ()))
        ),
        render=_text,
        kind="digest",
    ),
    Command(
        path=("resources",),
        tool="ddflow_resources",
        tier="all",
        family="ddflow_view",
        action="resources",
        wire_shape=(["resources", "--json"], {}),
        help_group="Reading the queue",
        summary="host capacity now: cpu, memory, pressure, disk, inodes, pids (null = unknown)",
        description="Host capacity now: cpu, memory, pressure, disk, inodes, pids; null is unknown.",
        params=(),
        call=lambda repo, a, agent: _api().reporting.resources(repo, agent=agent),
        payload=(*RES_FIELDS, "level", "signal", "hint", "filesystems", "reasons"),
        render=lambda out, a: out.data["text"],
    ),
)

BY_TOOL = by_tool(COMMANDS)
