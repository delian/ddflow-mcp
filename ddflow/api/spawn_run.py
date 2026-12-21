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
import signal
import sys
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..adapters import proc as _proc
from ..adapters.clock import DEFAULT as CLOCK
from ..core import naming
from ..core import outcome as O
from ..infra import hostinfo as H
from ..services import hookdoors as HD
from ..services import modelreg
from ..services import workdir as WD
from ..services.lanes import capacity as CAP
from ..services.lanes import ended as EN
from ..services.lanes import endpoint as E
from ..services.lanes import launch as LN
from ..services.lanes import launch_template as T
from ..services.lanes import prepare as PR
from ..services.lanes import registry as REG
from ..services.spawn import plan as P
from ..services.spawn import resume as RSM
from ..services.spawn import run as R
from ..services.spawn import stop as ST
from ..services.swarm import lanehooks as LH
from . import spawn_settle as SET
from ._base import _load
from .briefing import agent_brief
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
    pools = LN.resolved_pools(
        cat, t.route, t.model, cfg.lanes.endpoint_slots, cfg.lanes.external_consumers
    )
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


class IdentityRegistryError(OSError):
    """Lane identity storage could not be checked or written."""


def taken_names(repo: Path, log: Any, st: Any) -> tuple[str, ...]:
    """Every identity a fresh worker must avoid, whatever launch route wrote it.

    Shard stems retain their recorded spelling, including case. ``core.naming`` folds the
    complete set, so legacy upper-case shards, lease holders and supervised registry entries
    are collisions on case-insensitive filesystems too.
    """
    holders = tuple(it.lease.holder for it in st.items.values() if it.lease and it.lease.holder)
    try:
        registry = REG.identity_names(repo)
    except OSError as exc:
        raise IdentityRegistryError(f"the lane registry could not be read: {exc}") from exc
    return (*(p.stem for p in log.shards()), *holders, *registry)


def current_name(st: Any, item: str, agent: str) -> str:
    """The recorded identity when this exact agent resumes its own item, else a fresh launch."""
    it = st.items.get(item) if item else None
    lease = it.lease if it is not None else None
    return lease.holder if lease is not None and lease.holder == agent else ""


def reserve_plan_name(repo: Path, cfg: Any, lane: str) -> None:
    """Reserve the name before returning a process or native plan that the caller may run."""
    try:
        REG.reserve_name(
            repo, lane, now=CLOCK.wall(), max_age_s=cfg.spawn.brief_max_age_s,
            timeout_s=cfg.lease.acquire_timeout_s,
        )  # fmt: skip
    except FileExistsError:
        raise
    except OSError as exc:
        raise IdentityRegistryError(f"the launch identity could not be reserved: {exc}") from exc


def _reserve(
    repo: Path,
    cfg: Any,
    t: T.Template,
    item: str,
    caller: str,
    depth: int,
    log: Any,
    st: Any,
) -> REG.Entry:
    """Atomically allocate lane identity before a claim can become stranded by a race."""
    reserved: list[REG.Entry] = []
    here = repo.resolve()

    def reserve(lane: str) -> None:
        entry = REG.Entry(
            lane=lane, repo=str(here), item=item, template=t.name, digest=t.digest(), master=caller, harness=t.harness,
            holder=lane, depth=depth + 1, worktree="", home=str(here / REG.DIR / lane),
            log=str(here / REG.DIR / f"{lane}.log"), budget_usd=t.budget_usd, route=t.route,
            started_at=CLOCK.wall(),
        )  # fmt: skip
        REG.reserve_name(
            repo, lane, now=CLOCK.wall(), max_age_s=cfg.spawn.brief_max_age_s,
            timeout_s=cfg.lease.acquire_timeout_s, entry=entry,
        )  # fmt: skip
        reserved.append(entry)

    naming.generate(
        cfg.naming,
        role=t.name,
        family=getattr(t, "harness", "") or getattr(t, "family", ""),
        hostname=H.hostname(),
        taken=taken_names(repo, log, st),
        reserve=reserve,
    )
    return reserved[0]


