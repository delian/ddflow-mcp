"""How each gate reaches its tool or reviewer from one environment, and whether it can (B38f43cf0dd).

A gate's outcome comes from something outside the agent: the program its ``command`` names, a
configured ``[[reviewer]]``, or a companion tool that lists the gate. Each of those is a ROUTE,
and a route is resolved in the environment the gate will run in. That environment is not always
the operator's: a launched lane has a private HOME and inherits only ``[lanes].pass_env``, so a
tool that keeps its store under HOME, a reviewer whose key variable is not passed, or a program
that is not on the lane's PATH works for one lane and not for another. Nothing said so before
the lane ran; its gate then ended ``unavailable`` with the work unreviewed.

``resolve`` is the one path from a gate to its routes. It reads only what the gate's definition,
the reviewers and the companions DECLARE, so a gate added to the configuration is resolved and
checked like a shipped one: no gate, tool, agent or model is named in this module.

Three answers, never two: ``ok``, ``unavailable`` (a fact: every declared route was checked and
none works), and ``unknown`` (a probe could not run, or the route cannot be checked from here).
Unknown is never reported as either of the others.

``tool_env`` is the other half: the variables that point a lane at the operator's own store of
each tool that serves one of its gates (the companion's ``home_env`` and ``home_dir``).
"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import Config
from ..infra import tomlcfg
from . import cmdrunner as CR
from .gates.defs import GateDef
from .gates.reviewers import independence_level, is_reviewer_gate, review_tier
from .review.transport import probe_endpoint

OK, UNAVAILABLE, UNKNOWN = "ok", "unavailable", "unknown"
COMMAND, REVIEWER, COMPANION = "command", "reviewer", "companion"

#: How much of a probe's own output a reason quotes.
_SAID_CHARS = 160
#: The reviewer kind whose endpoint lists its models without a key (the OpenAI-compatible
#: ``/models``); another kind, or a keyed endpoint, is not probed here.
_LISTS_MODELS = "openai"


@dataclass(frozen=True)
class Context:
    """Where the gates will run: the environment, the tree and who wrote the work."""

    env: Mapping[str, str]
    cwd: Path
    author: str = ""  #: the author's model; "" when nobody declared one


@dataclass(frozen=True)
class Probes:
    """What reaches outside the process, so a test checks the rules without a tool or a network.

    ``runner`` runs a declared line (`cmdrunner.CommandRunner`); ``models`` lists the model ids
    an endpoint serves (`review.transport.probe_endpoint`); the two timeouts bound them."""

    runner: Any = field(default_factory=CR.CommandRunner)
    models: Callable[[str, float], list[str]] = probe_endpoint
    run_timeout_s: float = 20.0
    endpoint_timeout_s: float = 4.0


@dataclass(frozen=True)
class Route:
    """One way a gate is served, and whether it works from the context."""

    kind: str  #: command | reviewer | companion
    name: str
    status: str  #: ok | unavailable | unknown
    why: str = ""
    aid: bool = False  #: helps the agent that performs the gate; never what the gate waits on


@dataclass(frozen=True)
class GateRoutes:
    gate: str
    status: str
    why: str
    routes: tuple[Route, ...] = ()

    def line(self) -> str:
        """``gate: why`` with each route that does not work and its reason."""
        bad = [f"{r.kind} {r.name}: {r.why}" for r in self.routes if r.status != OK and r.why]
        return f"{self.gate}: {self.why}" + (f" ({'; '.join(bad)})" if bad else "")


def _path(ctx: Context) -> str | None:
    return ctx.env.get("PATH")


def _command_route(gdef: GateDef, ctx: Context) -> list[Route]:
    """The program a command gate runs: on the context's PATH, or not."""
    if not gdef.is_command_gate:
        return []
    missing = CR.executable_missing(gdef.command, path=_path(ctx))
    program = missing or gdef.command.strip().split()[0]
    if missing:
        return [
            Route(COMMAND, program, UNAVAILABLE, f"{missing} is not on the PATH it would run with")
        ]
    return [Route(COMMAND, program, OK)]


def _independence(cfg: Config, ctx: Context, model: str, family: str = "") -> tuple[str, str]:
    """(status, why) of ``model`` reviewing the context's author at the configured level."""
    level = independence_level(cfg)
    if level == "off":
        return OK, ""
    if not ctx.author.strip():
        return UNKNOWN, "the author's model is not declared, so independence cannot be judged"
    tier = review_tier(cfg, ctx.author, model, family)
    if tier == "family" or (tier == "model" and level != "family"):
        return OK, ""
    return UNAVAILABLE, (
        f"{model or 'its model'} is not independent of the author ({ctx.author}) at "
        f"[agent].reviewer_independence = {level}"
    )


