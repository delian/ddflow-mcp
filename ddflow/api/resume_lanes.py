"""RESUME LANES for the surfaces: the brief, the SessionStart hook, `ddflow status`, `ddflow lanes resume` (RS-session-start-resume).

One plan (`services/resume_plan`), printed four ways. `ddflow lanes resume` with no lane answers
the plan and writes nothing; the brief's `session_start` also records each decision
(`services/resume_plan_act`) unless it is a dry-run probe, and in ``[recovery] session_start = auto``
adopts the takeable lanes inside the caps. In ``off`` every function here returns nothing.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..adapters.env import DEFAULT as ENV
from ..config import Config
from ..core import outcome as O
from ..core.records import GateOutcome
from ..infra import procowner as PO
from ..services import fleet as FL
from ..services import handoff_order as HO
from ..services import harnessreg as HR
from ..services import resume_plan as RP
from ..services import resume_plan_act as ACT
from ..services import transcripts as TR
from ..services.gates import pipeline_for, required_gates, running
from ..services.lanes import owner as OW
from ..services.leases import recovery as L
from .lanes_owner import _live_lease


def _viewpoint(cfg: Config) -> PO.Instance:
    """Where the owners are judged from: this control session, or, under none (a plain shell), this
    machine and boot with no session: enough to tell a dead owner from a live one, never to own."""
    return OW.current_instance(cfg) or PO.Instance(
        "", PO.boot_id(), PO.pid_namespace(), PO.hostname(), 0, ""
    )


def _merge_only(st: Any, cfg: Config):
    """``item -> bool``: every gate before ``merge`` has an outcome (only the landing is left)."""

    def check(item: str) -> bool:
        it = st.items.get(item)
        if it is None:
            return False
        needed = set(required_gates(cfg))
        undone = [
            g
            for g in pipeline_for(it, cfg)
            if not GateOutcome.settled(it.gate_outcome(g), g in needed)
        ]
        return not undone or undone == ["merge"]

    return check


def _stopped(repo: Path, events, st: Any, cfg: Config, now: float, plan: Any):
    """``lane -> bool``: the agent stopped but its lease still runs. Built on first use, because
    the registry is the costly read and most projects have no lane without an owner."""
    cache: dict[str, set[str]] = {}

    def check(lane: str) -> bool:
        if "names" not in cache:
            known = FL.ledger(events, st, cfg, now, plan, probe=running.running_since(repo))
            entries = FL.registry(events, known, st, cfg, now)
            cache["names"] = {
                e.name
                for e in entries
                if HO.dead_with_live_lease(e, cfg, now)
                and (it := st.items.get(e.item)) is not None
                and not it.terminal
            }
        return lane in cache["names"]

    return check


def plan_of(
    repo: Path,
    log: Any,
    cfg: Config,
    st: Any,
    events: Any,
    now: float,
    plan: Any,
    *,
    recovery: Any = None,
    show_all: bool = False,
    directives: bool = True,
) -> dict[str, Any]:
    """The RESUME LANES plan (no write). ``recovery`` are the scan rows (scanned here when None);
    ``directives=False`` skips the directive reads (the transcript scan) for a surface that
    only counts."""
    if cfg.recovery.session_start == "off":
        return RP.build(events, st, cfg, now, None)
    if recovery is None:
        recovery = L.scan(log, cfg, repo, state=st, view=True)
    reader = TR.reader(cfg, repo) if cfg.handoff_pack.transcript_fallback else None
    read = RP.directive_reader(events, cfg, reader) if directives else None
    return RP.build(
        events,
        st,
        cfg,
        now,
        _viewpoint(cfg),
        recovery=recovery,
        stopped=_stopped(repo, events, st, cfg, now, plan),
        directive=read,
        merge_only=_merge_only(st, cfg),
        show_all=show_all,
    )


def _dispatch_text() -> str:
    """The calling harness's own agent-launch primitive, from its descriptor ('' when unknown)."""
    h = HR.get(HR.detect(ENV.snapshot()))
    o = getattr(h, "orchestration", None) if h else None
    return str(getattr(o, "dispatch", "") or "")


def session_start(
    repo: Path,
    log: Any,
    cfg: Config,
    st: Any,
    plan: Any,
    *,
    recovery: Any,
    dry_run: bool = False,
) -> list[str]:
    """The RESUME LANES lines for a session start (``[]`` for none): the plan, with its decisions
    recorded (and in ``auto`` acted on) unless ``dry_run``."""
    if cfg.recovery.session_start == "off":
        return []
    now = CLOCK.wall()
    events = log.read_all()
    got = plan_of(repo, log, cfg, st, events, now, plan, recovery=recovery)
    if not got["rows"]:
        return []
    if not dry_run:
        ACT.apply(
            log,
            cfg,
            st,
            events,
            got,
            OW.current_instance(cfg),
            now,
            holds_live_lease=lambda lane: _live_lease(st, cfg, lane, now),
        )
    return RP.render_lines(got, _dispatch_text())


def brief_block(repo, log, cfg, st, plan, recovery, focus, dry_run: bool) -> str:
    """The RESUME LANES block of a control session's brief ('' for none): none for a brief about an
    item (``focus``: the item named and the items held), which is a lane's own."""
    if any(focus):
        return ""
    lines = session_start(repo, log, cfg, st, plan, recovery=recovery, dry_run=dry_run)
    return "\n".join(lines) + "\n" if lines else ""


def status_line(
    repo: Path, log: Any, cfg: Config, st: Any, plan: Any, recovery: Any = None, events=None
) -> str:
    """The one line `ddflow status` carries ('' for none)."""
    if cfg.recovery.session_start == "off":
        return ""
    now = CLOCK.wall()
    got = plan_of(
        repo,
        log,
        cfg,
        st,
        log.read_all() if events is None else events,
        now,
        plan,
        recovery=recovery,
        directives=False,
    )
    return RP.status_line(got)


def resume_plan(repo: Path, data: dict[str, Any], log: Any, cfg: Config, st: Any, plan: Any):
    """`ddflow lanes resume` with no lane: the plan, all rows, nothing written."""
    now = CLOCK.wall()
    got = plan_of(repo, log, cfg, st, log.read_all(), now, plan, show_all=True)
    data["resume"] = got
    lines = RP.render_lines(got, _dispatch_text())
    if cfg.recovery.session_start == "off":
        data["text"] = "[recovery] session_start is off: no resume plan"
        return O.nothing("lanes", data["text"], **data)
    if not lines:
        data["text"] = "no lane can be resumed: every lane has a live owner or nothing unfinished"
        return O.nothing("lanes", data["text"], **data)
    data["text"] = "\n".join(lines).rstrip()
    return O.ok("lanes", **data)
