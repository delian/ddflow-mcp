"""Shared imports, constants and helpers of the declared record-keeping commands (split from records.py, r-small-files).

The command modules of this package declare one area's ``Command``s each; ``records/__init__.py``
re-exports the names the single module held."""

# ruff: noqa: F401  (the imports are re-exported for the command modules)

from __future__ import annotations

import importlib

from ....core import outcome as O
from ....core.outcome import OK
from ...registry import CliPolicy, Command, Param, by_tool
from ...tools._common import (
    _answer,
    _api,
    _bug_reopen,
    _bug_tag,
    _regression_tests,
    _reopening,
    _tagging,
)
from ..answer import ANSWER_FLAG_EXEMPT, ANSWER_PARAMS
from ..mutation_params import MUTATION_FLAG_EXEMPT, MUTATION_ORDER, MUTATION_PARAMS, mutation_of

#: The body of `bug fixed`, on both surfaces (the tag form adds its own fields below).
BUG_FIXED_FIELDS = (
    "id",
    "landed",
    "regression_verified",
    "regression_verify",
    "lesson_captured",
    "lesson_capture",
    "open_duplicates",
)

#: The body of `bug invalid`, on both surfaces (`ddflow bug invalid --json` and the tool).
BUG_INVALID_FIELDS = (
    "id",
    "invalid_reason",
    "evidence",
    "unchecked",
    "fix_task",
    "fix_task_removed",
    "fix_task_abandoned",
    "fix_task_kept",
    "fix_task_holder",
    "fix_task_tree",
)


def file_tasks_call(repo, a: dict, agent: str):
    """`bug file-tasks`: one bug's task (`id`), every bug's (`all`), else a preview."""
    bug = a.get("id") or ""
    task = a.get("task") or ""
    if bug and a.get("all"):
        return O.failed("bug.file_tasks", "pass a bug id or --all/all, not both")
    if task and not bug:
        return O.failed(
            "bug.file_tasks",
            "pass a bug id with task; --task cannot be used with --all or a preview",
        )
    return _api().bug_file_tasks(
        repo,
        bug_id=bug,
        every=bool(a.get("all")),
        dry_run=bool(a.get("dry_run")),
        task_id=task,
        agent=agent,
    )


def _bug_dedupe_render(out, a):
    data = out.data
    if not data.get("clusters"):
        return ""  # the executor says why instead
    lines = []
    for c in data["clusters"]:
        dupes = ", ".join(f"{d['id']} ({d['score']:.2f})" for d in c["duplicates"]) or "(none)"
        cause = f"   shared: {c['cause']}" if c.get("cause") else ""
        lines.append(f"{c['canonical']} ~ {dupes}")
        if cause:
            lines.append(cause)
    if lines:
        lines.append(f"matcher: {data.get('semantic', '')}")
    applied = data.get("applied") or []
    if applied:
        lines.append(
            f"linked {', '.join(applied)} onto their canonical (nothing closed); "
            f"settle any left with `ddflow link <dup> --duplicate-of <canonical>`"
        )
    return "\n".join(lines)


def _bug_status_render(out, a):
    d = out.data
    counts = ", ".join(
        f"{s or 'unset'}: {d['severity'].get(s, 0)}"
        for s in ("critical", "high", "medium", "low", "")
    )
    return (
        f"{d['open']} open bugs: {counts}\n"
        f"blocked {d['blocked']}  unblocked {d['unblocked']}  no fix task {d['no_fix_task']}"
    )


def _bug_stopped_render(out, a):
    """The closure with its evidence, or the bugs still waiting for theirs."""
    d = out.data
    if a.get("id"):
        return (
            f"bug {d['id']} closed as stopped failing: failed at {d['failed_sha'][:12]}, passes at "
            f"{d['passed_sha'][:12]} in {len(d['runs'])} whole-suite runs; no fix identified"
        )
    lines = [
        f"{len(d['rows'])} open bug(s) filed by a deferred full run; {d['needed']} passes close one"
    ]
    lines += [f"  {r['id']}  {r['file']}: {r['why']}" for r in d["rows"]]
    return "\n".join(lines)


def _bug_search_render(out, a):
    """`bug search` for a person: one line per matching bug, naming the fields that held
    the needle. A `nothing` outcome has no rows and returns "" so the executor prints the
    reason."""
    lines = []
    for r in out.data.get("rows") or []:
        title = " ".join((r.get("title") or "").split())
        line = f"{r['id']}  {r.get('state') or 'open':<8}  {title}"
        if r.get("matched"):
            line += f"  [matched: {', '.join(r['matched'])}]"
        lines.append(line)
    return "\n".join(lines)
