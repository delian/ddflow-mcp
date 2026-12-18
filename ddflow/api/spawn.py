"""`ddflow spawn --plan` and the MCP view action `spawn`: a plan for starting a worker. Read.

XA-spawn-plan. Resolves what the planner needs (the caller's harness, whether ddflow runs
remotely, the worker's facts and binary, the item and its brief, a model route and the NAME of its
key, whether `spawn --run` could start the worker: the knob, the kill file, the approved
templates, AA-spawn-plan-fixes) and hands it to the pure planner (`services.spawn.plan`). Planning
writes git-ignored identity locks and expiring plan reservations in the project. It also writes the
brief file a `{prompt_file}` argv reads under `.ddflow/local/spawn/briefs/` when ddflow runs on the
caller's machine. The caller receives launch instructions and owns any subsequent claim or start.
A refused plan is exit 3 with the exact next call in each entry (r-no-shell: a caller that cannot
run it itself is told what to run). That no-start guarantee is `--plan`'s: the one-call ENGINE
(`--worker W --item I` with neither `--plan` nor `--run`, P-spawn.engine) claims and starts the
supervised lane when the plan's route is `run` (and waits for it with `--blocking`, when
`spawn.allow_blocking` allows); for any other route it starts nothing and returns the instruction.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from ..adapters import env as _env
from ..adapters import fs as _fs
from ..adapters.clock import DEFAULT as _clock
from ..core import naming as N
from ..core import outcome as O
from ..core.digest import content_digest
from ..core.schedule import needs_tree
from ..infra import container as _container
from ..infra import fsio as _fsio
from ..infra import hostinfo as H
from ..infra import worktree as _W
from ..services import harnessreg, modelreg
from ..services.lanes import endpoint as E
from ..services.lanes import launch_template as T
from ..services.perf.env import in_container
from ..services.spawn import choose as CH
from ..services.spawn import facts as F
from ..services.spawn import plan as P
from ..services.spawn import render as R
from ..services.spawn import run as RUN
from . import spawn_any as SANY
from . import spawn_result as SRES
from . import spawn_run as SR
from ._base import _load
from .briefing import agent_brief
from .model_cmds import LOCAL

PERSON = "person"
AUTO = "auto"
#: Where a plan keeps the brief a `{prompt_file}` argv reads (git-ignored, one file per worker name).
BRIEFS = LOCAL / "spawn" / "briefs"


def _master(master: str, environ: Any) -> tuple[str, bool]:
    """(harness id, caller is an agent): ``person`` is a human at a terminal, ``auto`` reads the
    harness's own session variable, anything else names the calling harness."""
    if master == PERSON:
        return "", False
    if master in ("", AUTO):
        found = harnessreg.detect(environ)
        return found, bool(found)
    return master, True


def _remote(where: str, forced: bool) -> bool:
    return forced or where == "remote" or (where == "auto" and in_container())


def _route(repo: Path, spec: P.Spec) -> P.RouteInfo | None:
    """The model-catalog route, its model argument and whether its key NAME resolves here."""
    if not spec.route:
        return None
    cat = modelreg.load(local_dir=repo / LOCAL)
    if spec.route not in cat.route:
        return None
    ep = E.resolve(cat, spec.route, spec.model, require_tools=False)
    if not isinstance(ep, E.Endpoint):
        return P.RouteInfo(spec.route, "", problem=str(getattr(ep, "reason", "") or "unavailable"))
    key_ok = bool(E.resolve_key(ep)) if ep.api_key_env else True  # a keyless endpoint needs none
    return P.RouteInfo(spec.route, E.model_arg(ep), ep.api_key_env, key_ok)


def _item_and_brief(
    repo: Path, cfg: Any, st: Any, spec: P.Spec, agent: str, worker_name: str = ""
) -> tuple[P.ItemInfo | None, str, str]:
    """(the item, its lane brief, why the brief could not be rendered or "")."""
    if not spec.item:
        return None, spec.task, ""
    it = st.items.get(spec.item)
    if it is None or it.removed:
        return None, spec.task, ""
    got = agent_brief(
        repo,
        item=spec.item,
        for_agent=worker_name or P.agent_name(spec),
        note=spec.task,
        agent=agent,
    )
    tree = bool(cfg.worktree.enabled) and needs_tree(it)  # what `claim` decides (no-worktree tag)
    item = P.ItemInfo(
        spec.item,
        _worktree(repo, it.worktree or ""),
        _planned(repo, cfg, spec.item) if tree else "",
        tree=tree,
    )
    if got.exit:
        return item, "", got.reason or "the brief renderer refused"
    return item, got.data.get("brief", ""), ""


