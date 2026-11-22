"""`ddflow roadmap review`: the periodic review of the work queue, declared once.

One action of the existing `ddflow_view` family on MCP (no new always-listed tool), one command on
the CLI. `lint` reads the queue and reports what the review finds, classified: MECHANICAL findings
(a closed allow-list the review may apply under a snapshot) and PROPOSALS (everything that changes
intent). `run` applies the mechanical ones and files the proposals, `apply` applies one proposal
with the operator's approval, `rollback` undoes a run, `list` shows the runs. The engine is
`services/roadmap_review`; D-roadmap-review-modes is the decision.
"""

from __future__ import annotations

import importlib

from ...core import outcome as O
from ..registry import CliPolicy, Command, Param

#: Rows shown per class in the text view; `--json` and the MCP payload carry every finding.
SHOWN = 15


def _call(repo, args, agent):
    return importlib.import_module("ddflow.api.roadmap").review(repo, args, agent)


def _check_text(out, d) -> str:
    lines = [out.reason]
    for p in d["problems"]:
        lines.append(f"  #{p['index']} {p['code']}: {p['message']}")
    for x in d["dropped"]:
        lines.append(f"  dropped {x['key']}: {x['reason']}")
    return "\n".join(lines)


def _run_text(out, d) -> str:
    lines = [out.reason]
    for c in d.get("applied", [])[:SHOWN]:
        lines.append(f"  changed  {c['id']}: {', '.join(sorted(c['after']))}")
    for a in d.get("abandoned", [])[:SHOWN]:
        lines.append(f"  abandoned  {a['id']} (duplicate of {a['into']})")
    for p in d.get("proposals", [])[:SHOWN]:
        lines.append(f"  proposal  {p['kind']}  {' '.join(p['ids'])}")
    lines += [
        f"  skipped  {s.get('why') or s.get('skipped', '')}" for s in d.get("skipped", [])[:SHOWN]
    ]
    lines += [f"note  {n}" for n in d.get("notes", [])]
    if (d.get("applied") or d.get("abandoned")) and not d.get("dry_run"):
        lines.append(f"undo with: ddflow roadmap review rollback {d['run']}")
    return "\n".join(lines)


def _list_text(out, d) -> str:
    lines = [out.reason]
    for r in d["runs"]:
        done = "  [rolled back]" if r["rolled_back"] else ""
        lines.append(f"  {r['at'][:19]}  {r['run'] or '-'}  {r['subject']}: {r['result']}{done}")
    lines += [f"  open  {p['id']}  {p['title']}" for p in d["open_proposals"][:SHOWN]]
    return "\n".join(lines)


def _prepare_text(out, d) -> str:
    rows = [f"  {x['domain']}  {x['kind']}: {x['records']} record(s)" for x in d["domains"]]
    return "\n".join([out.reason, *rows])


def _agent_text(out, d) -> str:
    lines = [out.reason]
    lines += [f"  started  {x['slice']}  job {x['job']}" for x in d.get("launched", [])[:SHOWN]]
    lines += [f"  waits    {x['slice']}: {x['why']}" for x in d.get("not_launched", [])[:SHOWN]]
    lines += [
        f"  slice    {x['slice']}: {x['state']}, {x['findings']} finding(s)"
        for x in d.get("slices", [])[:SHOWN]
    ]
    lines += [
        f"  refused  #{p['index']} {p['code']} ({p.get('slice', '')}): {p['message']}"
        for p in d.get("problems", [])[:SHOWN]
    ]
    lines += [
        f"  proposal {p['kind']}  {' '.join(p['ids'])}" for p in d.get("proposals", [])[:SHOWN]
    ]
    return "\n".join(lines)


def _text(out, a) -> str:
    d = out.data
    if d.get("action") in ("full", "collect", "stop"):
        return _agent_text(out, d)
    if d.get("action") == "prepare" and "domains" in d:
        return _prepare_text(out, d)
    if d.get("action") in ("run", "apply", "rollback"):
        return _run_text(out, d)
    if d.get("action") == "list":
        return _list_text(out, d)
    if "problems" in d:
        return _check_text(out, d)
    if "findings" not in d:
        return out.reason
    lines = [out.reason]
    limit = SHOWN if d.get("limit") is None else d["limit"]  # 0 lists every row
    for cls in ("mechanical", "skipped", "proposal"):
        rows = [f for f in d["findings"] if f["class"] == cls]
        if not rows:
            continue
        lines.append(f"{cls} ({len(rows)}):")
        shown = rows if limit == 0 else rows[:limit]
        for f in shown:
            why = f"  [{f['skipped']}]" if f.get("skipped") else ""
            lines.append(f"  {f['kind']}  {' '.join(f['ids'])}: {f['detail']}{why}")
        if len(shown) < len(rows):
            lines.append(f"  ... and {len(rows) - len(shown)} more (--limit 0 lists all)")
    counts = ", ".join(f"{k}: {n}" for k, n in d["counts"].items())
    lines.append(f"found: {counts}")
    lines += [f"note  {n}" for n in d["notes"]]
    return "\n".join(lines)


