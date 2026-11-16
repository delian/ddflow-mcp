"""`ddflow spawn --run` and `spawn status <lane>` (XA-spawn-run).

``run`` judges the refusals (`services.spawn.run`), claims the item for the lane's own identity,
registers the lane (`services.lanes.registry`) and starts the SUPERVISOR with the one detached
launcher (`jobs.job_detach`: its own session, a log file, recorded as a job), then returns the lane
id, pid, log and worktree. The supervisor (`api.spawn_supervise`) starts the agent through
`lanes.launch`, feeds its events to the runtime budget stop and writes the lane's `lane.ended`
event; it is a separate process, so the lane outlives its caller and the MCP server.
"""

from __future__ import annotations

import shlex
import sys
from pathlib import Path
from typing import Any

from ..adapters.clock import DEFAULT as CLOCK
from ..core import clock
from ..core import outcome as O
from ..services import jobs as J
from ..services import modelreg
from ..services.lanes import capacity as CAP
from ..services.lanes import endpoint as E
from ..services.lanes import launch as LN
from ..services.lanes import launch_template as T
from ..services.lanes import registry as REG
from ..services.spawn import run as R
from ._base import _load
from .jobs import job_detach
from .lifecycle.claim import claim
from .lifecycle.heartbeat import release
from .model_cmds import LOCAL

SUPERVISOR = "ddflow.api.spawn_supervise"
TAIL_EVENTS = 20


def _depth_of(caller: str, given: int, entries: list[REG.Entry]) -> int:
    """How deep the caller is: a live spawned lane is a worker (its registry depth), anyone else
    the depth they say they are (default 0, the top)."""
    mine = [e.depth for e in entries if caller in (e.lane, e.holder)]
    return max([given, *mine])


def _route_facts(repo: Path, cfg: Any, t: T.Template) -> tuple[str, tuple[str, ...], str]:
    """(the key variable NAME the route needs and this process lacks, the endpoint headroom
    refusals, why the route could not be read)."""
    cat = modelreg.load(local_dir=Path(repo) / LOCAL)
    ep = E.resolve(cat, t.route, t.model, require_tools=False)
    if not isinstance(ep, E.Endpoint):
        return "", (), str(getattr(ep, "detail", "") or "the route cannot be read")
    key = ep.api_key_env if ep.api_key_env and not E.resolve_key(ep) else ""
    pools = LN.resolved_pools(cat, t.route, t.model, cfg.lanes.endpoint_slots)
    heads = CAP.view(pools, CAP.busy_counts(pools)) if pools else ()
    return key, tuple(CAP.refusals(heads)), ""


def _approval_reason(st: Any, t: T.Template | None) -> str:
    """ "" when a person approved ``t`` at its current digest, else why not."""
    if t is None:
        return ""
    verdict = T.approved(st, t)
    return "" if verdict.ok else (verdict.reason or "not approved")


def _refused(refs: list[R.Refusal], **extra: Any) -> O.Outcome:
    why = "; ".join(f"{r.code}: {r.reason} -- next: {r.next}" for r in refs)
    text = "spawn --run refused, nothing started:\n" + "\n".join(
        f"  {r.code}: {r.reason}\n    next: {r.next}" for r in refs
    )
    return O.refused("spawn", why, refused=[r.to_dict() for r in refs], text=text, **extra)