def _key_gap(rev: Any, ctx: Context) -> str:
    """Why the reviewer's key cannot be read in the context, "" when it can or none is asked."""
    name, file = str(rev.api_key_env or ""), str(rev.api_key_file or "")
    if not name and not file:
        return ""
    if name and ctx.env.get(name):
        return ""
    if file:
        home = ctx.env.get("HOME", "")
        path = Path(home + file[1:]) if file.startswith("~/") and home else Path(file)
        if path.is_file():
            return ""
    said = [
        f"its key variable {name} is not in that environment (pass it: [lanes].pass_env)"
    ] * bool(name)
    said += [f"its key file {file} is not found from there"] * bool(file)
    return " and ".join(said)


def _endpoint(rev: Any, probes: Probes) -> tuple[str, str]:
    """(status, why) of a reviewer's endpoint: answers and serves the model, or not, or not asked."""
    if rev.kind != _LISTS_MODELS or not rev.base_url:
        return UNKNOWN, f"a {rev.kind} reviewer's endpoint is not probed before the run"
    if rev.api_key_env or rev.api_key_file:
        return UNKNOWN, "a keyed endpoint is not probed before the run"
    served = probes.models(rev.base_url, probes.endpoint_timeout_s)
    if not served:
        if (rev.launch or {}).get("command"):
            return UNKNOWN, "nothing answers at its endpoint yet; it is started on demand"
        return UNAVAILABLE, "nothing answers at its endpoint"
    if rev.model not in served:
        return UNAVAILABLE, f"its endpoint does not serve the model {rev.model}"
    return OK, ""


def _reviewer_route(rev: Any, gdef: GateDef, cfg: Config, ctx: Context, probes: Probes) -> Route:
    """One configured reviewer, checked in order: runnable, model named, key readable,
    independent of the author (where the gate asks it), endpoint serving the model."""

    def route(status: str, why: str = "") -> Route:
        return Route(REVIEWER, rev.name, status, why)

    if rev.kind == "command":
        if missing := CR.executable_missing(rev.command, path=_path(ctx)):
            return route(UNAVAILABLE, f"{missing} is not on the PATH it would run with")
    elif not str(rev.model).strip():
        return route(UNAVAILABLE, "it names no model")
    if gap := _key_gap(rev, ctx):
        return route(UNAVAILABLE, gap)
    if gdef.reviewer == "different_family":
        status, why = _independence(cfg, ctx, rev.model, rev.family)
        if status != OK:
            return route(status, why)
    if rev.kind == "command":
        return route(OK)
    return route(*_endpoint(rev, probes))


def _declared_model(c: Any, ctx: Context) -> str:
    """The model the companion's own config names in the context's tree, "" when none does."""
    if not (c.model_file and c.model_key):
        return ""
    path = ctx.cwd / c.model_file
    if not path.is_file():
        return ""
    try:
        value = tomlcfg.read_toml(path).get(c.model_key)
    except (OSError, ValueError):
        return ""
    return value.strip() if isinstance(value, str) else ""


def _probe(c: Any, ctx: Context, probes: Probes) -> tuple[str, str]:
    """(status, why) of the companion's ``lane_probe`` run in the context."""
    line = CR.Declared(shlex.join(c.lane_probe), f"companion {c.id} lane_probe")
    done = probes.runner.run(line, cwd=ctx.cwd, env=dict(ctx.env), timeout_s=probes.run_timeout_s)
    if not done.ran:
        if done.kind == CR.MISSING:
            return (
                UNAVAILABLE,
                f"{done.missing or c.lane_probe[0]} is not on the PATH it would run with",
            )
        return UNKNOWN, f"its probe could not run ({done.kind}): {done.reason}"[:_SAID_CHARS]
    said = " ".join((done.err or done.out).split())[-_SAID_CHARS:]
    if done.code != 0:
        return UNAVAILABLE, f"its probe `{line}` exited {done.code}" + (f": {said}" if said else "")
    if c.lane_probe_output:
        try:
            found = re.search(c.lane_probe_output, done.out + done.err)
        except re.error as e:
            return UNKNOWN, f"its lane_probe_output is not a regular expression: {e}"
        if not found:
            return UNAVAILABLE, (
                f"its probe `{line}` exited 0 without the output that says it works "
                "(lane_probe_output)"
            )
    return OK, ""