def _worktree(repo: Path, stored: str) -> str:
    """The item's recorded worktree as an absolute path on this machine ("" = none)."""
    return str(_W.load_path(Path(repo), stored)) if stored else ""


def _planned(repo: Path, cfg: Any, item: str) -> str:
    """The worktree `ddflow claim` creates for ``item`` (worktree.root / the item's safe name)."""
    try:
        root = Path(_W.repo_root(repo))
        base = (root / _container.default_worktree_root(cfg.worktree.root)).resolve()
    except (OSError, ValueError, RuntimeError):  # not a git checkout (GitError): the repo
        return ""
    return str(base / _W.safe_name(item))


#: Refusal codes the plan reports by themselves (the switch) or that only an item can settle.
_SWITCH = frozenset({"kill_file", "disabled"})


def _run_info(
    repo: Path, cfg: Any, st: Any, worker: str, item: str, caller: str, depth: int
) -> P.RunInfo:
    """Whether `spawn --run` could start ``worker``: the knob, the kill file and each lane template
    for it, judged by the SAME refusals `--run` applies (`spawn_run._inputs` + `services.spawn.run`:
    approval, template problems, budget ceiling, route and key NAME, endpoint slots, caps)."""
    templates, notes = T.load(repo / cfg.swarm.launch_templates_file, repo)
    approved, unapproved, broken, serves = [], [], [], []
    for name, t in sorted(templates.items()):
        if t.harness != worker:
            continue
        inp, _t = SR._inputs(repo, cfg, st, template=name, item=item, caller=caller, depth=depth)
        refs = [
            r for r in RUN.refusals(inp)
            if r.code not in _SWITCH and not (r.code == "no_item" and not item)
        ]  # fmt: skip
        if not refs:
            approved.append(name)
            serves.append((name, t.model, t.route))
        elif all(r.code == "unapproved" for r in refs):
            unapproved.append((name, "; ".join(r.reason for r in refs)))
        else:
            broken.append((name, "; ".join(f"{r.code}: {r.reason}" for r in refs)))
    return P.RunInfo(
        enabled=bool(cfg.spawn.enabled),
        kill_file=cfg.spawn.kill_file,
        kill_file_present=(repo / cfg.spawn.kill_file).exists(),
        approved=tuple(approved),
        unapproved=tuple(unapproved),
        broken=tuple(broken),
        serves=tuple(serves),
        notes=tuple(notes),
        wait_max_s=cfg.lanes.run_wall_s + cfg.lanes.stop_grace_s if cfg.lanes.run_wall_s else 0,
    )


def prune_briefs(repo: Path, *, max_age_s: int, now: float) -> list[Path]:
    """XA-spawn-prune: remove the plan brief files last written more than ``max_age_s`` ago,
    oldest first. Age, not a count: a brief is an INPUT a planned worker may not have read yet,
    so a burst of plans never pushes out a pending one; planning the same brief again rewrites
    it and restarts its age. ``max_age_s`` 0 (or less) removes nothing. A file that cannot be
    removed stays for the next plan."""
    if max_age_s <= 0:
        return []
    d = Path(repo) / BRIEFS
    try:
        aged = [(p.stat().st_mtime, p) for p in d.iterdir() if p.is_file()]
    except OSError:
        return []
    gone: list[Path] = []
    for mtime, p in sorted(aged):
        if now - mtime <= max_age_s:
            break
        try:
            p.unlink(missing_ok=True)
        except OSError:
            continue
        gone.append(p)
    return gone


def _brief_file(
    repo: Path,
    spec: P.Spec,
    facts: Any,
    brief: str,
    remote: bool,
    max_age_s: int,
    worker_name: str = "",
) -> tuple[str, bool]:
    """(where a `{prompt_file}` argv reads the brief, whether it was written there). Remote: a path
    relative to the worker's cwd for the caller to write; local: written here, private (0600).
    Either way the briefs here older than ``max_age_s`` (`spawn.brief_max_age_s`) go first."""
    if facts is None or F.PROMPT_FILE not in facts.argv:
        return "", False
    # named by its content too: two plans for one worker with different briefs never share a file
    rel = BRIEFS / f"{worker_name or P.agent_name(spec)}-{content_digest(brief, length=12)}.md"
    # bound what is here first, on both routes; a remote caller's copy on its own machine is its own
    prune_briefs(Path(repo), max_age_s=max_age_s, now=_clock.wall())
    if remote:
        return rel.as_posix(), False
    path = (Path(repo) / rel).resolve()
    try:
        _fsio.atomic_write(path, brief, mode=0o600)
    except OSError:
        return "", False  # the planner then refuses the process route and says why
    return str(path), True