def _discard_reservation(repo: Path, lane: str) -> None:
    """Remove this launch's unused allocation; it never had a supervisor or worker."""
    try:
        REG.clear_stop(repo, lane)
        REG.path(repo, lane).unlink(missing_ok=True)
    except OSError:
        pass  # the failed starting entry remains visible and expires from the live caps


def _inputs(
    repo: Path, cfg: Any, st: Any, *, template: str, item: str, caller: str, depth: int
) -> tuple[R.Inputs, T.Template | None]:
    """Every fact the refusals judge, read once, and the template it judged (the one to start)."""
    now = CLOCK.wall()
    kept = REG.entries(repo)
    live = [e for e in kept if REG.live(e, now)]
    templates, _notes = T.load(repo / cfg.swarm.launch_templates_file, repo)
    t = templates.get(template)
    cap = cfg.swarm.launch_max_budget_usd
    problems = list(T.problems(t, repo)) if t else []
    if t and cap > 0 and t.budget_usd > cap:
        problems.append(f"template budget_usd {t.budget_usd} is above launch_max_budget_usd {cap}")
    key, slots, bad_route = _route_facts(repo, cfg, t) if t else ("", (), "")
    if t and bad_route:
        problems.append(f"route {t.route!r}: {bad_route}")
    it = st.items.get(item)
    plugin_missing = LH.missing_consent(t.harness, st) if t else None
    inp = R.Inputs(
        spawn=cfg.spawn,
        kill_file=cfg.spawn.kill_file,
        kill_file_present=(repo / cfg.spawn.kill_file).exists(),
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
        started=tuple(kept),
        key_missing=key,
        endpoint_refusals=slots,
        plugin_reason=plugin_missing.how if plugin_missing else "",
        plugin_digest=plugin_missing.digest if plugin_missing else "",
        plugin_harness=t.harness if plugin_missing else "",
    )
    return inp, t


def _hear_the_end(repo: Path, caller: str) -> None:
    """Start the owner's change cursor before the claim can emit the first lane milestone.

    If writing the cursor fails, the owner can still read ``spawn status`` directly.
    """
    try:
        log, _cfg, _st = _load(repo, caller)
        HD.start_cursor(repo, log, caller)
    except (OSError, RuntimeError):  # RuntimeError: an unreadable store (StoreUnreadable)
        return


def launch_brief(repo: Path, item: str, lane: str, caller: str) -> str:
    """The lane's brief written to its durable work directory at launch (RS-durable-work-dir), so it
    survives a restart that wipes /tmp. Best effort: "" when the brief cannot be rendered or the
    directory is over its cap; the launch never fails on it."""
    try:
        got = agent_brief(repo, item=item, for_agent=lane, note="", agent=caller)
        if got.exit or not got.data.get("brief"):
            return ""
        _log, cfg, _st = _load(repo, caller)
        written = WD.write_brief(repo, cfg, lane, got.data["brief"])
    except OSError:  # a full or read-only disk must not leave a half-started launch
        return ""
    return str(written) if written else ""


