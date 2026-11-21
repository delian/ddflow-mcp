"""`ddflow spawn --plan` and the MCP view action `spawn`: a plan for starting a worker. Read.

XA-spawn-plan. Resolves what the planner needs (the caller's harness, whether ddflow runs
remotely, the worker's facts and binary, the item and its brief, a model route and the NAME of its
key) and hands it to the pure planner (`services.spawn.plan`). It starts nothing, claims nothing
and writes nothing: the run verb is XA-spawn-run. A refused plan is exit 3 with the exact next
call in each entry (r-no-shell: a caller that cannot run it itself is told what to run).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..adapters import env as _env
from ..adapters import fs as _fs
from ..core import outcome as O
from ..services import harnessreg, modelreg
from ..services.lanes import endpoint as E
from ..services.perf.env import in_container
from ..services.spawn import facts as F
from ..services.spawn import plan as P
from ..services.spawn import render as R
from . import spawn_run as SR
from ._base import _load
from .briefing import agent_brief
from .model_cmds import LOCAL

PERSON = "person"
AUTO = "auto"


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
    repo: Path, st: Any, spec: P.Spec, agent: str
) -> tuple[P.ItemInfo | None, str, str]:
    """(the item, its lane brief, why the brief could not be rendered or "")."""
    if not spec.item:
        return None, spec.task, ""
    it = st.items.get(spec.item)
    if it is None or it.removed:
        return None, spec.task, ""
    got = agent_brief(
        repo, item=spec.item, for_agent=P.agent_name(spec), note=spec.task, agent=agent
    )
    item = P.ItemInfo(spec.item, it.worktree or "")
    if got.exit:
        return item, "", got.reason or "the brief renderer refused"
    return item, got.data.get("brief", ""), ""


def _inputs(repo: Path, spec: P.Spec, master: str, remote: bool, agent: str) -> P.Inputs:
    _log, cfg, st = _load(repo, agent)
    who, by_agent = _master(master, _env.DEFAULT.snapshot())
    facts = F.load(spec.worker)
    item, brief, why = _item_and_brief(repo, st, spec, agent)
    return P.Inputs(
        spawn=cfg.spawn,
        repo=str(Path(repo).resolve()),
        master=who,
        caller_agent=by_agent,
        remote=_remote(cfg.spawn.where, remote),
        facts=facts,
        binary=(_fs.which(facts.binary) or "") if facts else "",
        brief=brief,
        item=item,
        route=_route(Path(repo), spec),
        budget_ceiling=cfg.swarm.launch_max_budget_usd,
        master_run_with=F.run_with(who) if who else "",
        worker_known=F.known(spec.worker),
        brief_problem=why,
    )


def _shape(out: O.Outcome) -> O.Outcome:
    """The same keys in every mode (the CLI prints an absent payload key as null, the MCP omits
    it): `plan` and `lane` are objects, `refused` a list."""
    plan = out.data.get("plan")
    from_plan = plan.get("refused") if isinstance(plan, dict) else None
    for key, empty in (("plan", {}), ("lane", {}), ("refused", from_plan or [])):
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
    agent: str = "",
) -> O.Outcome:
    """`--plan`: the plan for a worker spec (starts nothing); `--run`: start a detached worker from
    an approved template; `status <lane>`: read a started lane. A refusal names the next call."""
    if run:
        return SR.run(Path(repo), template=template, item=item, depth=depth, agent=agent)
    if verb == "status":
        return SR.status(Path(repo), lane, agent)
    if verb == "stop":
        return SR.stop(Path(repo), lane, agent)
    if not plan:
        nxt = "ddflow spawn --plan --worker <harness> --model <model>"
        return O.refused(
            "spawn",
            f"pass --plan (a plan), --run --template T --item I (start a worker), `status <lane>` or `stop <lane>`. "
            f"Next: {nxt}",
            plan=None,
            text=f"spawn needs --plan, --run, status or stop; next call: {nxt}",
        )
    if not worker:
        return O.refused("spawn", "a plan needs --worker <harness>", plan=None, text="")
    given = "" if master in ("", AUTO) else master
    spec = P.Spec(
        worker, model, route, effort, permissions, budget_usd, item, worktree, task, depth, given
    )
    inp = _inputs(Path(repo), spec, master, remote, agent)
    plan_ = P.plan(spec, inp)
    if not plan_.ready and not plan_.refused:  # cannot happen: ready is false only with a refusal
        plan_.refused.append(
            {"code": "no_route", "reason": "no plan", "next": "ddflow spawn --help"}
        )
    data = plan_.to_dict()
    text = R.text(data, inp.spawn.brief_chars)
    if plan_.refused:
        why = "; ".join(f"{r['code']}: {r['reason']} -- next: {r['next']}" for r in plan_.refused)
        return O.refused("spawn", why, plan=data, text=text)
    return O.ok("spawn", plan=data, text=text)


def spawn(repo: Path, **kw: Any) -> O.Outcome:
    """`_dispatch` with the same payload keys in every mode (see `_shape`)."""
    return _shape(_dispatch(repo, **kw))