def _inputs(repo: Path, spec: P.Spec, master: str, remote: bool, agent: str) -> P.Inputs:
    log, cfg, st = _load(repo, agent)
    who, by_agent = _master(master, _env.DEFAULT.snapshot())
    facts = F.load(spec.worker)
    taken = SR.taken_names(repo, log, st)
    # Adoption explicitly reuses existing work. Starting a child is fresh even if its
    # caller happens to be the item's lease holder.
    current = SR.current_name(st, spec.item, log.agent_id) if spec.worktree == "adopt" else ""
    hostname = H.hostname()
    name = P.agent_name(
        spec,
        config=cfg.naming,
        taken=taken,
        current=current,
        hostname=hostname,
        reserve=lambda candidate: SR.reserve_plan_name(repo, cfg, candidate),
    )
    item, brief, why = _item_and_brief(repo, cfg, st, spec, agent, name)
    far = _remote(cfg.spawn.where, remote)
    brief_file, written = (
        _brief_file(repo, spec, facts, brief, far, cfg.spawn.brief_max_age_s, name)
        if not why
        else ("", False)
    )
    return P.Inputs(
        spawn=cfg.spawn,
        repo=str(Path(repo).resolve()),
        master=who,
        caller_agent=by_agent,
        remote=far,
        facts=facts,
        binary=(_fs.which(facts.binary) or "") if facts else "",
        brief=brief,
        item=item,
        route=_route(Path(repo), spec),
        budget_ceiling=cfg.swarm.launch_max_budget_usd,
        master_run_with=F.run_with(who) if who else "",
        worker_known=F.known(spec.worker),
        brief_problem=why,
        run=_run_info(Path(repo), cfg, st, spec.worker, spec.item, log.agent_id, spec.depth),
        brief_file=brief_file,
        brief_written=written,
        naming=cfg.naming,
        taken_names=taken,
        current_name=current,
        hostname=hostname,
        agent_name=name,
    )


def _shape(out: O.Outcome) -> O.Outcome:
    """The same keys in every mode (the CLI prints an absent payload key as null, the MCP omits
    it): `plan` and `lane` are objects, `refused` a list."""
    plan = out.data.get("plan")
    from_plan = plan.get("refused") if isinstance(plan, dict) else None
    for key, empty in (("plan", {}), ("lane", {}), ("refused", from_plan or []), ("engine", {})):
        if out.data.get(key) is None:
            out.data[key] = empty
    return out


