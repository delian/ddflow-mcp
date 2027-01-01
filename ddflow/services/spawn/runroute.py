"""The supervised `spawn --run` route of a spawn plan, and the argv placeholders a plan renders.

Pure, like the planner (`plan.py`, which calls these): `run_info` says whether `ddflow spawn --run`
can start the worker (the knob, the kill file, the approved templates, read by the api into
`RunInfo`), `run_route` whether that route is usable for this spec, `run_body` writes the exact
call into the plan, and `unrendered` says why a process argv cannot be rendered here
(AA-spawn-plan-fixes).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .facts import BINARY, BRIEF, PROMPT_FILE

#: The argv placeholders the plan renders itself; any other one only a supervised lane renders.
DIR = "{dir}"
RENDERED = frozenset({BINARY, BRIEF, PROMPT_FILE, DIR})
#: A brace token with no quote and no space is a placeholder: one the plan does not know
#: (`{prompt-file}`, `{promptFile}`, a typo such as `{prompt_file:}`) fails closed, never reaching
#: the harness as a literal word. Inline JSON (`{"model":"x"}`: quoted keys) and `{}` stay literal.
_BRACE = re.compile(r"\{[^{}\s\"']+\}")


@dataclass(frozen=True)
class RunInfo:
    """What decides whether `ddflow spawn --run` can start this worker (read by the api)."""

    enabled: bool = False  #: spawn.enabled
    kill_file: str = ""  #: spawn.kill_file as configured
    kill_file_present: bool = False
    approved: tuple[str, ...] = ()  #: templates for this worker a person approved, sound
    unapproved: tuple[tuple[str, str], ...] = ()  #: (template, why) not approved at its digest
    broken: tuple[tuple[str, str], ...] = ()  #: (template, problem) a run would refuse
    notes: tuple[str, ...] = ()  #: what the template file's loader reported (unreadable, invalid)
    serves: tuple[tuple[str, str, str], ...] = ()  #: (template, model, route) of approved ones
    wait_max_s: int = 0  #: lanes.run_wall_s + lanes.stop_grace_s; 0 = no wall bound is set


def unrendered(argv: tuple[str, ...] | list[str], brief_file: str) -> str:
    """Why the process argv cannot be rendered here ("" = it can): a placeholder only a
    supervised lane fills (`{mcp_config}`, `{session}`, ...), or a `{prompt_file}` with no file."""
    if glued := [a for a in argv if _BRACE.search(a) and not _BRACE.fullmatch(a)]:
        return (
            f"the argv word {glued[0]!r} carries a placeholder inside it; a placeholder must be a "
            "whole argv element (the descriptor's [headless] argv): fix the descriptor, or "
            "ddflow spawn --run --template <T> --item <I>"
        )
    words = {w for a in argv for w in _BRACE.findall(a)}
    if other := sorted(words - RENDERED):
        return (
            f"the argv needs {', '.join(other)}, which only a supervised lane renders: "
            "ddflow spawn --run --template <T> --item <I> (spawn.enabled and a template a person "
            "approved)"
        )
    if PROMPT_FILE in words and not brief_file:
        return f"the argv reads the brief from {PROMPT_FILE} and no brief file could be named"
    return ""


def run_route(spec: Any, run: dict[str, Any], default_profile: str = "") -> dict[str, Any]:
    """The supervised `spawn --run` route for ``spec`` (a `plan.Spec`), usable or why not. A run's
    model, route, budget, effort and permissions are its template's: an option the plan names is
    honoured only by a template that matches it (model, route), else the run is not offered and
    the process route, which passes the option, answers instead."""
    why = ""
    if not run["available"]:
        why = run["reason"]
    elif not spec.item:
        why = "spawn --run needs --item: a lane works one claimed item"
    elif spec.worktree != "new":
        why = f"spawn --run claims a worktree of its own; worktree={spec.worktree} asks otherwise"
    elif spec.budget_usd is not None:
        why = (
            "a run's budget is its template's; --budget-usd asks for a cap the run call cannot set"
        )
    elif asked := [k for k in ("effort", "permissions") if getattr(spec, k)] + (
        ["permissions (spawn.default_profile)"] if default_profile and not spec.permissions else []
    ):
        why = f"a run's template fixes {' and '.join(asked)}; --{' --'.join(asked)} ask otherwise"
    elif spec.task:
        why = (
            "a plan with --task goes by the process route, whose brief holds it; to give it to a "
            "supervised lane call `ddflow spawn --run --task`"
        )
    elif not run["matching"]:
        why = (
            f"no approved template runs model {spec.model or 'any'!r} on route "
            f"{spec.route or 'any'!r} (approved: {', '.join(run['serves']) or 'none'})"
        )
    return {"route": "run", "usable": not why, "why": why or "supervised lane, approved template"}


def _matching(spec: Any, r: RunInfo) -> list[str]:
    """The approved templates that honour the model and route ``spec`` names. A template that
    names no model serves its route's default, which the plan cannot check, so it matches only a
    plan that names no model (the process route passes an explicit --model instead)."""
    serves = {n: (m, rt) for n, m, rt in r.serves}
    out = []
    for name in r.approved:
        model, route = serves.get(name, ("", ""))
        if (not spec.route or route == spec.route) and (not spec.model or model == spec.model):
            out.append(name)
    return out


def run_info(spec: Any, remote: bool, r: RunInfo) -> dict[str, Any]:
    """The `run` field: whether `ddflow spawn --run` can start ``spec.worker``, and why not."""
    worker, item, depth = spec.worker, spec.item, spec.depth
    matching = _matching(spec, r)
    out: dict[str, Any] = {
        "available": False,
        "reason": "",
        "templates": list(r.approved),
        "unapproved": [{"template": n, "why": w} for n, w in r.unapproved],
        "broken": [{"template": n, "why": w} for n, w in r.broken],
        "matching": matching,
        "notes": list(r.notes),
        "serves": [f"{n}={m or '(route model)'}@{rt}" for n, m, rt in r.serves],
        "call": None,
        "wait_max_s": r.wait_max_s,
    }
    if r.kill_file_present:
        out["reason"] = (
            f"the kill file {r.kill_file} exists: spawning is switched off (rm {r.kill_file})"
        )
    elif not r.enabled:
        out["reason"] = (
            "spawn.enabled is false: ddflow starts no worker by itself (a person turns it on: "
            "ddflow config spawn.enabled true --local)"
        )
    elif not r.approved:
        why = [
            f"template {n}: {w} (a person runs: ddflow lanes approve {n})" for n, w in r.unapproved
        ]
        why += [f"template {n}: {w} (ddflow lanes)" for n, w in r.broken]
        why += [f"templates file: {n} (ddflow lanes)" for n in r.notes]
        out["reason"] = "; ".join(why) or (
            f"no lane template for {worker} (swarm.launch_templates_file): a person writes "
            "one, then runs ddflow lanes approve <name>"
        )
    else:
        out["available"] = True
        out["reason"] = (
            f"ddflow spawn --run can start {worker} from approved template(s) "
            f"{', '.join(r.approved)}" + ("" if item else "; it needs --item")
        )
        if remote:
            out["reason"] += (
                "; ddflow runs remotely (spawn.where): the lane runs on the ddflow host in its own "
                "worktree there, not on the caller's machine"
            )
        if item and matching:
            out["call"] = _run_call(matching[0], item, depth)
    return out


def _run_call(template: str, item: str, depth: int = 0) -> dict[str, Any]:
    """The exact call in every form; the caller's depth travels with it, so the run judges and
    registers the same depth the plan judged."""
    args: dict[str, Any] = {"run": True, "template": template, "item": item}
    argv = ["ddflow", "spawn", "--run", "--template", template, "--item", item]
    if depth:
        args["depth"] = depth
        argv += ["--depth", str(depth)]
    return {
        "argv": argv,
        "shell_form": " ".join(argv),  # names and ids only: nothing to quote
        "mcp": {"tool": "ddflow_spawn", "arguments": args},
        "family": {"tool": "ddflow_admin", "arguments": {"action": "spawn", **args}},
    }


#: Reads of `spawn status` a caller makes when no wall bound is configured (one a minute).
UNBOUNDED_READS = 60


def _deadline(wait_max_s: int) -> str:
    """The caller's stop condition: the configured wall bound, else a fixed number of reads."""
    if wait_max_s > 0:
        return (
            f"for at most {wait_max_s}s (lanes.run_wall_s + lanes.stop_grace_s: the supervisor "
            "has ended the lane by then); ddflow spawn stop <lane> ends it sooner"
        )
    return (
        f"for at most {UNBOUNDED_READS} reads: lanes.run_wall_s is 0, so no wall bound holds; "
        "then ddflow spawn stop <lane>, or set lanes.run_wall_s"
    )