COMMANDS: tuple[Command, ...] = (
    Command(
        path=("roadmap", "review"),
        summary="the periodic review of the work queue: lint reports what it finds, mechanical findings and proposals",
        tool="ddflow_roadmap_review",
        family="ddflow_view",
        action="roadmap",
        tier="all",
        help_group="Reading the queue",
        description="Roadmap review: run it, or see the op argument for the verbs.",
        wire_shape=((["roadmap", "review"], {})),
        call=_call,
        payload=(
            "action",
            "items",
            "by_class",
            "counts",
            "notes",
            "findings",
            "clean",
            "checked",
            "by_code",
            "problems",
            "accepted",
            "downgraded",
            "dropped",
            "skipped",
            "run",
            "mode",
            "mechanical",
            "applied",
            "abandoned",
            "applied_findings",
            "deferred",
            "proposals",
            "proposals_filed",
            "proposals_known",
            "dry_run",
            "restored",
            "reopened",
            "runs",
            "open_proposals",
            "dir",
            "domains",
            "files",
            "queue_digest",
            "launched",
            "not_launched",
            "slices",
            "missing",
            "recorded",
            "running",
            "limits",
        ),
        render=_text,
        cli=CliPolicy(shown=(O.OK, O.NOTHING, O.FAIL)),
        params=(
            Param(
                "action",
                positional=True,
                nargs="?",
                default="lint",
                choices=(
                    "lint",
                    "check",
                    "run",
                    "plan",
                    "apply",
                    "rollback",
                    "list",
                    "prepare",
                    "full",
                    "collect",
                    "stop",
                ),
                help="lint (default)|check|run|plan|apply|rollback|list|prepare|full|collect|stop",
                cli_help="lint (default): report what the review finds; check [FILE]: validate a findings file (default: the lint's own); run: apply the mechanical findings and file proposals; plan: what run would do, changing nothing; apply PROPOSAL: with the operator's approval; rollback RUN: undo a run; list: the runs; prepare [RUN]: write the files of a reviewer run; full [RUN]: prepare and start the read-only reviewers; collect RUN: file their findings as proposals; stop RUN: start no more",
            ),
            Param(
                "id",
                positional=True,
                nargs="?",
                default="",
                help="Item (add, remove).",
                cli_help="check: the findings file (JSON; `lint --json` output qualifies); apply: the proposal id; rollback: the run id",
            ),
            Param(
                "phase",
                cli_only=True,
                cli_help="full, prepare: review only this phase's tasks (a phase review; collect records phase_review:<phase>)",
            ),
            Param(
                "dry_run",
                type="boolean",
                cli_only=True,
                flag="--dry-run",
                cli_help="run, apply, rollback: show what would change and change nothing",
            ),
            Param(
                "approval",
                cli_only=True,
                cli_help="apply: the operator's approval id (`--approval request` files one)",
            ),
            Param(
                "yes",
                type="boolean",
                cli_only=True,
                cli_help="apply: a person's consent (with --reason)",
            ),
            Param("reason", cli_only=True, cli_help="apply: why (with --yes)"),
            Param(
                "limit",
                type="integer",
                help="Rows per class (0 = all).",
                default=SHOWN,
                cli_help="rows shown per class in the text view (default 15; 0 = all)",
            ),
        ),
        tool_order=("action", "id", "limit"),
        flag_exempt={
            "--dry-run": "MCP asks for the dry run with op=plan (a flag would cost a property in tools/list)",
            "--approval": "the view family's own `approval` argument carries it",
            "--phase": "the view family's own `phase` argument carries it",
            "--yes": "a person's consent at a terminal; an agent spends an approval instead",
            "--reason": "a person's consent at a terminal; an agent spends an approval instead",
        },
    ),
)