def _start(
    repo: Path, t: T.Template, item: str, caller: str, depth: int, launcher: Launcher | None = None
) -> O.Outcome:
    """Reserve a unique lane, claim the item for it and start its supervisor (``launcher``)."""
    log, cfg, st = _load(repo, caller)
    try:
        entry = _reserve(repo, cfg, t, item, caller, depth, log, st)
    except naming.NameRefused as exc:
        retry = f"ddflow spawn --run --template {shlex.quote(t.name)} --item {shlex.quote(item)}"
        return _refused([R.Refusal(**P.identity_refusal(exc, retry))])
    except OSError as exc:
        return O.failed("spawn", f"the lane registry could not allocate an identity: {exc}")
    _hear_the_end(repo, caller)
    lane = entry.lane
    got = claim(repo, item, agent=lane, note=f"spawned by {caller}: lane {lane}")
    if got.exit != O.OK:
        _discard_reservation(repo, lane)
        reason = got.reason or "the claim was refused"
        return O.refused("spawn", f"the claim was refused: {reason}", refused=[], text=reason)
    holder = got.data.get("holder") or lane
    worktree = got.data.get("worktree") or ""
    try:
        # claim can be slow: allow the full supervisor startup grace from here
        admitted = REG.update_if_current(
            repo, lane, entry, holder=holder, worktree=worktree, started_at=CLOCK.wall()
        )
    except OSError as exc:
        why = f"the claimed lane could not be registered: {exc}"
        released = release(repo, item, note=f"spawn {lane} was not registered", agent=holder)
        if released.ok:
            _discard_reservation(repo, lane)
        else:
            why += (
                f"\nThe lease release for {holder} failed: {released.reason}. "
                f"Inspect the preserved reservation and run ddflow recover --item {item} --plan."
            )
        return O.failed("spawn", why)
    if admitted is None:
        return _overtaken(repo, item, lane, holder)
    entry = admitted
    brief_file = launch_brief(repo, item, lane, caller)
    job = _detach(repo, entry, caller, launcher)
    if job.exit != O.OK:
        return job
    pid = int(job.data["pid"])
    # the SUPERVISOR records its own pid and start time (spawn_supervise): the job's pid is its
    # `sh` wrapper, and two writers of one file lose updates, so this verb writes none after the start
    text = (
        f"started lane {lane} on {item}: job pid {pid}, worktree {worktree}, "
        f"log {entry.log}\n  watch: ddflow spawn status {lane}"
        + (f"\n  brief kept at {brief_file}" if brief_file else "")
    )
    return O.ok(
        "spawn",
        text=text,
        lane={
            "id": lane, "pid": pid, "log": entry.log, "worktree": worktree, "holder": holder,
            "item": item, "template": t.name, "job": job.data.get("id", ""),
            "poll": f"ddflow spawn status {lane}",
        },
    )  # fmt: skip


def _overtaken(repo: Path, item: str, lane: str, holder: str) -> O.Outcome:
    """The lane's entry is no longer the one this call admitted (a `spawn stop` settled it while
    the claim ran): start nothing, and free the claim unless another run of the lane is live."""
    why = f"lane {lane} changed while its claim ran; nothing was started"
    try:
        with REG.locked(repo, lane):  # no resume is admitted between the look and the release
            now = REG.read(repo, lane)
            if now is None or now.state not in REG.LIVE_STATES:
                if kept := SET.free(repo, item, holder, lane, holder):
                    why += f"; {kept}"
    except REG.LockTimeout:
        why += f"; its claim was not released: ddflow recover --item {item} --plan"
    return _refused([R.Refusal("changed", why, f"ddflow spawn status {lane}")])


def _roll_back(repo: Path, before: REG.Entry, admitted: REG.Entry, claimed_by: str = "") -> bool:
    """Put the ended entry back after a resume that started nothing, give back the claim it took
    (``claimed_by``) and drop a stop queued for it, only while the entry is still this call's. False
    when it changed meanwhile or its lock stayed busy: nothing is written, and `spawn stop` settles
    a lane left `starting` with no process."""
    try:
        with REG.locked(repo, before.lane):  # no other run is admitted while this is undone
            now = REG.read(repo, before.lane)
            if now is None or now.to_dict() != admitted.to_dict():
                return False  # someone else's entry now: its claim and queued stop are theirs
            REG.write(before)  # first: a write that fails keeps the claim and the queued stop
            REG.clear_stop(repo, before.lane)
            if claimed_by:  # as a failed start does
                SET.free(repo, before.item, claimed_by, before.lane, claimed_by)
    except REG.LockTimeout:
        return False
    return True


def supervisor_argv(repo: Path, lane: str) -> list[str]:
    """The argv of the lane's supervisor: what every launcher runs, whatever holds the process."""
    return [sys.executable, "-m", SUPERVISOR, str(repo.resolve()), lane]