def run_body(p: Any) -> None:
    """The supervised run: the exact call; the lane claims, the supervisor records the end."""
    call = p.run["call"]
    p.instruct = {
        "kind": "spawn_run",
        "spawn_run": {**call, "template": call["argv"][4], "templates": p.run["templates"]},
        "how": (
            "make this call (CLI argv or the MCP arguments): it claims the item for the lane, starts "
            "the worker supervised (private home, MCP door, worktree, budget stop) and returns the "
            "lane id at once; then read ddflow spawn status <lane> at most once a minute "
            f"until its state is no longer live, {_deadline(p.run.get('wait_max_s', 0))}"
        ),
    }
    p.notes.append(
        f"the template {call['argv'][4]} fixes the worker's model, route and budget; "
        "--model, --effort and --permissions of this plan do not apply to a run"
    )


def endpoint_why(spec: Any, route: Any) -> str:
    """Why a plain worker command cannot use the route's own address ("" = it has none). ddflow
    writes the provider block only into a supervised lane's private config, so a worker started
    from an argv does not know the provider its --model names (B2fa906eb80)."""
    if not (route and route.own_endpoint):
        return ""
    return (
        f"route {route.id!r} has an endpoint of its own, and a plain {spec.worker} command does "
        "not carry it: ddflow writes it only into a supervised lane's config. Start it with "
        "`ddflow spawn --run --template <template> --item <item>`"
    )
