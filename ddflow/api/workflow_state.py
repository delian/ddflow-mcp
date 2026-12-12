"""Workflow state overview: configuration, rules, decisions, active work, queue and bugs."""

from __future__ import annotations

import re
import time
from pathlib import Path

from ..core import outcome as O
from ..services import workflow as WF
from ..services.rules import RulesStorage
from ._base import _load
from .lifecycle.planning import plan_for

_READY_SHOWN, _BLOCKED_SHOWN, _BUGS_SHOWN = 10, 5, 5
_SEVERITY = {"critical": 0, "high": 1, "medium": 2, "low": 3, "": 4}


def workflow_state(repo: Path, agent: str = "") -> O.Outcome:
    """One read-only overview: workflow, rules, decisions, active work, queue, bugs."""
    log, cfg, st = _load(repo, agent)
    p = plan_for(repo, log, cfg, st, purpose="view")
    now = time.time()
    leases = st.active_leases(now, cfg.lease.grace_s)
    live_items = st.live_items()
    capped = set(p.capped)
    blocked = [b for b in p.blocked if b.item not in capped]

    tasks: dict[str, int] = {}
    for i in live_items:
        if i.is_work:
            tasks[i.state] = tasks.get(i.state, 0) + 1
    bugs = _bugs(st)
    task_pipeline, phase_pipeline, promotion = WF.pipeline_lists(cfg)
    task_queue = {
        "ready": [_task(i) for i in p.ready[:_READY_SHOWN]],
        "ready_total": len(p.ready),
        "in_progress": [_task(i) for i in p.running[:_READY_SHOWN]],
        "blocked": [
            {"id": b.item, "reason": b.reason, "waiting_on": b.waiting_on[:3]}
            for b in blocked[:_BLOCKED_SHOWN]
        ],
        "blocked_total": len(blocked),
    }
    # Keep the existing queue shape when there is no capacity hold to report.
    if capped:
        task_queue["held_by_cap"] = [_task(st.items[item]) for item in p.capped[:_BLOCKED_SHOWN]]

    overview = {
        "workflow": {
            "model": cfg.flow.model,
            "integration": cfg.flow.integration,
            "max_parallel_tasks": cfg.schedule.max_parallel_tasks,
            "task_pipeline": task_pipeline,
            "phase_pipeline": phase_pipeline,
            # Only where it runs, as `ddflow workflow` shows it (B726755d8f7).
            "promotion_pipeline": promotion,
        },
        "workflow_diagram": _diagram(task_pipeline, promotion),
        "rules": _rules(repo),
        "decisions": _decisions(st),
        "active_work": {
            "active_leases": len(leases),
            "running": [i.id for i in live_items if i.state == "running"][:10],
        },
        "project": {
            "phases": len(st.phases()),
            "tasks": tasks,
            "bugs_open": len(bugs),
        },
        "task_queue": task_queue,
        "bugs": {"open": bugs[:_BUGS_SHOWN], "total_open": len(bugs)},
        "blockers": {"count": len(blocked), "capped": len(p.capped)},
        "discovery_hints": [
            "`ddflow brief` — what to do next and what governs it",
            "`ddflow board` — every item and its state",
            "`ddflow show <id>` — one item in full",
            "`ddflow bug list` / `ddflow decision list` / `ddflow workflow` — details",
        ],
    }
    return O.ok("workflow.state", **overview)


def _task(i) -> dict:
    return {"id": i.id, "title": i.title, "priority": i.priority, "phase": i.parent}


def _bugs(st) -> list[dict]:
    open_ = [b for b in st.bugs.values() if not b.fixed_at and not b.invalid_at]
    open_.sort(key=lambda b: (_SEVERITY.get(b.severity, 4), b.found_at))
    return [
        {
            "id": b.id,
            "title": b.title or b.summary[:80],
            "severity": b.severity or "unrated",
            "fix_task": b.fix_task,
        }
        for b in open_
    ]


def _decisions(st) -> dict:
    live = [d for d in st.decisions.values() if d.live]
    return {"active": len(live), "list": [{"id": d.id, "title": d.title} for d in live[:5]]}


def _rules(repo: Path) -> dict:

    rules = RulesStorage(repo).list()
    by_scope: dict[str, int] = {}
    for r in rules:
        by_scope[r.scope] = by_scope.get(r.scope, 0) + 1
    return {"total": len(rules), "by_scope": by_scope}


def _diagram(pipeline: list[str], promotion: list[str] = ()) -> str:
    """Mermaid flowchart of an item's way: claim, each task gate in order, complete, and
    -- where one runs -- each promotion gate, ending promoted (B726755d8f7)."""
    steps = [("", "Claim"), *(("", g) for g in pipeline), ("", "Complete")]
    if promotion:
        steps += [*(("promote_", g) for g in promotion), ("", "Promoted")]
    # One node per step: a gate in both pipelines is a different step in each, and an id
    # already taken (a task gate `promote_x`, two gates that both sanitise to `a_b`, a
    # gate called `Complete`) gets a suffix rather than merging two steps.
    nodes: list[str] = []
    for prefix, name in steps:
        node = prefix + _node(name)
        while node in nodes:
            node += "_"
        nodes.append(node)
    labels = [name for _prefix, name in steps]
    lines = ["flowchart LR"]
    for a, b, lb in zip(nodes, nodes[1:], labels[1:], strict=False):
        lines.append(f"    {a} --> {b}[{lb}]")
    return "\n".join(lines)


def _node(gate: str) -> str:
    return re.sub(r"\W", "_", gate) or "gate"