def _detached(repo: Path, entry: REG.Entry, caller: str) -> O.Outcome:
    """The default launcher: the one detached job launcher (its own session, a log, a job record)."""
    command = " ".join(shlex.quote(a) for a in supervisor_argv(repo, entry.lane))
    return job_detach(
        repo, entry.item, command, cwd=str(repo), log_file=entry.log, agent=caller,
        resume=f"ddflow spawn status {entry.lane}",
    )  # fmt: skip


#: A launcher starts the supervisor of an admitted, claimed, registered lane and answers an Outcome
#: whose ``data["pid"]`` is the process it started (a backend such as tmux supplies its own).
Launcher = Callable[[Path, REG.Entry, str], O.Outcome]


def _detach(
    repo: Path, entry: REG.Entry, caller: str, launcher: Launcher | None = None
) -> O.Outcome:
    """Start the lane's supervisor with ``launcher`` (default: the one detached job launcher): its
    outcome (exit 0, its ``pid``), or a failed Outcome (the entry marked failed, the item released)."""
    lane, item = entry.lane, entry.item
    job = (launcher or _detached)(repo, entry, caller)
    if job.exit != O.OK:
        why = f"the supervisor did not start: {job.reason}"
        # Keep STARTING through cleanup: a later resume must not renew a lease this failure releases.
        release(repo, item, note=f"spawn {lane} did not start", agent=entry.holder or lane)
        REG.update(repo, lane, state=REG.FAILED, detail=why)
        if (getattr(job, "data", None) or {}).get(
            "unavailable"
        ):  # could not run is not a failure to run: keep the exit 2
            return O.nothing("spawn", why, unavailable=True)
        return O.failed("spawn", why)
    return job


def _live_note(t: REG.Truth) -> str:
    """The supervisor a `live` refusal cites: its pid and how long it has run."""
    if not t.live:
        return ""
    return f"supervisor pid {t.pid or 'not yet recorded'}, running for {t.age_s:.0f}s"


def _resume_refusals(
    repo: Path, cfg: Any, st: Any, e: REG.Entry, ended: Any, caller: str
) -> tuple[list[R.Refusal], T.Template | None]:
    """Every reason ``e`` may not be resumed (the resume judgement, then every --run refusal),
    and the template the resume would start."""
    inp, t = _inputs(
        repo, cfg, st, template=e.template, item=e.item, caller=caller, depth=max(0, e.depth - 1)
    )
    desc = PR.descriptor(t.harness, repo) if t else None
    flag = desc.headless.resume_flag if desc is not None and desc.headless is not None else ""
    truth = REG.truth(e, CLOCK.wall())
    refs = RSM.refusals(
        e.lane, e, ended, live=truth.live, live_note=_live_note(truth), resume_flag=flag,
        max_resumes=cfg.spawn.max_resumes,
        worktree_exists=bool(e.worktree) and Path(e.worktree).is_dir(),
        home_kept=not (desc is not None and desc.mcp is not None and desc.mcp.config_file),
        harness_now=t.harness if t else "",
    )  # fmt: skip
    if refs and refs[0].code == "live":
        return refs, t
    refs += R.refusals(inp)
    if t is None and not refs:
        refs.append(R.Refusal("no_template", f"no lane template {e.template!r}", "ddflow lanes"))
    return refs, t


def _relook(repo: Path, lane: str, seen: REG.Entry) -> REG.Entry | None:  # None: entry gone
    """The lane read again after a `live` refusal: the entry to judge afresh when its supervisor
    has exited since the first look (never a refusal on a stale picture), else ``seen``."""
    again = REG.read(repo, lane)
    if again is None:
        return None  # the lane's entry is gone: nothing to refuse on
    return seen if REG.truth(again, CLOCK.wall()).live else again


