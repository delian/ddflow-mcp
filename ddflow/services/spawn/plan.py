"""The spawn plan: spawn-or-instruct for a worker agent. Pure: it starts nothing (XA-spawn-plan).

Given a worker spec (harness, model, route, effort, permissions, worktree, budget, task brief) and
the facts the caller resolved (`Inputs`: the config knobs, the harness facts, whether the binary is
here, whether ddflow runs remotely), `plan` returns what to do and refuses what it cannot do:

- ``mode`` ``run`` (route ``run``): ``spawn.enabled`` is on, no kill file, and a person approved a
  lane template for the worker that honours this spec: the exact supervised
  ``ddflow spawn --run --template T --item I`` call (CLI argv and MCP arguments); the lane runs
  where ddflow runs (on a remote server: on that host, in its own worktree there). ``run`` says,
  in every plan, whether that call is available and why not (the knob, the kill file, the
  templates by name) (AA-spawn-plan-fixes).
- ``mode`` ``spawn``: a person at a local shell, the binary present: ``launch`` names the route and
  the exact launch spec, unsupervised.
- ``mode`` ``instruct``: the caller is itself an agent, or ddflow runs remotely: the
  ``agent_action`` envelope (r-no-shell): the exact argv, cwd and expected outcome for the caller
  to run, and the call that records the result as ``agent_reported`` (r-remote-instructs-local).

A fact nobody read is listed in ``unverified``, never filled; a request the worker cannot honour,
or that a cap forbids, is a ``refused`` entry that names the exact next call (r-bounded-everything).
"""

from __future__ import annotations

import shlex
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from ...config_sections.naming import NamingConfig
from ...config_sections.spawn import SpawnConfig
from ...core import agentname, naming
from . import runroute as RR
from .facts import BINARY, BRIEF, PROMPT_FILE, Facts, native_safety_why, native_task_name
from .runroute import DIR, RunInfo

SCHEMA = "spawn_plan@1"
ENVELOPE = "agent_action@1"
WORKTREES = ("new", "adopt", "none")


@dataclass(frozen=True)
class Spec:
    """The worker the caller asks for."""

    worker: str
    model: str = ""
    route: str = ""  #: a model-catalog route id (a provider endpoint), "" = the harness's own
    effort: str = ""
    permissions: str = ""  #: a profile name of the worker harness, "" = the knob, else its default
    budget_usd: float | None = None
    item: str = ""
    worktree: str = "new"  #: new | adopt | none
    task: str = ""  #: free text added to the item's brief (the whole brief without an item)
    depth: int = 0  #: how deep the caller itself is (0 = the top; a spawned worker is 1)
    master: str = ""  #: the caller's harness as the caller wrote it ("" = not given: auto)
    native_tool: str = ""  #: the qualified native tool exposed in the caller's session
    blocking: bool = False  #: the caller requested waiting for a supervised run


@dataclass(frozen=True)
class ItemInfo:
    id: str
    worktree: str = ""  #: the worktree the item's lease already names (absolute), "" = none yet
    planned: str = ""  #: the worktree `ddflow claim` would create for it (absolute), "" = unknown
    tree: bool = True  #: a claim gives it a worktree (false: worktrees off, or a no-worktree tag)


@dataclass(frozen=True)
class RouteInfo:
    """A model-catalog route as the plan needs it: the model argument and the key NAME only."""

    id: str
    model_arg: str  #: `provider/model` for the worker's --model
    key_env: str = ""  #: the NAME of the key variable, "" = a keyless endpoint
    key_ok: bool = True  #: the key resolved on THIS machine (never its value)
    problem: str = ""  #: why the route cannot be used at all ("" = usable)


