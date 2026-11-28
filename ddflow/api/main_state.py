"""`ddflow main`: is main green, red or unknown, and why (DX-main-red-state).

The state is `services/mainwatch.py`; this is the door that prints it and, on request or around
a merge, files the bug a red suite record or a failed remote run is owed (`bug found`: its fix
task, dedupe and repro are the existing filing; no second record is kept).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..core import outcome as O
from ..services import ci as CI
from ..services import mainwatch as MW
from ._base import _load
from ._dedupe import Answer
from .ci import file_failures
from .knowledge import bug_found

KIND = "main"


def _file_remote(repo: Path, state: MW.MainState, agent: str) -> dict[str, Any]:
    """One bug and fix task per failed remote workflow of a red head, once while it is open.
    A failed local check was filed by the post-merge watch and is left to it."""
    remote = [c for c in state.checks if c.startswith(CI.REMOTE_CHECK)]
    red = CI.Result("failed", checks=[CI.Check(c, False) for c in remote], sha=state.head)
    bugs, fixes = file_failures(repo, red, stage="github", agent=agent)
    return {"bugs": bugs, "fix_tasks": fixes}


def file_red(repo: Path, *, agent: str = "") -> dict[str, Any]:
    """File the bug of a red whole-suite record that has none open: one per set of new ids,
    once while it is open; or one per failed workflow of a remote-only red, so that its fix
    task exists and may land. ``{"bugs": [...], "fix_tasks": {...}}``; empty when main is not
    red from either, or the bug is already open (post-merge checks file their own `Bci-*`)."""
    _log, cfg, st = _load(repo, agent)
    state = MW.current(repo, cfg, st)
    if state.red and state.evidence == "check":
        return _file_remote(repo, state, agent)
    if not (state.red and state.new and state.evidence == "suite"):
        return {"bugs": [], "fix_tasks": {}}
    check = MW.suite_check_id(state.new)
    base = CI.bug_id(check, cfg)
    if any(b.open and CI.is_filing_of(k, base, cfg) for k, b in st.bugs.items()):
        return {"bugs": [], "fix_tasks": {}}
    bid = CI.refile_id(base, state.record) if base in st.bugs else base
    cap = cfg.output.max_rows or len(state.new)
    shown = ", ".join(state.new[:cap]) + (
        f" (+{len(state.new) - cap} more)" if len(state.new) > cap else ""
    )
    out = bug_found(
        repo,
        id=bid,
        item=state.owner,
        title=f"main is red: {len(state.new)} new failing test(s) at {state.record[:12]}",
        summary=(
            f"The whole-suite record of {state.record[:12]} fails {shown}, which passed in the "
            f"record of {state.reference[:12] or 'the base'} ({state.behind} commit(s) behind "
            f"head {state.head[:12]}). Suspects: {', '.join(state.suspects) or 'none named'}. "
            f"`ddflow main` shows the state."
        ),
        severity="high",
        answer=Answer(relation="new"),
        agent=agent,
    )
    if not out.ok:
        return {"bugs": [], "fix_tasks": {}}
    fixes = {bid: out.data["fix_task"]} if out.data.get("fix_task") else {}
    return {"bugs": [bid], "fix_tasks": fixes}


def report(repo: Path, args: dict, agent: str = "") -> O.Outcome:
    """`ddflow main [--file] [--full]`: exit 0 green, 1 red, 2 unknown (never read as 0)."""
    filed = file_red(repo, agent=agent) if args.get("file") else {"bugs": [], "fix_tasks": {}}
    _log, cfg, st = _load(repo, agent)
    state = MW.current(repo, cfg, st)
    data = {**state.as_dict(cfg, full=bool(args.get("full"))), "filed": filed["bugs"]}
    data["text"] = "\n".join(state.lines(cfg, full=bool(args.get("full"))))
    if state.state == MW.RED:
        return O.failed(KIND, state.line(), **data)
    if state.state == MW.UNKNOWN:
        return O.nothing(KIND, state.line(), **data)
    return O.ok(KIND, **data)


def text(out, a) -> str:
    return str(out.data.get("text") or out.reason or "")