def resume(repo: Path, lane: str, task: str = "", agent: str = "") -> O.Outcome:
    """``spawn resume <lane> [--task T]``: re-invoke an ended lane's agent session, same identity,
    worktree and lease, through the same supervisor; refused (nothing started) by the resume
    judgement (``services.spawn.resume``) and by every ``--run`` refusal."""
    repo = Path(repo)
    e = REG.read(repo, lane)
    if e is None:
        names = ", ".join(x.lane for x in REG.entries(repo)[-5:]) or "none"
        return O.failed("spawn.resume", f"no spawned lane {lane!r} (known: {names})")
    log, cfg, st = _load(repo, agent)
    ended = EN.ended_by_lane(log.read_all()).get(lane, ("", None))[1]
    refs, t = _resume_refusals(repo, cfg, st, e, ended, log.agent_id)
    if refs and refs[0].code == "live":
        again = _relook(repo, lane, e)
        if again is None:
            return O.failed("spawn.resume", f"no spawned lane {lane!r} any more: its entry is gone")
        if again is not e:
            e = again
            ended = EN.ended_by_lane(log.read_all()).get(lane, ("", None))[1]
            refs, t = _resume_refusals(repo, cfg, st, e, ended, log.agent_id)
    if refs or t is None:
        return _refused(refs)
    session = RSM.session_of(ended)
    changes = {
        "state": REG.STARTING, "session": session, "task": RSM.prompt(e.item, task),
        "resumes": e.resumes + 1, "digest": t.digest(), "supervisor_pid": 0, "supervisor_start": "",
        "events_offset": REG.events_size(repo, lane),
        "lane_pid": 0, "started_at": CLOCK.wall(), "ended_at": 0.0, "detail": f"resuming session {session}",
    }  # fmt: skip
    if REG.serialized_size(replace(e, **changes)) > REG.MAX_ENTRY_BYTES - REG.ENTRY_HEADROOM:
        return _refused(
            [
                R.Refusal(
                    "task_too_large",
                    f"the resumed registry entry would exceed {REG.MAX_ENTRY_BYTES - REG.ENTRY_HEADROOM} bytes: "
                    "shorten the continuation task",
                    f"ddflow spawn resume {lane} --task <shorter continuation>",
                )
            ]
        )
    # Reserve the transition before claiming: prune cannot remove STARTING, and a failed claim
    # rolls back only our exact reservation. A removed/changed entry therefore has no side effect.
    entry = REG.update_if_current(repo, lane, e, **changes)
    if entry is None:
        return _refused(
            [
                R.Refusal(
                    "superseded",
                    f"lane {lane} changed while its resume was being admitted; nothing was started",
                    f"ddflow spawn status {lane}",
                )
            ]
        )
    holder = e.holder or lane
    got = admitted = None
    try:
        got = claim(repo, e.item, agent=holder, note=f"spawn resume {lane} by {log.agent_id}")
        if got.exit == O.OK:  # the start grace counts from here: a claim can be slow
            admitted = REG.update_if_current(repo, lane, entry, started_at=CLOCK.wall())
    except BaseException:  # nothing started: the lane stays resumable, the error stays the caller's
        _roll_back(repo, e, entry, holder if got is not None and got.exit == O.OK else "")
        raise
    if got.exit != O.OK:
        reason = got.reason or "the claim was refused"
        if not _roll_back(repo, e, entry):
            reason += (
                "; the registry entry was not rolled back (it changed, or its lock stayed busy): "
                f"ddflow spawn status {lane} names the next call"
            )
        return O.refused(
            "spawn.resume", f"the claim was refused: {reason}", refused=[], text=reason
        )
    if admitted is None:
        return _overtaken(repo, e.item, lane, holder)
    job = _detach(repo, admitted, log.agent_id)
    if job.exit != O.OK:
        return job
    pid = int(job.data["pid"])
    text = (
        f"resumed lane {lane} on {e.item} (session {session}, resume {e.resumes + 1}): job pid "
        f"{pid}, worktree {e.worktree}\n  watch: ddflow spawn wait {lane}"
    )
    return O.ok(
        "spawn.resume", text=text,
        lane={"id": lane, "pid": pid, "session": session, "item": e.item, "worktree": e.worktree,
              "holder": e.holder, "resumes": e.resumes + 1, "poll": f"ddflow spawn wait {lane}"},
    )  # fmt: skip


