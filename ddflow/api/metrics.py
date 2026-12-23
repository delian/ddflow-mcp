"""`ddflow metrics`: log-derived metrics, read-only.

Nothing here writes an event: every view is a projection of the log as read now, with the
time injected (``now``) so a test freezes it.
"""

from __future__ import annotations

import importlib
import time
from pathlib import Path

from ..core import outcome as O
from ..services import items as IT
from ..services import metrics as M
from ..services.metrics.lockgit import GitProbes
from ._base import _load
from .reporting.queue_changes import queue_inputs


def variants_text(metrics: dict) -> str:
    """The variants view's human text for full or already-capped metrics data."""
    return importlib.import_module("ddflow.services.metrics.path_variants").text(metrics)


def run_metrics(  # noqa: PLR0913 -- one view dispatch and its optional selectors
    repo: Path,
    *,
    view: str = "summary",
    item: str = "",
    phase: str = "",
    since: str = "",
    group_by: str = "",
    match: str = "",
    now: float | None = None,
    agent: str = "",
    trigger: bool = False,
    full: bool = False,
) -> O.Outcome:
    """One of the metrics views (`services.metrics.VIEWS`). Exit 2 when the
    log holds too little to compute a figure: never a zero standing in for one.

    Only `view=contention` with `trigger` writes: it files a `DX-split-hot-file` research
    task for each signature due (a deterministic id, so a re-run files nothing twice)."""
    log, cfg, st = _load(repo, agent)
    at = time.time() if now is None else now
    try:
        queue, window, events = _queue_window(repo, log, cfg, st, view, since or "", at, agent)
    except ValueError as exc:
        return O.failed("metrics", str(exc))
    ans = M.run(
        events,
        st,
        cfg,
        at,
        view=view or "summary",
        item=item or "",
        phase=phase or "",
        since=window,
        group_by=group_by or "",
        match=match or "",
        probes=(
            GitProbes(
                repo,
                cfg.locks.probe_timeout_s,
                cfg.locks.probe_merge_tree_min_git,
                cfg.gates.doc_globs,
                churn_exclude=cfg.scheduler.facts_churn_exclude,
            )
            if view in ("locks", "suitewaste", "estimate")
            else None
        ),
        queue=queue,
        full=full,
    )
    data = {
        "view": view or "summary",
        "now": at,
        "phase": phase or "",
        "since": since or "",
        "match": match or "",
        "metrics": ans.metrics,
        "text": ans.text,
        "filed": [],
    }
    if view == "contention" and trigger and ans.ok:
        data["filed"] = _file_research(log, cfg, st, ans.metrics.get("due", []))
    if ans.failed:
        return O.failed("metrics", ans.reason, **data)
    if not ans.ok:
        return O.nothing("metrics", ans.reason, **data)
    return O.ok("metrics", **data)


def _queue_window(repo, log, cfg, st, view: str, since: str, at: float, agent: str):
    """``(queue inputs, the window M.run reads, the events)``. ``since`` is the queue view's
    own, read with the delta parser (a ``ValueError`` when bad), so the run is given none."""
    if view != "queue":
        return None, since, log.read_all()
    queue = queue_inputs(repo, log, cfg, st, since, at, agent)
    return queue, "", queue["events"]


def _file_research(log, cfg, st, due) -> list[dict]:
    """File the `contention` research tasks `due` under the log's lock. A deterministic id is
    already in the queue, so `add_task` refuses it and nothing is filed twice."""
    if not due:
        return []
    filed: list[dict] = []
    with log.transaction():
        for d in due:
            task = d["task"]
            draft = IT.TaskDraft(
                task,
                title=f"split the contended hot file {d['glob']} ({d['kind']} refusals)",
                globs=[d["glob"]],
                parent=cfg.metrics.contention_phase or "",
                body=(
                    f"Investigate splitting the contended hot file {d['glob']}, which was "
                    f"refused {d['refusals']} times as a {d['kind']}. If no split is possible, "
                    f"record a negative-result research note (`ddflow research add --item {task} "
                    f"--verdict REFUTED ...`) so the identical investigation is not repeated."
                ),
                tags=["no-deps"],
            )
            added = IT.add_task(
                log,
                st,
                cfg,
                draft,
                dedupe="contention trigger: deterministic per (glob, refusing-kind) signature",
            )
            filed.append({"task": task, "ok": added.ok, "problem": added.problem})
    return filed
