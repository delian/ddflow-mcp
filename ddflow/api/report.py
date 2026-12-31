"""`report`: the fixed completion report of one item, read back from the log (DX-agent-report)."""

from __future__ import annotations

from importlib import import_module
from pathlib import Path

from ..core import outcome as O
from ..services import prompts as P
from ..services import report as R
from ..services import session_note_report as FNR
from ..services.logview import view_events
from ._base import _load


def item_report(
    repo: Path,
    *,
    item: str,
    by_agent: str = "",
    agent: str = "",
    brief: bool = False,
    local: bool = True,
) -> O.Outcome:
    """The report of ``item``: landing, regression tests, per-gate outcomes, overrides, what was
    filed, what is open and what was not done. ``by_agent`` narrows what was filed to that
    agent; ``brief`` is the 8-line form; ``local`` as in `report.collect`. Exit 1 for an unknown item; read-only."""
    log, cfg, st = _load(repo, agent)
    data = R.collect(repo, view_events(log), st, cfg, item, by_agent, local=local)
    if data is None:
        return O.failed("report", f"no item {item!r}: `ddflow list` shows the ids", text="")
    # Loaded here, not at the top: every start loads this file, few write a report.
    if brief:
        short = import_module("ddflow.services.report_brief").render(
            data, cfg.session.report_brief_chars
        )
        return O.ok("report", text=short, **data)
    try:
        text = import_module("ddflow.services.report_render").render(
            P.resolve("agent_report", repo, P.overrides_from(cfg)),
            data,
            cfg.session.report_test_files,
        )
    except P.TemplateError as exc:
        return O.failed("report", str(exc), text="")
    return O.ok("report", text=text, **data)


def keep_report(repo: Path, item: str, *, agent: str = "") -> str:
    """Keep the report of ``item`` as a session note, when a lane completes, releases or stops:
    the lane's closing report, whatever its model says or does not say. Best effort, a report that
    cannot be built never makes the act look failed (AM-final-report-note). Returns why nothing
    was kept, else ""."""
    try:
        rep = item_report(repo, item=item, agent=agent, local=False)
        if rep.exit:
            return f"no final report recorded ({rep.reason})"
        kept = FNR.record(repo, item, agent=agent, report_body=rep.data["text"])
    except FNR.SOFT_ERRORS as exc:  # informational only; say so instead of staying silent
        return f"no final report recorded ({type(exc).__name__})"
    return kept.reason if kept.exit and kept.kind == "final.report" else ""


def show_report(repo: Path, item: str, *, agent: str = "", brief: bool = False) -> O.Outcome:
    """`report` in the shape of `show` (its body is the ``item`` value): what ``ddflow_show
    report=true`` returns over MCP, where `report` has no tool of its own. The text leads and
    the data nests under ``report``, so the ``show`` bound (`mcp_bound.bound_show`, which
    clips anything carrying ``gates`` or ``state`` at its top level) leaves it whole."""
    out = item_report(repo, item=item, agent=agent, brief=brief)
    if out.exit:
        return out
    data = {k: v for k, v in out.data.items() if k != "text"}
    return O.ok("show", item={"text": out.data["text"], "report": data})
