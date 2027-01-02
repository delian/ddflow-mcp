"""The export, bisect, tests, precommit and ci commands, declared once.

`surfaces/parsers/` registers their command-line halves and `surfaces/tools/` takes their MCP
entries (D-unify 4, B-uni-cmd-migrate.6i-export). Each tool offers fewer arguments than its
command takes (`tools/list` has a byte budget, and some flags are the operator's, at a
terminal): the command-line-only parameters are `cli_only`, and the flags a tool omits on
purpose are `flag_exempt`, each with its reason.
"""

from __future__ import annotations

import argparse

from ...core.outcome import FAIL, NOTHING, OK
from ..registry import CliPolicy, Command, Param, by_tool
from ..tools._common import _api, _bisect

#: Where `bisect` takes its candidates from when `--glob` is not given (`api.bisect.DEFAULT_GLOB`;
#: `tests/test_declared_export.py` holds the two together).
BISECT_DEFAULT_GLOB = "tests/**/test_*.py"


def _bisect_text(out, a) -> str:
    """`bisect`'s report: the polluters, or why there is nothing to report, then each run."""
    d = out.data
    if d.get("mode") == "members":
        return "\n".join(
            [
                f"victim: {d['victim']}",
                f"changes in the range: {d['candidates'] if d['candidates'] >= 0 else 'unknown'} ({d['probes']} probe run(s))",
                f"{d['state']}: {d['summary']}",
                *(f"  culprit: {n}" for n in d["polluters"]),
                *(f"  context (adds the failing test): {n}" for n in d["context"]),
                *(f"  cleared: {n}" for n in d["cleared"]),
                *(f"  suspect: {n}" for n in d["suspects"]),
            ]
        )
    lines = [f"victim: {d['victim']}", f"candidates before it: {d['candidates']}", ""]
    if d["state"] == "found":
        lines.append("Run before the victim, these make it fail (remove any one and it passes):")
        lines += [f"  {p}" for p in d["polluters"]]
    else:
        lines.append(f"Nothing to report ({d['state']}): {d['summary']}")
        if d["polluters"]:
            lines.append("Smallest set that still fails so far:")
            lines += [f"  {p}" for p in d["polluters"]]
    lines += ["", f"{len(d['runs'])} run(s)"]
    for r in d["runs"]:
        note = f" -- {r['detail']}" if r["detail"] and r["outcome"] != "passed" else ""
        lines.append(f"  {r['outcome']:<13s} {r['tests']:>4d} test(s)  {r['seconds']}s{note}")
    return "\n".join(lines)


_CUT_SHOWN = 8


def _bound_notes(d: dict) -> list[str]:
    """What bounded the selection: the tests cut at the budget, the hubs the import walk did
    not pass, and a change that is only safe as the whole suite."""
    notes: list[str] = []
    if cut := d.get("cut"):
        names = ", ".join(t["path"] for t in cut[:_CUT_SHOWN])
        more = ", ..." if len(cut) > _CUT_SHOWN else ""
        notes.append(f"  ({len(cut)} farther test file(s) cut at the budget: {names}{more})")
    if also := d.get("also_in_ci"):
        notes.append(f"  ({also['text']})")
    if d.get("cut_at_hubs"):
        notes.append(f"  (import walk not continued through hub(s): {', '.join(d['cut_at_hubs'])})")
    if d.get("full_reason"):
        notes.append(f"  WHOLE SUITE: {d['full_reason']}")
    return notes


def _full_suite_lines(d) -> list[str]:
    """The whole-suite command, only behind `--full`, and marked as not the agent's to run."""
    if d["full_suite"]:
        return [f"  MERGE QUEUE / PHASE END ONLY -- do not run this yourself:\n  {d['full_suite']}"]
    if not d.get("full_suite_known"):
        return []  # no whole-suite command is configured: `--full` would show nothing
    return [
        "  (the whole-suite command is for the merge queue and phase end; `ddflow tests --full` shows it)"
    ]


def _tests(repo, a, agent, called_from=None):
    """`tests`: select (the default), run, rerun the failures, or show a stored run. The one
    place the command's shape is decided; the use cases are `api.testrun`."""
    item, base = a.get("item", "") or "", a.get("base", "") or ""
    if a.get("show"):
        return _api().show_run(repo, a["show"], ids=a.get("ids", "") or "", agent=agent)
    if a.get("run") or a.get("failed"):
        return _api().run_tests(
            repo,
            item=item,
            where=called_from,
            base=base,
            agent=agent,
            failed=bool(a.get("failed")),
            record=a.get("record", "") or "",
        )
    return _api().relevant_tests(
        repo,
        flakes=bool(a.get("flakes")),
        full=bool(a.get("full")),
        item=item,
        where=called_from,
        base=base,
        agent=agent,
    )