@dataclass(frozen=True)
class Inputs:
    """What the caller (the api) resolved; the planner reads nothing else."""

    spawn: SpawnConfig  #: the `[spawn]` knobs
    repo: str
    master: str  #: the caller's harness id, "" = a person at a terminal
    caller_agent: bool  #: the caller is itself an agent
    remote: bool  #: ddflow runs where it cannot touch the caller's shell and files
    facts: Facts | None
    binary: str  #: the worker's executable on THIS machine, "" = not found
    brief: str
    item: ItemInfo | None
    route: RouteInfo | None
    budget_ceiling: float
    master_run_with: str = ""
    worker_known: bool = True
    brief_problem: str = ""  #: why the item's lane brief could not be rendered, "" = it was
    run: RunInfo = field(default_factory=RunInfo)
    brief_file: str = ""  #: where the brief is for a `{prompt_file}` argv, "" = nowhere
    brief_written: bool = False  #: the api wrote it there (false: the caller writes it first)
    naming: NamingConfig = field(default_factory=NamingConfig)
    taken_names: tuple[str, ...] = ()  #: shard, lease-holder and registry identities to avoid
    current_name: str = ""  #: this same agent's recorded identity, kept on resume
    hostname: str = ""  #: OS hostname for the shared host part (no probe by the pure planner)
    agent_name: str = ""  #: already resolved once by the api; empty = resolve here