def _dispatch(  # noqa: PLR0913 -- one parameter per field of the worker spec
    repo: Path,
    *,
    plan: bool = False,
    run: bool = False,
    verb: str = "",
    lane: str = "",
    template: str = "",
    worker: str = "",
    master: str = AUTO,
    native_tool: str = "",
    model: str = "",
    route: str = "",
    effort: str = "",
    permissions: str = "",
    budget_usd: float | None = None,
    item: str = "",
    worktree: str = "new",
    task: str = "",
    remote: bool = False,
    depth: int = 0,
    result: bool = False,
    timeout_s: float | None = None,
    blocking: bool = False,
    cursor: str = "",
    agent: str = "",
) -> O.Outcome:
    """`--plan`: the plan for a worker spec (starts nothing); `--run`: start a detached worker from
    an approved template; `status <lane>`: read a started lane. A refusal names the next call."""
    if run:
        return SR.run(Path(repo), template=template, item=item, depth=depth, agent=agent)
    if verb == "status":
        if result:
            return SRES.result(Path(repo), lane, agent)
        return SR.status(Path(repo), lane, agent)
    if verb == "resume":
        return SR.resume(Path(repo), lane, task, agent)
    if verb == "wait" and not lane:  # AA-wait-lane-attention: all my lanes
        return SANY.wait_any(Path(repo), timeout_s, cursor, agent, "" if master == AUTO else master)
    if verb == "wait":
        return SRES.wait(Path(repo), lane, timeout_s, agent)
    if verb == "stop":
        return SR.stop(Path(repo), lane, agent)
    if not worker:
        nxt = "ddflow spawn --worker <harness> --item <item>  (or --plan to plan only)"
        return O.refused(
            "spawn",
            "name a worker: --worker <harness> (the engine plans and acts), with --plan (a plan "
            "only), or --run --template T --item I, `status|wait|stop|resume <lane>`. Next: " + nxt,
            plan=None,
            text=f"spawn needs --worker, --run or a lane verb; next call: {nxt}",
        )
    given = "" if master in ("", AUTO) else master
    spec = P.Spec(
        worker,
        model,
        route,
        effort,
        permissions,
        budget_usd,
        item,
        worktree,
        task,
        depth,
        given,
        native_tool=native_tool,
        blocking=blocking,
    )
    try:
        inp = _inputs(Path(repo), spec, master, remote, agent)
    except N.NameRefused as exc:
        row = P.identity_refusal(exc, P._again(spec))
        who, _ = _master(master, _env.DEFAULT.snapshot())
        data = P.Plan(worker=spec.worker, master=who, brief=spec.task, refused=[row]).to_dict()
        return O.refused(
            "spawn",
            f"{row['code']}: {exc} -- next: {row['next']}",
            plan=data,
            text=R.refusals(data),
            engine={} if plan else CH.choose(data).to_dict(),
        )
    except SR.IdentityRegistryError as exc:
        return O.failed("spawn", str(exc))
    plan_ = P.plan(spec, inp)
    if not plan_.ready and not plan_.refused:  # cannot happen: ready is false only with a refusal
        plan_.refused.append(
            {"code": "no_route", "reason": "no plan", "next": "ddflow spawn --help"}
        )
    data = plan_.to_dict()
    text = R.text(data, inp.spawn.brief_chars)
    if plan_.refused:
        why = "; ".join(f"{r['code']}: {r['reason']} -- next: {r['next']}" for r in plan_.refused)
        engine = {} if plan else CH.choose(data).to_dict()  # the one-call form says refuse too
        return O.refused("spawn", why, plan=data, text=text, engine=engine)
    if plan:
        return O.ok("spawn", plan=data, text=text)
    return _engine(Path(repo), data, text, inp, blocking, timeout_s, depth, agent)


def _engine(
    repo: Path,
    data: dict[str, Any],
    text: str,
    inp: P.Inputs,
    blocking: bool,
    timeout_s: float | None,
    depth: int,
    agent: str,
) -> O.Outcome:
    """P-spawn.engine: act on the plan's route (services.spawn.choose): start the supervised lane,
    or return the plan's instruction; ``blocking`` then waits for the lane (bounded)."""
    pick = CH.choose(data, blocking=blocking, allow_blocking=inp.spawn.allow_blocking)
    if (
        blocking
        and pick.action == CH.START
        and SRES.wait_limit(timeout_s, inp.spawn.wait_timeout_s) is None
    ):
        pick = CH.Choice(
            CH.REFUSE,
            f"--timeout must be a finite number of seconds, not {timeout_s!r}; next: repeat with "
            f"--timeout {inp.spawn.wait_timeout_s}, or drop --blocking and read the lane with "
            "ddflow spawn wait <lane>",
        )
    engine = pick.to_dict()
    if pick.action == CH.REFUSE:
        return O.refused(
            "spawn", pick.why, plan=data, engine=engine, text=f"{text}\nrefused: {pick.why}"
        )
    if pick.action == CH.INSTRUCT:
        return O.ok("spawn", plan=data, engine=engine, text=f"{text}\n{pick.why}")
    call = data["run"]["call"]
    args = call["mcp"]["arguments"]
    run = SR.run(repo, template=args["template"], item=args["item"], depth=depth, agent=agent)
    if run.ok:
        # The supervisor renders a separate brief for the claimed lane.
        data = {**data, "identity": P.identity_for(run.data["lane"]["holder"]), "brief": ""}
    started = replace(
        run, data={**run.data, "plan": data, "engine": engine}
    )  # never mutate a reply
    if started.exit != O.OK or not blocking:
        return started
    lane = started.data["lane"]["id"]
    got = SRES.wait(repo, lane, timeout_s, agent)
    return replace(
        got,
        data={
            **got.data,
            "plan": data,
            "engine": engine,
            "lane": {"id": lane, **got.data.get("lane", {})},
        },
    )


def spawn(repo: Path, **kw: Any) -> O.Outcome:
    """`_dispatch` with the same payload keys in every mode (see `_shape`)."""
    return _shape(_dispatch(repo, **kw))