def _tests_text(out, a) -> str:
    """`tests`: what the change reaches, the command to run it, and the unit_tests gate's mode."""
    d = out.data
    if a.get("run") or a.get("failed") or a.get("show"):
        return d.get("text") or out.reason
    if a.get("flakes") and "flakes_text" in d:
        return d["flakes_text"]
    if out.exit == NOTHING:
        lines = [out.reason]
    else:
        lines = [
            f"{len(d['tests'])} test file(s) reach {len(d['changed'])} changed file(s) since {d['base']}:"
        ]
        lines += [f"  {t['path']}  -- {t['reason']}" for t in d["tests"]]
        lines += _bound_notes(d)
        if d["command"]:
            lines.append(f"\nRun them now, in parallel:\n  {d['command']}")
    g = d.get("unit_tests_gate") or {}
    if g.get("scope") == "selected":
        lines.append(f"\nThe unit_tests gate runs only the selected tests ({g['why']}):")
        lines += [f"  {t['path']}  -- {t['reason']}" for t in g["tests"]]
        lines.append(f"  {g['command']}")
        lines += _full_suite_lines(d) if d["full_suite"] else []
    elif g.get("scope") == "covered":
        lines.append(f"\nThe unit_tests gate runs nothing: {g['why']}")
        lines += _full_suite_lines(d) if d["full_suite"] else []
    elif g:
        lines.append(f"\nThe unit_tests gate runs the whole suite: {g['why']}")
        lines += _full_suite_lines(d)
    elif d.get("full_suite_known"):
        lines.append(
            "\nThe unit_tests gate may run the whole suite; pass --item <id> to see which mode it would use for that item."
        )
        lines += _full_suite_lines(d)
    if d["advice"]:
        lines.append(f"  NOTE: that command {d['advice']}")
    return "\n".join(lines)


_CI_EPILOG = (
    "Taking the WHOLE suite instead of the tests a change reaches (the default,\n"
    "[ci].tests_scope = selected), safest first:\n"
    "  ddflow ci run --ref <item> --full   this run only; records the item's ci gate\n"
    "  ddflow config ci.tests_scope full   every item's ci, until set back (add the local layer for this machine only)\n"
    "  DDFLOW_CI_TESTS_SCOPE=full ddflow   the same knob for one process; the variable is\n"
    "                                      inherited by the tests the suite runs and fails\n"
    "                                      those that expect the default: never export it\n"
    "`ddflow gate run <id> ci` has no per-run flag: use the first line.\n"
    "See docs/guide/contributing.md, 'Running the whole suite in ci'."
)