def _companion_route(c: Any, gdef: GateDef, cfg: Config, ctx: Context, probes: Probes) -> Route:
    """One companion that lists the gate. A command-line tool is probed in the context; an MCP
    server is an AID to the agent, and a launched lane's private config registers ddflow's alone."""

    def route(status: str, why: str = "", aid: bool = False) -> Route:
        return Route(COMPANION, c.id, status, why, aid)

    if c.is_mcp:
        return route(UNKNOWN, "an MCP server: registered per agent, not checked here", aid=True)
    program = (c.lane_probe or c.detect or [c.command])[0]
    if not program:
        return route(UNKNOWN, "it names no program to look for")
    if missing := CR.executable_missing(shlex.quote(program), path=_path(ctx)):
        hint = f" (install: {c.install})" if c.install else ""
        return route(UNAVAILABLE, f"{missing} is not on the PATH it would run with{hint}")
    status, why = _probe(c, ctx, probes) if c.lane_probe else (OK, "")
    if status != OK:
        return route(status, why)
    if model := _declared_model(c, ctx):
        ind, said = _independence(cfg, ctx, model)
        if ind != OK and gdef.reviewer == "different_family":
            return route(ind, said)
        if ind == UNAVAILABLE:
            return route(OK, f"{said}: its review adds no independence")
    return route(OK)


def _verdict(gate: str, gdef: GateDef, routes: list[Route]) -> GateRoutes:
    """A gate is served by ONE working route. With none declared the agent performs it; an aid
    that is missing never makes a gate unavailable."""
    if gdef.is_human_gate:
        return GateRoutes(gate, OK, "a person clears it")
    serving = [r for r in routes if not r.aid]
    kept = tuple(routes)
    if not serving:
        return GateRoutes(
            gate, OK, "the agent performs it; no tool or reviewer route is declared", kept
        )
    if not gdef.is_command_gate and not is_reviewer_gate(gate, gdef):
        return GateRoutes(gate, OK, "the agent performs it; its tools are aids", kept)
    if any(r.status == OK for r in serving):
        return GateRoutes(gate, OK, "a route works", kept)
    if any(r.status == UNKNOWN for r in serving):
        return GateRoutes(gate, UNKNOWN, "could not tell whether a route works", kept)
    return GateRoutes(gate, UNAVAILABLE, "no declared route works", kept)


def resolve(
    gate_ids: Iterable[str],
    gates: Mapping[str, GateDef],
    cfg: Config,
    ctx: Context,
    *,
    reviewers: Iterable[Any] = (),
    companions: Iterable[Any] = (),
    probes: Probes | None = None,
) -> list[GateRoutes]:
    """Every gate of ``gate_ids`` with its routes, checked in ``ctx``. A gate with no definition
    is reported unknown (its id is configured and nothing defines it), never skipped."""
    probes = probes or Probes()
    reviewers, companions = list(reviewers), list(companions)
    out: list[GateRoutes] = []
    for gate in dict.fromkeys(gate_ids):
        gdef = gates.get(gate)
        if gdef is None:
            out.append(GateRoutes(gate, UNKNOWN, "no gate of that id is defined"))
            continue
        routes = _command_route(gdef, ctx)
        if not gdef.is_command_gate and not gdef.is_human_gate:
            routes += [
                _reviewer_route(r, gdef, cfg, ctx, probes)
                for r in reviewers
                if r.enabled and gate in r.gates
            ]
            routes += [
                _companion_route(c, gdef, cfg, ctx, probes)
                for c in companions
                if gate in c.gates and (c.default or c.lane_probe)
            ]
        out.append(_verdict(gate, gdef, routes))
    return out


def tool_env(
    companions: Iterable[Any],
    gate_ids: Iterable[str],
    environ: Mapping[str, str] | None = None,
    operator_home: str = "",
) -> dict[str, str]:
    """The variables that point a lane at the operator's own store of each command-line tool
    serving one of ``gate_ids``: the operator's own value of the companion's ``home_env`` when
    set, else ``home_dir`` under ``operator_home``. A tool that declares neither gets nothing."""
    environ = os.environ if environ is None else environ
    wanted = set(gate_ids)
    out: dict[str, str] = {}
    for c in companions:
        if c.is_mcp or not c.home_env or not wanted.intersection(c.gates):
            continue
        value = environ.get(c.home_env, "")
        if not value and c.home_dir and operator_home:
            value = str(Path(operator_home) / c.home_dir)
        if value:
            out[c.home_env] = value
    return out