def run(repo: Path, *, template: str, item: str, depth: int = 0, agent: str = "") -> O.Outcome:
    """Start one worker lane from an approved template, detached; see the module docstring."""
    repo = Path(repo)
    log, cfg, st = _load(repo, agent)
    caller = log.agent_id
    entries = REG.entries(repo)
    live = [e for e in entries if REG.live(e)]
    templates, _notes = T.load(repo / cfg.swarm.launch_templates_file, repo)
    t = templates.get(template)
    cap = cfg.swarm.launch_max_budget_usd
    problems = list(T.problems(t, repo)) if t else []
    if t and cap > 0 and t.budget_usd > cap:
        problems.append(f"template budget_usd {t.budget_usd} is above launch_max_budget_usd {cap}")
    key, slots, bad_route = _route_facts(repo, cfg, t) if t else ("", (), "")
    problems += [f"route {t.route!r}: {bad_route}"] if t and bad_route else []
    it = st.items.get(item)
    kill = repo / cfg.spawn.kill_file
    refs = R.refusals(
        R.Inputs(
            spawn=cfg.spawn,
            kill_file=cfg.spawn.kill_file,
            kill_file_present=kill.exists(),
            template=template,
            template_found=t is not None,
            template_problems=tuple(problems),
            template_budget_usd=t.budget_usd if t else 0.0,
            approval_reason=_approval_reason(st, t),
            item=item,
            item_known=it is not None and not it.removed,
            caller=caller,
            caller_depth=_depth_of(caller, depth, live),
            live=tuple(live),
            key_missing=key,
            endpoint_refusals=slots,
        )
    )
    if refs:
        return _refused(refs)
    assert t is not None
    lane = f"{template}-{clock.run_stamp()}"
    got = claim(repo, item, agent=lane, note=f"spawned by {caller}: lane {lane}")
    if got.exit != O.OK:
        return O.refused(
            "spawn", f"the claim was refused: {got.reason}", refused=[], text=got.reason or ""
        )
    holder = got.data.get("holder") or lane
    worktree = got.data.get("worktree") or ""
    entry = REG.Entry(
        lane=lane,
        repo=str(repo.resolve()),
        item=item,
        template=template,
        digest=t.digest(),
        master=caller,
        holder=holder,
        depth=_depth_of(caller, depth, live) + 1,
        worktree=worktree,
        home=str(repo.resolve() / REG.DIR / lane),
        log=str(repo.resolve() / REG.DIR / f"{lane}.log"),
        budget_usd=t.budget_usd,
        route=t.route,
        started_at=CLOCK.wall(),
    )
    REG.write(entry, exclusive=True)
    command = " ".join(
        shlex.quote(a) for a in (sys.executable, "-m", SUPERVISOR, str(repo.resolve()), lane)
    )
    job = job_detach(repo, item, command, cwd=str(repo), log_file=entry.log, agent=caller)
    if job.exit != O.OK:
        REG.update(
            repo, lane, state=REG.FAILED, detail=f"the supervisor did not start: {job.reason}"
        )
        release(repo, item, note=f"spawn {lane} did not start", agent=lane)
        return O.failed("spawn", f"the supervisor did not start: {job.reason}")
    pid = int(job.data["pid"])
    REG.update(repo, lane, supervisor_pid=pid, supervisor_start=J.proc_start(pid))
    text = (
        f"started lane {lane} on {item}: supervisor pid {pid}, worktree {worktree}, "
        f"log {entry.log}\n  watch: ddflow spawn status {lane}"
    )
    return O.ok(
        "spawn", lane=lane, pid=pid, log=entry.log, worktree=worktree, holder=holder,
        item=item, template=template, job=job.data.get("id", ""), text=text,
        poll=f"ddflow spawn status {lane}",
    )  # fmt: skip


def status(repo: Path, lane: str, agent: str = "") -> O.Outcome:
    """What the registry and the lane's events file say about ``lane``; read-only."""
    repo = Path(repo)
    e = REG.read(repo, lane)
    if e is None:
        names = ", ".join(x.lane for x in REG.entries(repo)[-5:]) or "none"
        return O.failed("spawn.status", f"no spawned lane {lane!r} (known: {names})")
    alive = REG.supervisor_alive(e)
    state = e.state
    if state in REG.LIVE_STATES and e.supervisor_pid and not alive:
        state = "gone"  # the supervisor died without recording an end
    events = REG.read_events(repo, lane, TAIL_EVENTS)
    data = {**e.to_dict(), "state": state, "supervisor_alive": alive, "events": events}
    lines = [
        f"lane {e.lane}: {state} (item {e.item}, template {e.template}, master {e.master})",
        f"  supervisor pid {e.supervisor_pid} ({'alive' if alive else 'not running'}), "
        f"agent pid {e.lane_pid or 'not started'}",
        f"  worktree {e.worktree}\n  log {e.log}",
    ]
    if e.detail:
        lines.append(f"  {e.detail}")
    lines += [f"  event {r.get('event')}: {r.get('fields')}" for r in events[-5:]]
    return O.ok("spawn.status", text="\n".join(lines), **data)