def run(
    repo: Path, *, template: str, item: str, depth: int = 0, agent: str = "",
    launcher: Launcher | None = None,
) -> O.Outcome:  # fmt: skip
    """Start one worker lane from an approved template, detached; see the module docstring.
    ``launcher`` is how the supervisor is held (a backend's own: tmux); every refusal, the claim and
    the registry are the same whatever launcher runs it."""
    repo = Path(repo)
    log, cfg, st = _load(repo, agent)
    inp, t = _inputs(repo, cfg, st, template=template, item=item, caller=log.agent_id, depth=depth)
    if refs := R.refusals(inp):
        return _refused(refs)
    if t is None:  # refusals() names a missing template; this only narrows the type
        return O.failed("spawn", f"no lane template {template!r}")
    _prune(repo, cfg)
    return _start(repo, t, item, log.agent_id, inp.caller_depth, launcher)


def _prune(repo: Path, cfg: Any) -> None:
    """XA-spawn-prune: bound the ended lanes' files (spawn.keep_ended) before a new lane adds its
    own. Best effort: a lane whose files cannot all be removed stays for the next run, and no
    pruning problem refuses the spawn. (Plan briefs are bounded by age where they are written.)"""
    try:
        REG.prune(repo, keep=cfg.spawn.keep_ended, now=CLOCK.wall())
    except (OSError, ValueError, RuntimeError):
        return


def _shown(e: REG.Entry, now: float) -> str:
    """The state `spawn status` reports: the registry's one judgement (`REG.truth`), the same
    `spawn resume` reads, so the two cannot disagree."""
    return REG.truth(e, now).state


def _listing(repo: Path, cap: int) -> O.Outcome:
    """`spawn status` with no lane: the known lanes, newest first, at most ``cap``
    (`spawn.list_rows`), each in the state `spawn status <lane>` reports."""
    try:
        every = sorted(REG.all_entries(repo), key=lambda e: (e.started_at, e.lane), reverse=True)
    except OSError as exc:
        return O.failed("spawn.status", f"the lane directory cannot be read: {exc}")
    now = CLOCK.wall()
    rows = [
        {
            "id": e.lane, "state": _shown(e, now), "item": e.item,
            "template": e.template, "master": e.master,
        }
        for e in every[: max(0, cap)]
    ]  # fmt: skip
    for r in rows:
        if r["state"] == "gone":
            r["next"] = f"ddflow spawn stop {r['id']}"  # the recovery call, structured
    more = len(every) - len(rows)
    lines = [f"{r['id']}: {r['state']} (item {r['item']}, template {r['template']})" for r in rows]
    lines += [
        f"  {r['id']} is unsettled: `ddflow spawn stop {r['id']}` settles it"
        for r in rows
        if r["state"] == "gone"
    ]
    if more > 0:
        lines.append(f"+{more} older lane(s)")
    text = "\n".join(lines) or "no spawned lanes"
    return O.ok("spawn.status", text=text, lane={"lanes": rows, "more": max(0, more)})


def status(repo: Path, lane: str, agent: str = "") -> O.Outcome:
    """What the registry and the lane's events file say about ``lane``; read-only."""
    repo = Path(repo)
    if not lane:
        return _listing(repo, _load(repo, agent)[1].spawn.list_rows)
    e = REG.read(repo, lane)
    if e is None:
        names = ", ".join(x.lane for x in REG.entries(repo)[-5:]) or "none"
        return O.failed("spawn.status", f"no spawned lane {lane!r} (known: {names})")
    seen = REG.truth(e, CLOCK.wall())  # ONE probe: the state and the liveness below agree
    alive, state = seen.alive, seen.state
    events = REG.read_events(repo, lane, TAIL_EVENTS)
    data = {
        **e.to_dict(),
        "id": e.lane,
        "state": state,
        "supervisor_alive": alive,
        "events": events,
    }
    del data["lane"]
    lines = [
        f"lane {e.lane}: {state} (item {e.item}, template {e.template}, master {e.master})",
        f"  supervisor pid {e.supervisor_pid} ({'alive' if alive else 'not running'}), "
        f"agent pid {e.lane_pid or 'not started'}",
        f"  worktree {e.worktree}\n  log {e.log}",
    ]
    if e.detail:
        lines.append(f"  {e.detail}")
    if state == "gone":
        data["next"] = f"ddflow spawn stop {e.lane}"
        lines.append(
            f"  unsettled: supervisor gone without an end record; settle it with `{data['next']}` "
            f"(refused while the agent pid still runs), then `ddflow spawn resume {e.lane}`"
        )
    lines += [f"  event {r.get('event')}: {r.get('fields')}" for r in events[-5:]]
    return O.ok("spawn.status", text="\n".join(lines), lane=data)