COMMANDS: tuple[Command, ...] = (
    Command(
        path=("export",),
        tool="ddflow_export",
        summary="documents generated from the log: list, print, enable, disable, --diff, --check, --update",
        description=(
            "Documents from the log (roadmap, bugs, status, worklog, sessions, decisions, rules, "
            "changelog). No doc: list. doc: capped markdown (`truncated`). Writes only with "
            "write=true AND a repo path. action: list|enable|disable|validate (enable names you "
            "and how to stop it)."
        ),
        params=(
            Param(
                "doc",
                help="Kind; omit to list.",
                positional=True,
                nargs="?",
                default="",
                cli_help="the document kind; omit to list the kinds. Or a verb: enable <doc>, disable <doc>, ack, eject <doc>, validate [<doc>]",
            ),
            Param(
                "target",
                positional=True,
                nargs="?",
                default="",
                cli_only=True,
                cli_help="the document, after a verb",
            ),
            Param(
                "path",
                help="Repo path.",
                default="",
                cli_help="enable: the target file (repo-relative)",
            ),
            Param(
                "mode",
                help="enable: whole|region|append.",
                default="",
                cli_help="enable: whole, region or append",
            ),
            Param(
                "local",
                type="boolean",
                cli_only=True,
                cli_help="enable/disable: this machine only",
            ),
            Param(
                "lock",
                type="boolean",
                cli_only=True,
                cli_help="disable: the operator's veto; agents cannot enable it",
            ),
            Param(
                "approval",
                help="An agent: the id of the operator's approval of enabling a locked document (a refusal files the request and names it).",
                cli_help="an agent: the id of the operator's approval for ack, disable --lock, enabling a locked document, --force or --local (a refusal files the request and names it)",
                default="",
            ),
            Param(
                "all",
                type="boolean",
                help="The selected documents.",
                cli_help="act on the selected documents",
            ),
            Param(
                "since",
                help="From YYYY-MM-DD.",
                default="",
                cli_help="entries at or after this date (YYYY-MM-DD or a timestamp prefix)",
            ),
            Param(
                "version",
                help="One release.",
                default="",
                cli_help="one release (the changelog kind: X or vX, or unreleased)",
            ),
            Param("phase", help="One phase.", default="", cli_help="one phase"),
            Param(
                "item",
                help="Bugs item.",
                default="",
                cli_help="one item (the bugs document filters it as a phase)",
            ),
            Param(
                "status", help="e.g. open.", default="", cli_help="one status, e.g. open or fixed"
            ),
            Param("tag", help="One tag.", default="", cli_help="one tag"),
            Param("session", help="One session.", default="", cli_help="one session id"),
            Param(
                "limit",
                type="integer",
                help="At most N.",
                default=0,
                cli_help="at most N entries",
            ),
            Param(
                "max_bytes",
                type="integer",
                help="Max 60000.",
                default=None,
                cli_help="size cap for printing (default [export].max_bytes)",
            ),
            Param(
                "template",
                cli_only=True,
                default="",
                cli_help="render once with this template file; writes nothing",
            ),
            Param(
                "diff",
                type="boolean",
                help="Preview a write.",
                cli_help="show what a write would change",
            ),
            Param(
                "check",
                type="boolean",
                help="Is it fresh.",
                cli_help="exit 1 if the target is not what a write would produce",
            ),
            Param(
                "update",
                type="boolean",
                cli_only=True,
                cli_help="write the configured target (asks on a terminal)",
            ),
            Param(
                "out",
                cli_only=True,
                default="",
                cli_help="write to this repo-relative path instead",
            ),
            Param(
                "force",
                type="boolean",
                cli_only=True,
                cli_help="overwrite a hand-edited or unmarked target",
            ),
            Param(
                "yes",
                type="boolean",
                cli_only=True,
                cli_help="with --update: do not ask on a terminal",
            ),
            Param("action", help="list|enable|disable|validate.", mcp_only=True),
            Param("write", type="boolean", help="Write to path.", mcp_only=True),
        ),
        tool_order=(
            "action",
            "mode",
            "doc",
            "all",
            "since",
            "version",
            "phase",
            "item",
            "status",
            "limit",
            "tag",
            "session",
            "max_bytes",
            "diff",
            "check",
            "write",
            "path",
            "approval",
        ),
        flag_exempt={
            "--update": "MCP writes with write=true plus a repo-relative path",
            "--out": "MCP: write=true plus path (the same path-safety rules)",
            "--force": "overriding hand-edit protection is the operator's; an agent runs the CLI with --force --approval ID (export.force, a person's approval; tools/list byte budget)",
            "--template": "an agent never feeds the renderer an arbitrary file",
            "--lock": "the operator's veto: a person at a terminal locks a document",
            "--local": "a per-machine selection is the operator's; an agent runs the CLI with --local --approval ID (export.machine, a person's approval)",
            "--yes": "answers the terminal confirmation, which MCP has none of",
        },
        call=lambda repo, a, agent, called_from=None: _api().export_tool(
            repo, a, agent, called_from
        ),
        payload="",
        wants_called_from=True,
    ),
    Command(
        path=("bisect",),
        tool="ddflow_bisect",
        summary="find which earlier test file makes a test fail only in full-suite order (exit 0 = found, 2 = nothing to report)",
        description=(
            "Which earlier test file makes `victim` fail only in full-suite order? Delta-debugs the files before it, running `cmd` many times. Exit 2: nothing to report."
        ),
        params=(
            Param(
                "victim",
                help="Failing test id.",
                positional=True,
                required=True,
                cli_help="the test that fails only after others ran (a test id)",
            ),
            Param(
                "cmd",
                help="Test command; {tests} = the list.",
                required=True,
                cli_help="a command that runs a list of tests and exits non-zero on failure, with {tests} where the list goes, e.g. 'pytest -q {tests}'",
            ),
            Param(
                "candidates",
                help="Comma-separated files in run order.",
                default="",
                cli_help="comma-separated files, in run order",
            ),
            Param(
                "glob",
                cli_only=True,
                default="",
                cli_help=f"where candidates come from (default {BISECT_DEFAULT_GLOB})",
            ),
            Param(
                "timeout",
                type="integer",
                help="Seconds per run (600).",
                default=600,
                cli_type=float,
                cli_help="seconds per run (default 600)",
            ),
            Param(
                "repeat",
                type="integer",
                cli_only=True,
                default=1,
                cli_help="runs per probe; any failure counts",
            ),
            Param(
                "max_runs",
                type="integer",
                cli_only=True,
                default=200,
                cli_help="stop after this many runs",
            ),
            Param(
                "members",
                cli_only=True,
                default="",
                cli_help="BASE..HEAD: which change in that range makes the test(s) fail (comma-separated ids)",
            ),
        ),
        tool_order=("victim", "cmd", "candidates", "timeout"),
        flag_exempt={
            "--glob": "where candidates come from stays the default tests/**/test_*.py over MCP; an agent names `candidates` when the suite lives elsewhere (tools/list byte budget)",
            "--repeat": "re-running each probe is a terminal-side choice for a flaky pollution (tools/list byte budget)",
            "--max-runs": "the run budget is the operator's, set at a terminal; the default 200 bounds an agent's call (tools/list byte budget)",
            "--members": "the member search runs tests per subset for minutes and is started by ddflow itself or at a terminal (tools/list byte budget)",
        },
        call=_bisect,
        payload=(
            "state",
            "victim",
            "polluters",
            "candidates",
            "summary",
            "runs",
            "mode",
            "cleared",
            "suspects",
            "context",
            "probes",
        ),
        render=_bisect_text,
    ),
    Command(
        path=("tests",),
        tool="ddflow_tests",
        summary="the tests your change reaches, and a parallel command to run them (exit 2 = none)",
        description=(
            "AFTER EACH CHANGE: `run` the tests your change reaches; without it, list them and their command. Never a pass: the whole suite runs before merge."
        ),
        params=(
            Param(
                "item",
                help="The item whose worktree and base to use.",
                default="",
                cli_help="an item id: use its worktree and base",
            ),
            Param(
                "base",
                help="Compare against this ref instead of the item's base.",
                default="",
                cli_help="compare against this ref (default: the base)",
            ),
            Param(
                "full",
                type="boolean",
                cli_only=True,
                cli_help="also show the whole-suite command (merge queue and phase end only; agents run the selected tests)",
            ),
            Param(
                "flakes",
                type="boolean",
                cli_only=True,
                cli_help="show the flake log instead: every test that failed and then passed on the same tree through ddflow on this machine (.ddflow/local/flakes.jsonl)",
            ),
            Param(
                "run",
                type="boolean",
                help="Run them.",
                default=False,
                cli_help="run the tests the change reaches (else the configured command) and print only the failures",
            ),
            Param(
                "failed",
                type="boolean",
                help="Rerun the failures.",
                default=False,
                cli_help="rerun only the tests that failed in the last run, with their output",
            ),
            Param(
                "show",
                help="A run's detail.",
                default="",
                cli_help="a run id: print its stored failures and output, running nothing",
            ),
            Param(
                "ids",
                help="`show`: which tests.",
                default="",
                cli_help="with --show: the test ids whose output to print, comma-separated",
            ),
            Param(
                "record",
                default="",
                cli_only=True,
                cli_help="(set by ddflow itself) the id a detached run stores its result under",
            ),
        ),
        flag_exempt={
            "--record": "set by ddflow for the run it detaches, never by an agent",
            "--full": "the whole-suite command is the merge queue's, never an agent's (tools/list byte budget)",
            "--flakes": "the flake log is machine-local history for the operator's terminal; an agent reads `failed_tests` in the gate evidence (tools/list byte budget)",
        },
        call=_tests,
        payload="",
        render=_tests_text,
        # A failing run's answer is its result, not an error line.
        cli=CliPolicy(
            shown=lambda out: (
                out.exit in (OK, NOTHING) or (out.kind == "tests.run" and out.exit == FAIL)
            )
        ),
        # Without `item`, the diff is the caller's own checkout -- the worktree it is
        # standing in, not the primary the server was started on.
        wants_called_from=True,
    ),
    Command(
        path=("precommit",),
        tool="ddflow_precommit",
        summary="propose a .pre-commit-config.yaml for this repository's stacks (writes nothing without --write)",
        description=(
            "A .pre-commit-config.yaml proposed for THIS repository: its stacks (Python, shell, Docker, JS, Go, Rust; YAML/TOML/JSON checks) mapped to pinned hooks, plus ddflow's check-commit and check-msg as local hooks, so pre-commit owns .git/hooks/ (remove ddflow's own first; the body names them). Proposes; installs nothing. `write` creates the file, REFUSED (exit 3) when one exists. The body names missing programs. Installing pre-commit is the operator's call."
        ),
        params=(
            Param(
                "ddflow_cmd",
                help="How the local hooks reach ddflow (default `ddflow` on PATH).",
                default="ddflow",
                cli_help="how the proposed local hooks reach ddflow (default: `ddflow` on PATH)",
            ),
            Param(
                "write",
                type="boolean",
                help="Create the file; never replaces an existing one.",
                cli_help="create .pre-commit-config.yaml; an existing one is never replaced (exit 3)",
            ),
        ),
        call=lambda repo, a, agent, called_from=None: _api().precommit(
            repo,
            where=called_from,
            # Absent means the default; an empty string is passed on, and refused, as on
            # the CLI.
            ddflow_cmd="ddflow" if a.get("ddflow_cmd") is None else a["ddflow_cmd"],
            write=bool(a.get("write")),
            agent=agent,
        ),
        payload="",
        # The proposal is for the checkout the caller stands in, not the primary.
        wants_called_from=True,
    ),
    Command(
        path=("ci",),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_CI_EPILOG,
        tool="ddflow_ci",
        summary="the CI parity gate: run the pre-push checks on the merge result",
        description="CI parity: the pre-push checks on the branch merged with the base (run) or what would run (status).",
        params=(
            Param(
                "verb",
                positional=True,
                nargs="?",
                default="status",
                choices=("run", "status", "record", "failed-first", "log", "deferred"),
                cli_only=True,
                cli_help="run: check the merge result; status (default): what would run, and whether it can; failed-first: the tests the next run of the item puts first; log: the newest kept full-output logs of the item; deferred: the merges awaiting the scheduled whole-suite run (--run runs it now)",
            ),
            Param(
                "ref",
                help="Commit to check (run); the item whose output logs to list (log).",
                default="",
                cli_help="run: the commit or item id (default: HEAD here); log: the item (default: the one you hold)",
            ),
            Param(
                "base",
                help="Branch merged in first (run).",
                default="",
                cli_help="run: merge this branch in first (default [ci].base)",
            ),
            Param(
                "command",
                help="Override [ci].command (run).",
                default="",
                cli_help="run: use this instead of [ci].command",
            ),
            Param(
                "full",
                help="Whole suite (run).",
                type="boolean",
                cli_help="run: the whole test suite, not only the tests the change reaches",
            ),
            Param(
                "stage",
                cli_only=True,
                default="pre-push",
                cli_help="record: gate | merge | pre-push | schedule",
            ),
            Param(
                "result",
                cli_only=True,
                default="",
                choices=("passed", "failed"),
                cli_help="record: how it went",
            ),
            Param(
                "report",
                cli_only=True,
                default="",
                cli_help="record: file with the pre-commit output, parsed for the failing checks",
            ),
            Param("sha", cli_only=True, default="", cli_help="record: the commit that was checked"),
            Param(
                "timeout",
                type="integer",
                help="run: seconds this run may take (at most [gates].max_run_timeout_s).",
                cli_help="run: seconds this run may take instead of [ci].timeout_s (at most [gates].max_run_timeout_s)",
            ),
            Param(
                "run",
                type="boolean",
                cli_only=True,
                cli_help="deferred: run the scheduled whole-suite run now instead of only listing what awaits it",
            ),
            Param(
                "list_guards",
                type="boolean",
                cli_only=True,
                cli_help="print the guard tier a selected run takes for every item: each test file, what it cost, why it is in, and what the budget left out",
            ),
            Param(
                "action",
                help="run | status (default) | failed-first | log | deferred (full runs the deferred suite now).",
                mcp_only=True,
            ),
        ),
        tool_order=("action", "ref", "base", "command", "full", "timeout"),
        flag_exempt={
            "--stage": "`ci record` is for the pre-push hook script, which has a shell and no MCP session",
            "--result": "`ci record`: see --stage",
            "--run": "`ci deferred`: over MCP the same run is action=deferred with full=true",
            "--report": "`ci record`: see --stage",
            "--sha": "`ci record`: see --stage",
            "--list-guards": "the guard tier is read at a terminal (tools/list byte budget); an agent reads `guard_tier` in the ci gate evidence",
        },
        call=lambda repo, a, agent, called_from=None: _api().ci_tool(
            repo,
            called_from=called_from,
            action=a.get("action", "status") or "status",
            ref=a.get("ref", "") or "",
            base=a.get("base", "") or "",
            command=a.get("command", "") or "",
            full=bool(a.get("full")),
            timeout_s=a.get("timeout"),
            agent=agent,
        ),
        payload="",
        wants_called_from=True,
    ),
)

BY_TOOL = by_tool(COMMANDS)
