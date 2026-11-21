"""`ddflow dispatch [--plan|--tick]` and MCP `ddflow_dispatch`: what to start now. Read.

DX-dispatch-plan. The read half of the planner: it reads the queue (`ddflow next`), the
fleet (lanes + templates + catalog) and the scheduler world, then asks the pure planner
(`services.dispatch.plan`) which items to start right now, in order, on which lane. Advise
only -- nothing starts, nothing is claimed, nothing writes. `--tick` records the plan as
one `session.note` audit note so the advice is auditable. The dispatch item act itself is
still `ddflow claim`.

Read-only by construction (r-read-verbs-read-only).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..core import outcome as O
from ..core.schedule import caps
from ..services import dispatch as PLAN
from ..services import flowstate as FL
from ..services import lanes as LN
from ..services.lanes import advise as AD
from ..services.lanes import launch_template as T
from ..services.swarm import dispatch as D
from ..services.swarm import score
from ..services.swarm.score_config import Weights
from ._base import _load
from .briefing import agent_brief as _agent_brief
from .lane_chains import lane_chains
from .lifecycle.planning import plan_for
from .lifecycle.pull import _source as _lane_source
from .lifecycle.pull import _world_and_items

#: The two modes; `--tick` is `--plan` plus one auditable `dispatch.planned` event.
MODES = ("plan", "tick")


def dispatch(
    repo: Path,
    *,
    mode: str = "plan",
    phase: str = "",
    agent: str = "",
    phase_only: bool = False,
    briefs: bool = True,
) -> O.Outcome:
    """The plan. ``mode`` is ``plan`` (advise) or ``tick`` (advise + one event)."""
    if mode not in MODES:
        return O.failed("dispatch", f"unknown mode {mode!r}: one of {', '.join(MODES)}")
    log, cfg, st = _load(repo, agent)
    now = CLOCK.wall()
    me = cfg.agent.id or log.agent_id
    p = plan_for(
        repo,
        log,
        cfg,
        st,
        purpose="offer",
        phase=phase,
        agent=me,
        phase_only=phase_only,
        now=now,
    )
    parallel = FL.limit_for(repo, cfg, st, log.read_all)
    live = st.active_leases(now, cfg.lease.grace_s)
    c = caps(st, cfg, live, parallel)  # the two caps in force, counted across the queue
    free = max(0, min(c.flight_slots, c.tree_slots))
    ids = [i.id for i in p.ready]

    w = Weights.from_config(cfg)
    templates, _notes = T.load(Path(repo) / cfg.swarm.launch_templates_file)
    lanes: list[score.Lane] = []
    for name in sorted(templates):
        src = _lane_source(repo, cfg, st, name, now)
        if D.gaps(src):
            continue
        lanes.append(D.lane_of(name, src))

    world, items = _world_and_items(log.read_all(), cfg, st, ids, phase, now)
    starts, _ = PLAN.fill(items, lanes, world, free, w)

    offer = plan_for(repo, log, cfg, st, purpose="view", agent=me, now=now)
    events = log.read_all()

    ledger = LN.build(events, st, cfg, now, offer)
    moves = PLAN.steer(AD(ledger, parallel, max_moves=cfg.lanes.advise_max))

    move_rows = [{"verb": m.verb, "lane": m.lane, "text": m.text} for m in moves]
    rows = [
        {
            "item": s.item,
            "agent": s.lane,
            "lane": s.lane,
            "claim": f"ddflow claim {s.item}",
            "globs": list(s.globs),
            "note": s.note,
            "brief": _brief_text(repo, s.item, s.lane, me) if briefs else "",
        }
        for s in starts
    ]
    lane_plan = lane_chains(st, cfg, p.ready)
    data: dict[str, Any] = {
        "mode": mode,
        "free": free,
        "limit": parallel.limit,
        "starts": rows,
        "moves": move_rows,
        "chains": lane_plan,
        "text": _render(rows, move_rows, lane_plan["chains"]),
    }
    if mode == "tick":
        log.append(
            "session.note",
            me or "swarm",
            {"text": data["text"], "source": "dispatch"},
        )
    return O.ok("dispatch", **data)


def _brief_text(repo: Path, item: str, for_agent: str, agent: str) -> str:
    """The launch brief for the lane to run ``item`` (`services.agent_brief`); "" when it
    could not render. The brief is the DX-agent-brief the start asks for, and it is where
    the pin-file rule is stated (decisions over these files), so a start row carries both."""
    brief = _agent_brief(repo, item=item, for_agent=for_agent, agent=agent)
    return brief.data.get("brief") or "" if not brief.exit else ""


def _render(rows: list[dict], moves: list[dict], chain_rows: list[dict] | None = None) -> str:
    """The human form: one line per start, in order, the lanes to steer, then each lane chain
    of more than one item (`a > b > c`, with the chains it waits for)."""
    lines = [
        f"{i + 1}. {r['item']} -> {r['lane']}" + (f"  ({r['note']})" if r["note"] else "")
        for i, r in enumerate(rows)
    ]
    if moves:
        lines.append("steer " + "; ".join(f"{m['verb']} {m['lane']}" for m in moves))
    for c in chain_rows or []:
        if len(c["items"]) > 1 or c["after"]:
            wait = f"  (after {', '.join(c['after'])})" if c["after"] else ""
            lines.append(f"chain {c['id']}: {' > '.join(c['items'])}{wait}")
    return "\n".join(lines) if lines else "nothing to start now"