def stop(repo: Path, lane: str, agent: str = "") -> O.Outcome:
    """Ask the lane's supervisor to stop its agent: the interrupt first, then a stop after
    ``lanes.stop_grace_s`` (the supervisor's SIGTERM handler). The only process signalled is the
    supervisor pid the registry says ddflow started, re-proven (its start time) just before the
    signal; the answer is "stopping", the lane's end is read with ``spawn status``."""
    repo = Path(repo)
    e = REG.read(repo, lane)
    known = ", ".join(x.lane for x in REG.entries(repo)[-5:])
    v = ST.judge(
        lane, e, supervisor_alive=e is not None and REG.supervisor_alive(e), known=known,
        starting=e is not None and REG.live(e, CLOCK.wall()),
        agent_alive=SET.agent_alive(e), launcher_alive=SET.launcher_alive(repo, e, agent),
    )  # fmt: skip
    if not v.ok:
        why = f"{v.code}: {v.reason} -- next: {v.next}"
        return O.refused(
            "spawn.stop", why, lane={}, text=f"spawn stop refused, nothing signalled:\n  {why}"
        )
    if v.settle:
        return SET.settle(repo, e, agent)  # type: ignore[arg-type]  # settle implies an entry
    pid = v.pid
    if v.queued:  # still starting: the marker is read once its handler is in place
        if not REG.request_stop(repo, lane):
            why = (
                f"the stop marker for {lane} could not be written -- next: ddflow spawn stop {lane}"
            )
            return O.failed("spawn.stop", why)
        e = REG.read(repo, lane)  # it may have registered (or ended) while the marker was written
        if e is None or e.state not in REG.LIVE_STATES:
            REG.clear_stop(repo, lane)  # an end that ran before the marker would never clear it
            why = f"ended: lane {lane} ended before the stop could be queued -- next: ddflow spawn status {lane}"
            return O.refused("spawn.stop", why, lane={}, text=why)
        pid = e.supervisor_pid if REG.supervisor_alive(e) else 0
        if e.supervisor_pid and not pid:  # it registered, then ended: a marker would never be read
            REG.clear_stop(repo, lane)
            why = f"gone: the supervisor of {lane} ended before it could be signalled"
            return O.refused("spawn.stop", why, lane={}, text=why)
    elif e is None or not REG.supervisor_alive(e):
        why = f"gone: the supervisor of {lane} ended before it could be signalled"
        return O.refused("spawn.stop", why, lane={}, text=why)
    if pid and not _proc.signal_pid(pid, signal.SIGTERM):
        REG.clear_stop(repo, lane)
        why = f"gone: the supervisor of {lane} ended before it could be signalled"
        return O.refused("spawn.stop", why, lane={}, text=why)
    _log, cfg, _st = _load(repo, agent)
    grace = cfg.lanes.stop_grace_s
    text = (
        f"stopping lane {lane}: interrupt sent, a stop follows after {grace}s if the agent "
        f"keeps running\n  watch: ddflow spawn status {lane}"
        if pid
        else f"stop queued for lane {lane}: it is still starting and reads the request as it "
        f"starts\n  watch: ddflow spawn status {lane}"
    )
    return O.ok(
        "spawn.stop", text=text,
        lane={"id": lane, "supervisor_pid": pid, "queued": v.queued, "stop_grace_s": grace,
              "poll": f"ddflow spawn status {lane}"},
    )  # fmt: skip