@dataclass
class Plan:
    """The answer. ``ready`` is false exactly when ``refused`` is not empty."""

    worker: str
    master: str
    ready: bool = False
    mode: str = "instruct"
    route: str = ""
    local: bool = False
    refused: list[dict[str, str]] = field(default_factory=list)
    considered: list[dict[str, Any]] = field(default_factory=list)
    instruct: dict[str, Any] = field(default_factory=dict)
    agent_action: dict[str, Any] | None = None
    launch: dict[str, Any] | None = None
    run: dict[str, Any] = field(default_factory=lambda: {"available": False, "reason": ""})
    record: dict[str, Any] | None = None
    identity: dict[str, Any] = field(default_factory=dict)
    claim: dict[str, Any] | None = None
    caps: dict[str, Any] = field(default_factory=dict)
    permissions: dict[str, Any] = field(default_factory=dict)
    unverified: list[dict[str, str]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    brief: str = ""
    schema: str = SCHEMA

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _refuse(p: Plan, code: str, reason: str, nxt: str) -> None:
    p.refused.append({"code": code, "reason": reason, "next": nxt})


class ResumeRequiresCLI(naming.NameRefused):
    def __init__(self, name: str, item: str) -> None:
        self.next_call = shlex.join(["ddflow", "--agent", name, "brief", item])
        super().__init__(f"resume the worktree under its recorded CLI identity {name!r}")


def identity_refusal(exc: naming.NameRefused, retry: str) -> dict[str, str]:
    """One configuration or collision refusal for all launch routes."""
    if isinstance(exc, ResumeRequiresCLI):
        return {"code": "resume_requires_cli", "reason": str(exc), "next": exc.next_call}
    if isinstance(exc, naming.NameCollision):
        return {"code": "identity_collision", "reason": str(exc), "next": retry}
    return {
        "code": "identity_configuration",
        "reason": str(exc),
        "next": "ddflow config --explain --filter naming",
    }


def agent_name(
    spec: Spec,
    *,
    config: Any | None = None,
    taken: Iterable[str] = (),
    current: str = "",
    hostname: str = "",
    reserve: Callable[[str], None] | None = None,
) -> str:
    """One fresh launch identity under the shared naming policy (or the recorded resume name).

    Randomness, not a worker/item counter, makes independent identical and offline launches
    distinct. The caller gathers taken shard, lease and registry identities; every comparison
    and collision retry stays in ``core.naming``.
    """
    if current and not agentname.is_valid(current):
        raise ResumeRequiresCLI(current, spec.item)
    return naming.generate(
        config or NamingConfig(),
        role=spec.item or "worker",
        family=spec.worker,
        hostname=hostname,
        taken=taken,
        current=current,
        reserve=reserve,
    ).name


def _again(spec: Spec, **change: Any) -> str:
    """The exact call that repeats this one with ``change`` (a flag, or `-flag` to drop one)."""
    parts = ["ddflow spawn --plan", f"--worker {shlex.quote(spec.worker)}"]
    given = {
        "blocking": spec.blocking,
        "master": spec.master,
        "native-tool": spec.native_tool,
        "model": spec.model,
        "route": spec.route,
        "effort": spec.effort,
        "permissions": spec.permissions,
        "budget-usd": "" if spec.budget_usd is None else f"{spec.budget_usd:g}",
        "item": spec.item,
        "worktree": "" if spec.worktree == "new" else spec.worktree,
    }
    for k, v in change.items():
        flag = k.replace("_", "-")
        if flag.startswith("-"):
            given.pop(flag[1:], None)
        else:
            given[flag] = v
    for k, v in given.items():
        if v is True:
            parts.append(f"--{k}")
        elif v is not False and v != "":
            parts.append(f"--{k} {shlex.quote(str(v))}")
    return " ".join(parts)


def _checks(spec: Spec, inp: Inputs, p: Plan, model: str, name: str) -> str:
    """Refuse what the caps, the knobs or the worker's facts forbid; returns the permission profile."""
    f = inp.facts
    if not inp.worker_known:
        _refuse(
            p,
            "worker_unknown",
            f"no harness {spec.worker!r}: ddflow has no descriptor or spawn facts for it",
            "ddflow harness list",
        )
    if spec.worktree not in WORKTREES:
        _refuse(
            p,
            "worktree_unknown",
            f"worktree must be one of {list(WORKTREES)}",
            _again(spec, worktree="new"),
        )
    if inp.spawn.max_children < 1:
        _refuse(
            p,
            "children_cap",
            "spawn.max_children is 0: no worker may be started",
            "ddflow config spawn.max_children 3",
        )
    if spec.depth >= inp.spawn.max_depth:
        _refuse(
            p,
            "depth_cap",
            f"the caller is at depth {spec.depth} and spawn.max_depth is {inp.spawn.max_depth}: a worker "
            "at the cap may not spawn another",
            "spawn from the top-level caller (depth 0), or raise spawn.max_depth with "
            "`ddflow config spawn.max_depth <n>`",
        )
    if not model and inp.spawn.require_model and not _run_first(spec, inp):
        _refuse(
            p,
            "model_hidden",
            "no model named: the harness would choose it, and a hidden model cannot be costed",
            _again(spec, model="<model id>"),
        )
    _route_checks(spec, inp, p, name)
    return _flag_checks(spec, inp, p, f)


def _route_checks(spec: Spec, inp: Inputs, p: Plan, name: str = "") -> None:
    if inp.route and inp.route.problem:
        _refuse(
            p,
            "route_unusable",
            f"route {inp.route.id!r} cannot be used: {inp.route.problem}",
            _again(spec, route=""),
        )
    elif spec.route and inp.route is None:
        _refuse(
            p,
            "route_unknown",
            f"no model-catalog route {spec.route!r}",
            "ddflow model list  (lists the catalog's routes; or drop --route)",
        )
    elif inp.route and inp.route.key_env and not inp.route.key_ok and not inp.remote:
        _refuse(
            p,
            "key_unset",
            f"route {inp.route.id!r} needs ${inp.route.key_env}, which is not set on this machine "
            "(the name only; a value is never printed)",
            f"export {inp.route.key_env} in the environment that runs the worker, then repeat "
            f"{_again(spec)}",
        )
    if spec.item and inp.item is None:
        _refuse(p, "item_unknown", f"no item {spec.item!r}", "ddflow list")
    if inp.brief_problem:
        name = name or agent_name(spec)
        _refuse(
            p,
            "brief_failed",
            f"the lane brief for {spec.item!r} could not be rendered: {inp.brief_problem}",
            f"ddflow brief --for-agent {name} {spec.item}  (read why), then repeat {_again(spec)}",
        )
    if spec.worktree == "adopt" and not (inp.item and inp.item.worktree):
        _refuse(
            p,
            "worktree_missing",
            "worktree=adopt needs the item's existing worktree and it has none",
            f"ddflow claim {spec.item or '<item>'}  (creates it), or {_again(spec, worktree='new')}",
        )


def _flag_checks(spec: Spec, inp: Inputs, p: Plan, f: Facts | None) -> str:
    profile = spec.permissions or inp.spawn.default_profile
    _budget_checks(spec, inp, p, f)
    if f is None:
        return profile
    if spec.effort and not f.effort_flag:
        _refuse(p, "effort_unsupported", f"{f.harness} has no effort flag", _again(spec, effort=""))
    elif spec.effort and f.effort_values and spec.effort not in f.effort_values:
        _refuse(
            p,
            "effort_unknown",
            f"effort {spec.effort!r} is not one of {list(f.effort_values)}",
            _again(spec, effort=f.effort_values[0]),
        )
    if profile and profile not in f.permissions:
        have = list(f.permissions)
        from_knob = not spec.permissions or (
            inp.spawn.default_profile not in ("", spec.permissions)
            and inp.spawn.default_profile not in f.permissions
            and not have
        )
        nxt = (
            f"ddflow config spawn.default_profile {have[0] if have else shlex.quote('')}  "
            "(the profile comes from that knob), or pass --permissions"
            if from_knob
            else _again(spec, permissions=have[0] if have else "")
        )
        _refuse(
            p,
            "permissions_unknown",
            f"{f.harness} has no permissions profile {profile!r}; it has "
            f"{have if have else 'none (omit it: its own default applies)'}",
            nxt,
        )
    return profile


def _budget_checks(spec: Spec, inp: Inputs, p: Plan, f: Facts | None) -> None:
    """The ceiling holds whatever the worker; a cap nothing enforces is refused unless allowed."""
    if spec.budget_usd is None:
        return
    if spec.budget_usd > inp.budget_ceiling:
        _refuse(
            p,
            "budget_over_ceiling",
            f"budget {spec.budget_usd:g} USD is over the launch ceiling {inp.budget_ceiling:g} "
            "(swarm.launch_max_budget_usd)",
            _again(spec, budget_usd=f"{inp.budget_ceiling:g}"),
        )
    if not (f and f.budget_flag) and inp.spawn.require_budget_cap:
        who = f.harness if f else spec.worker
        _refuse(
            p,
            "budget_not_enforced",
            f"{who} has no budget flag and ddflow cannot stop a spawned process on cost yet, "
            "so the cap would not hold",
            f"{_again(spec, budget_usd='')}  (no cap), or set spawn.require_budget_cap false to "
            "accept an unenforced cap",
        )


def _argv(spec: Spec, inp: Inputs, model: str, profile: str, cwd: str, binary: str) -> list[str]:
    f = inp.facts
    assert f is not None
    words = {BINARY: binary, BRIEF: inp.brief, PROMPT_FILE: inp.brief_file, DIR: cwd}
    argv = [words.get(w, w) for w in f.argv]
    if model and f.model_flag:
        argv += [f.model_flag, model]
    if spec.effort and f.effort_flag:
        argv += [f.effort_flag, spec.effort]
    if spec.budget_usd is not None and f.budget_flag:
        argv += [f.budget_flag, f"{spec.budget_usd:g}"]
    if profile:
        argv += list(f.permissions[profile])
    if f.cwd_flag:
        argv += [f.cwd_flag, cwd]
    return argv


def _native_why(spec: Spec, inp: Inputs) -> str:
    """Why the caller's own native subagent call cannot start this worker ("" = it can)."""
    f = inp.facts
    if spec.blocking:
        return "--blocking requests a supervised run"
    if not inp.caller_agent:
        return "a native call is made by an agent; the caller is a person"
    if not (f and f.native):
        return f"{spec.worker} has no native subagent call on record"
    if inp.master != spec.worker:
        return f"the caller is {inp.master or 'unknown'}; a native call starts its own harness"
    if why := native_safety_why(f, spec.native_tool):
        return why
    if inp.spawn.require_model and not spec.model:
        return "the native call would use the caller's unnamed model"
    asked = [
        k
        for k, v in (
            ("effort", spec.effort),
            ("budget", spec.budget_usd),
            ("permissions", spec.permissions or inp.spawn.default_profile),
            ("route", inp.route),
        )
        if v not in ("", None)
    ]
    return f"a native call cannot set {', '.join(asked)} per call" if asked else ""


def _native_first(spec: Spec, inp: Inputs) -> bool:
    return inp.spawn.route_order[:1] == ["native"] and not _native_why(spec, inp)


def _consider(spec: Spec, inp: Inputs, run: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """A usable native-first route precedes supervised processes; otherwise run keeps priority."""
    f = inp.facts
    out = []
    supervised = (
        RR.run_route(spec, run, inp.spawn.default_profile)
        if run is not None and "process" in inp.spawn.route_order
        else None
    )
    native_first = _native_first(spec, inp)
    if supervised and not native_first:
        out.append(supervised)
    for r in inp.spawn.route_order:
        if r == "native":
            why = _native_why(spec, inp)
            out.append({"route": r, "usable": not why, "why": why or "same harness, built-in call"})
            if supervised and native_first:
                out.append(supervised)
        elif r == "process":
            why = "" if f and f.argv else f"no headless facts for {spec.worker}"
            why = why or RR.unrendered(f.argv if f else (), inp.brief_file)
            out.append({"route": r, "usable": not why, "why": why or "headless argv known"})
        elif r == "manual":
            out.append({"route": r, "usable": True, "why": "a brief a person can carry"})
    return out


def _record(spec: Spec, route: str, cwd: str, model: str) -> dict[str, Any]:
    """The call that stores the caller's result. A note: the server verified nothing."""
    text = (
        f"agent_reported spawn result: worker={spec.worker} model={model or '-'} "
        f"route={route} cwd={cwd} exit=<exit code> outcome=<one line>"
    )
    args: dict[str, Any] = {"action": "note", "text": text}
    cli = ["ddflow", "session", "note", "--text", text]
    if spec.item:
        args["item"] = spec.item
        cli += ["--item", spec.item]
    return {
        "call": {"tool": "ddflow_session", "arguments": args},
        "cli": cli,
        "trust": "agent_reported",
        "note": "stored as the caller's own report, never as something ddflow verified",
    }


def _unverified(spec: Spec, inp: Inputs, p: Plan, model: str) -> None:
    f = inp.facts
    add = p.unverified.append
    add(
        {
            "fact": "children running under this master now",
            "why": "workers started by hand leave no record to count (cap: spawn.max_children)",
        }
    )
    if inp.remote and inp.route and inp.route.key_env:
        add(
            {
                "fact": f"${inp.route.key_env} is set where the worker runs",
                "why": "ddflow is remote: it cannot read the caller's environment",
            }
        )
    if f is None:
        add(
            {
                "fact": f"headless argv for {spec.worker}",
                "why": "no descriptor [headless] and no spawn facts: a printed brief only",
            }
        )
        for what, asked in (
            ("effort", spec.effort),
            ("permissions profile", spec.permissions or inp.spawn.default_profile),
            ("model", model),
            ("budget cap", spec.budget_usd),
        ):
            if asked not in ("", None):
                add({"fact": f"{what} {asked!r} for {spec.worker}", "why": "no facts: not passed"})
        return
    for s in f.unverified:
        add({"fact": s, "why": f.source})
    if not model:
        add(
            {
                "fact": "the model the harness runs when none is named",
                "why": "spawn.require_model is false; the harness chooses",
            }
        )
    if spec.budget_usd is not None and not f.budget_flag:
        add(
            {
                "fact": "budget cap enforcement",
                "why": f"{f.harness} has no budget flag; spawn.require_budget_cap is false",
            }
        )
    if inp.remote or inp.caller_agent:
        add(
            {
                "fact": f"{f.binary} is installed on the caller's machine",
                "why": "ddflow checks only the machine it runs on",
            }
        )


def identity_for(name: str) -> dict[str, Any]:
    return {
        "agent": name,
        "env": {"DDFLOW_AGENT": name},
        "flag": f"--agent {name}",
        "mcp": {"as_agent": name},
    }


def _describe(spec: Spec, inp: Inputs, p: Plan, profile: str, name: str) -> None:
    """The caps in force, the worker's identity and the permissions profile, refused or not."""
    f = inp.facts
    p.caps = {
        "max_children": inp.spawn.max_children,
        "max_depth": inp.spawn.max_depth,
        "depth": spec.depth,
        "budget_usd": spec.budget_usd,
        "budget_ceiling_usd": inp.budget_ceiling,
    }
    p.identity = identity_for(name)
    p.permissions = {
        "profile": profile,
        "flags": list(f.permissions.get(profile, ())) if f and profile else [],
        "note": (f.permission_notes.get(profile, "") if f and profile else "")
        or ("" if profile else "no flag passed: the worker's own default applies"),
    }


def _claim(spec: Spec, name: str, route: str, inp: Inputs) -> dict[str, Any] | None:
    """The claim for the worker's identity (none without an item, when adopting, or for a run,
    which claims for its own lane). For a process the CALLER makes it before starting the worker,
    whose argv runs in the worktree the claim creates; otherwise the worker's brief makes it."""
    if not spec.item or spec.worktree == "adopt" or route == "run":
        return None
    args: dict[str, Any] = {"id": spec.item, "as_agent": name}
    if spec.worktree == "none":
        args["no_worktree"] = True
    return {
        "argv": ["ddflow", "claim", spec.item, "--agent", name]
        + (["--no-worktree"] if spec.worktree == "none" else []),
        "mcp": {"tool": "ddflow_claim", "arguments": args},
        "by": _claim_by(spec, route, inp),
    }


def _claim_by(spec: Spec, route: str, inp: Inputs) -> str:
    if route != "process":
        return "the worker, as the first step of its brief"
    where = "where the worker runs, " if inp.remote else ""
    if spec.worktree == "none" or (inp.item is not None and not inp.item.tree):
        return (
            f"the caller, {where}before starting the worker (no worktree: the argv runs in the "
            "checkout)"
        )
    if inp.remote:
        return (
            "the caller, where the worker runs, before starting it: the argv's cwd is the worktree "
            "that claim returns (the cwd given is relative to that checkout)"
        )
    return (
        "the caller, before starting the worker: its argv runs in the item's worktree, which "
        "this claim creates or re-binds"
    )


def _on_launch_failure(spec: Spec, p: Plan) -> dict[str, Any] | None:
    """The caller claimed for the worker before starting it: when the process never starts, this
    release gives the item back at once instead of leaving it leased until the lease expires."""
    if not p.claim:
        return None
    name = p.identity["agent"]
    note = "the worker process never started"
    return {
        "when": "the argv could not be started (no binary, no cwd, the shell tool failed)",
        "argv": ["ddflow", "release", spec.item, "--agent", name, "--note", note],
        "mcp": {
            "tool": "ddflow_release",
            "arguments": {"id": spec.item, "as_agent": name, "note": note},
        },
    }


def _cwd(spec: Spec, inp: Inputs) -> str:
    """Where the worker runs: the item's worktree (the existing one, or the one the claim
    creates), the main checkout only without an item, with worktree=none, or when unknown."""
    it = inp.item
    path = inp.repo
    if it is not None and spec.worktree != "none" and it.tree:
        path = it.worktree or (it.planned if spec.worktree == "new" else "") or inp.repo
    root = inp.repo.rstrip("/")
    if inp.remote and (path == root or path.startswith(root + "/")):
        # a remote server's path means nothing where the caller works: relative to its checkout
        return path[len(root) + 1 :] or "."
    return path


def _withhold_run_call(spec: Spec, inp: Inputs, p: Plan) -> None:
    """No run call for a spec the run cannot honour (budget, effort, permissions, worktree, model),
    whatever the route order: running it would drop what the spec asks for."""
    row = RR.run_route(spec, p.run, inp.spawn.default_profile)
    if p.run["call"] and not row["usable"]:
        p.run["call"], p.run["not_for_this_plan"] = None, row["why"]


def _run_first(spec: Spec, inp: Inputs) -> bool:
    """The supervised run will be the route: its template names the model, so the plan's own
    --model is not required (the run ignores it)."""
    if "process" not in inp.spawn.route_order:
        return False
    run = RR.run_info(spec, inp.remote, inp.run)
    return bool(RR.run_route(spec, run, inp.spawn.default_profile)["usable"])


def plan(spec: Spec, inp: Inputs) -> Plan:
    """The plan for ``spec``. Never starts anything."""
    if inp.item:
        spec = replace(spec, item=inp.item.id)
    p = Plan(worker=spec.worker, master=inp.master, brief=inp.brief)
    model = inp.route.model_arg if inp.route else spec.model
    try:
        name = inp.agent_name or agent_name(
            spec,
            config=inp.naming,
            taken=inp.taken_names,
            current=inp.current_name,
            hostname=inp.hostname,
        )
    except naming.NameRefused as exc:
        p.refused.append(identity_refusal(exc, _again(spec)))
        return p
    profile = _checks(spec, inp, p, model, name)
    _describe(spec, inp, p, profile, name)
    _unverified(spec, inp, p, model)
    p.run = RR.run_info(spec, inp.remote, inp.run)
    p.considered = _consider(spec, inp, p.run)
    _withhold_run_call(spec, inp, p)
    if p.refused:
        return p
    chosen = next((c["route"] for c in p.considered if c["usable"]), "")
    if not chosen:
        _refuse(
            p,
            "no_route",
            f"no usable route in spawn.route_order {list(inp.spawn.route_order)}",
            "ddflow config spawn.route_order  (add manual, the route that always works)",
        )
        return p
    cwd = _cwd(spec, inp)
    p.route, p.ready = chosen, True
    p.local = not inp.remote and (chosen == "run" or (bool(inp.binary) and chosen == "process"))
    if chosen == "run":
        p.mode = "run"
    else:
        p.mode = "spawn" if p.local and not inp.caller_agent else "instruct"
    p.claim = _claim(spec, p.identity["agent"], chosen, inp)
    _model_note(spec, inp, p, model)
    if chosen == "run":
        RR.run_body(p)
        # the template names the model: the harness-default line is about other routes
        p.unverified = [u for u in p.unverified if "spawn.require_model" not in u["why"]]
        return p
    p.record = _record(spec, chosen, cwd, model)
    _route_body(spec, inp, p, model, profile, cwd)
    return p


def _model_note(spec: Spec, inp: Inputs, p: Plan, model: str) -> None:
    f = inp.facts
    if f and f.model_format and model and "/" not in model and not inp.route:
        p.notes.append(
            f"{f.harness} expects its model as {f.model_format}; {model!r} has no provider part"
        )
    if f and model and not f.model_flag and p.route == "process":
        p.notes.append(f"{f.harness} names no model flag: the model {model!r} is not passed")


def _route_body(spec: Spec, inp: Inputs, p: Plan, model: str, profile: str, cwd: str) -> None:
    f = inp.facts
    if p.route == "manual" or f is None:
        p.instruct = {
            "kind": "manual_brief",
            "manual_brief": inp.brief,
            "how": "give this brief to the worker agent in a session of its own, as its first prompt",
        }
        return
    if p.route == "native":
        assert f.native is not None
        tool = spec.native_tool if f.native.scopes else f.native.tool
        args = {
            **f.native.arguments,
            **({"model": model} if model else {}),
            f.native.message_arg: inp.brief,
            f.native.name_arg: native_task_name(f.native, spec.worker, spec.item),
        }
        for a in f.native.unverified_args:
            p.unverified.append(
                {
                    "fact": f"native argument {a}={f.native.arguments.get(a)!r}",
                    "why": f"{f.native.status}: {f.native.source}",
                }
            )
        p.instruct = {
            "kind": "native_call",
            "native_call": {
                "tool": tool,
                "arguments": args,
                "status": f.native.status,
                "source": f.native.source,
                "message_arg": f.native.message_arg,
            },
            "how": f"make this {tool} call from your own session",
        }
        return
    argv = _argv(spec, inp, model, profile, cwd, f.binary)
    files = (
        [{"path": inp.brief_file, "holds": "brief", "written": inp.brief_written}]
        if PROMPT_FILE in f.argv
        else []
    )
    first = (
        f"write the plan's `brief` to {inp.brief_file} first (the argv reads it from there); then "
        if files and not inp.brief_written
        else ""
    )
    p.agent_action = {
        "schema": ENVELOPE,
        "argv": argv,
        "cwd": cwd,
        "env": p.identity["env"],
        "background": True,
        "run_with": inp.master_run_with or "your shell tool, in the background",
        "files": files,
        "expect": (
            f"{first}{f.binary} starts in {cwd} and exits 0 when the worker's run ends, its stdout the "
            "worker's result; a non-zero exit is the worker's failure (nothing here was run or "
            "verified by ddflow)"
        ),
        "record": p.record,
        "on_launch_failure": _on_launch_failure(spec, p),
        # the claim may bind another tree than the predicted one (the caller's own linked tree)
        "cwd_from": "the `worktree` field of the claim's result, when it differs"
        if p.claim
        else "",
        "trust": "agent_reported",
    }
    p.instruct = {
        "kind": "process_argv",
        "shell_form": shlex.join(argv),
        "how": f"run the agent_action argv with {p.agent_action['run_with']}",
    }
    if p.mode == "spawn":
        p.launch = {
            "route": "process",
            "argv": _argv(spec, inp, model, profile, cwd, inp.binary),
            "cwd": cwd,
            "env_names": ["DDFLOW_AGENT"],
            "binary": inp.binary,
        }
