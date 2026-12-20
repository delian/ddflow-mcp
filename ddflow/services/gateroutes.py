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

import re
import shlex
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ..adapters.reviewer_clients import CLIENTS
from ..config import Config
from ..infra import tomlcfg
from . import cmdrunner as CR
from . import review_keys
from .gates.defs import GateDef
from .gates.reviewers import (
    family_of_name_or_value,
    independence_level,
    is_author_model,
    is_reviewer_gate,
    review_tier,
)
from .review import login as LG
from .review.transport import served_models
from .review_priority import parse_gate_order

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
    #: The environment the probes themselves are sent from, when it is not ``env`` (a lane is
    #: checked from its launcher). None: the same one.
    probed_from: Mapping[str, str] | None = None


@dataclass(frozen=True)
class Probes:
    """What reaches outside the process, so a test checks the rules without a tool or a network.

    ``runner`` runs a declared line (`cmdrunner.CommandRunner`); ``models`` lists the model ids
    an endpoint serves, None when it could not tell (`review.transport.served_models`); the two timeouts bound them."""

    runner: Any = field(default_factory=CR.CommandRunner)
    models: Callable[[str, float], list[str] | None] = served_models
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


def _path(ctx: Context) -> str:
    """The PATH a child of the context searches (`cmdrunner.search_path`): never the launcher's."""
    return CR.search_path(ctx.env)


def _program(line: str, ctx: Context) -> tuple[str, str, str]:
    """(status, program, why) of the program ``line`` starts: a plain word is on the context's
    PATH or it is not; anything else (a path, shell syntax, a builtin) is not judged here."""
    program = CR.leading_program(line)
    if not program:
        shown = line.strip().split()[0] if line.strip() else "(empty)"
        return (
            UNKNOWN,
            shown,
            "not a plain program name: whether it can run is not judged before the run",
        )
    if CR.executable_missing(line, path=_path(ctx)):
        return UNAVAILABLE, program, f"{program} is not on the PATH it would run with"
    return OK, program, ""


def _command_route(gdef: GateDef, ctx: Context) -> list[Route]:
    """The program a command gate runs: on the PATH it runs with (the gate's own ``env`` over
    the context's, as its run lays them), not there, or not judged."""
    if not gdef.is_command_gate:
        return []
    status, program, why = _program(gdef.command, replace(ctx, env={**ctx.env, **gdef.env}))
    return [Route(COMMAND, program, status, why)]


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
    # nothing established is not the same as disproved: a family nobody recognises
    # ([agent].families) leaves it open, and the review's own check may still be met
    theirs = family.strip() or family_of_name_or_value(model, cfg)
    own = is_author_model(model, ctx.author, cfg.agent.families)
    if not own and not (theirs and family_of_name_or_value(ctx.author, cfg)):
        return UNKNOWN, (
            f"the family of the author ({ctx.author}) or of {model or 'its model'} is not "
            "recognised ([agent].families), so independence cannot be judged"
        )
    return UNAVAILABLE, (
        f"{model or 'its model'} is not independent of the author ({ctx.author}) at "
        f"[agent].reviewer_independence = {level}"
    )


def _key_gap(rev: Any, ctx: Context) -> str:
    """Why the reviewer's key cannot be used from the context, "" when it can or none is asked:
    the rules of the review itself (`review_keys.resolve_key`), asked of the context's
    environment and home. Names and paths only; the value is never kept."""
    name = str(rev.api_key_env or "")
    # the variable its kind's client asks for when the reviewer names none, as the review does
    default = review_keys.kind_default_env(rev.kind) or name
    got = review_keys.resolve_key(name, str(rev.api_key_file or ""), default, environ=ctx.env)
    if got or not got.reason:
        return ""
    return f"{got.reason}, from that environment (a key variable is passed with [lanes].pass_env)"


#: The variables that route a program's requests (the proxy convention, either case): a probe
#: sent under other values than the review will run with says nothing about the review.
_PROXY_VARS = ("http_proxy", "https_proxy", "all_proxy", "no_proxy")


def _routed_alike(ctx: Context) -> bool:
    """Whether a request from where the probes are sent takes the road one from ``ctx`` would."""
    if ctx.probed_from is None:
        return True

    def roads(env: Mapping[str, str]) -> dict[str, str]:
        return {n: env.get(n) or env.get(n.upper()) or "" for n in _PROXY_VARS}

    return roads(ctx.env) == roads(ctx.probed_from)


def _endpoint(rev: Any, ctx: Context, probes: Probes) -> tuple[str, str]:
    """(status, why) of a reviewer's endpoint: answers and serves the model, or not, or not asked."""
    if rev.kind != _LISTS_MODELS or not rev.base_url:
        return UNKNOWN, f"a {rev.kind} reviewer's endpoint is not probed before the run"
    if rev.api_key_env or rev.api_key_file:
        return UNKNOWN, "a keyed endpoint is not probed before the run"
    if not _routed_alike(ctx):
        return UNKNOWN, (
            "its endpoint is not probed: the proxy variables it would be reached with differ "
            "from the launcher's, so an answer from here would not be its answer"
        )
    try:
        served = probes.models(rev.base_url, probes.endpoint_timeout_s)
    except (OSError, ValueError) as e:  # an endpoint that cannot be asked is not a verdict
        return UNKNOWN, f"its endpoint could not be asked ({type(e).__name__})"
    if served is None:
        return UNKNOWN, "its endpoint did not answer in time, or not with a model list"
    if not served:
        if (rev.launch or {}).get("command"):
            return UNKNOWN, "nothing answers at its endpoint yet; it is started on demand"
        return UNAVAILABLE, "nothing answers at its endpoint"
    if rev.model not in served:
        return UNAVAILABLE, f"its endpoint does not serve the model {rev.model}"
    return OK, ""


def _reviewer_route(
    rev: Any, independent: bool, cfg: Config, ctx: Context, probes: Probes
) -> Route:
    """One configured reviewer, checked in order: runnable, model named, key usable,
    independent of the author (``independent``: the gate is a reviewer gate), endpoint serving
    the model."""

    def route(status: str, why: str = "") -> Route:
        return Route(REVIEWER, rev.name, status, why)

    # what the review itself refuses before it sends anything (`review.runner._preflight`)
    if rev.kind == "command":
        if not rev.command.strip():
            return route(UNAVAILABLE, "it is a command reviewer and names no command")
        # the review runs its command with the reviewer's own variables over the environment,
        # and with its model written into the line (`review.engine._chat_command`)
        ctx = replace(ctx, env={**ctx.env, **rev.env})
        status, _, why = _program(rev.command.replace("{model}", rev.model), ctx)
        if status != OK:
            return route(status, why)
        # a login the lane's home may lack: its own probe, run where the review will run
        if why := LG.gap(
            rev, ctx.env, ctx.cwd, runner=probes.runner, timeout_s=probes.run_timeout_s
        ):
            return route(UNAVAILABLE, why)
    elif rev.kind not in CLIENTS:
        return route(UNAVAILABLE, f"no reviewer client of kind {rev.kind!r} is registered")
    elif not str(rev.model).strip() or not str(rev.base_url).strip():
        return route(UNAVAILABLE, "it names no base_url or no model")
    # a command reviewer's run reads no key of ddflow's: its line and its own variables are all
    if rev.kind != "command" and (gap := _key_gap(rev, ctx)):
        return route(UNAVAILABLE, gap)
    if independent:
        status, why = _independence(cfg, ctx, rev.model, rev.family)
        if status != OK:
            return route(status, why)
    if rev.kind == "command":
        return route(OK)
    return route(*_endpoint(rev, ctx, probes))


def _declared_model(c: Any, ctx: Context) -> tuple[str, str]:
    """(the model the companion's own config names in the context's tree, why it could not be
    read). Both "" when the companion declares no place for it or the file is not there."""
    if not (c.model_file and c.model_key):
        return "", ""
    path = ctx.cwd / c.model_file
    if not path.is_file():
        return "", ""
    try:
        value = tomlcfg.read_toml(path).get(c.model_key)
    except (OSError, ValueError) as e:
        return (
            "",
            f"its {c.model_file} cannot be read ({type(e).__name__}), so its model is unknown",
        )
    return (value.strip() if isinstance(value, str) else ""), ""


def _model_unknown(c: Any) -> str:
    """Why a working tool's independence of the author cannot be judged: nothing says its model."""
    if c.model_file and c.model_key:
        where = f"its {c.model_file} names no `{c.model_key}`"
    else:
        where = "it declares no model_file and model_key"
    return f"{where}, so whether its model is independent of the author cannot be judged"


def _probe(c: Any, ctx: Context, probes: Probes) -> tuple[str, str]:
    """(status, why) of the companion's ``lane_probe`` run in the context."""
    line = CR.Declared(shlex.join(c.lane_probe), f"companion {c.id} lane_probe")
    done = probes.runner.run(line, cwd=ctx.cwd, env=dict(ctx.env), timeout_s=probes.run_timeout_s)
    if not done.ran:
        if done.kind in (CR.MISSING, CR.NOT_FOUND):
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


#: Said of a probe that is not the operator's own to run.
_PROJECT_PROBE = (
    "its lane_probe is declared by the project and is not run before a lane starts; "
    "declare the companion in .ddflow/local/companions.toml to have it probed"
)


def _probe_key(c: Any) -> tuple[str, tuple[str, ...], str]:
    """What makes a probe the same probe: the tool, the line run and the output asked of it."""
    return str(c.id), tuple(c.lane_probe), str(c.lane_probe_output)


def _companion_route(
    c: Any, independent: bool, cfg: Config, ctx: Context, probes: Probes, may_run: bool
) -> Route:
    """One companion that lists the gate. A command-line tool is looked for on the context's
    PATH and, when its probe is one the operator's own registry declares (``may_run``), probed
    there; a probe only the project declares is never executed. An MCP server is an AID to the
    agent, and a launched lane's private config registers ddflow's alone."""

    def route(status: str, why: str = "", aid: bool = False) -> Route:
        return Route(COMPANION, c.id, status, why, aid)

    if c.is_mcp:
        return route(UNKNOWN, "an MCP server: registered per agent, not checked here", aid=True)
    runs = bool(c.lane_probe) and may_run
    # a probe that will not be run says nothing: the tool's own program is what is looked for
    program = ((c.lane_probe if runs else ()) or c.detect or [c.command])[0]
    if not program:
        if c.lane_probe:
            return route(UNKNOWN, _PROJECT_PROBE)
        return route(UNKNOWN, "it names no program to look for")
    status, _, why = _program(shlex.quote(program), ctx)
    if status == UNAVAILABLE and c.install:
        why += f" (install: {c.install})"
    if status == OK and c.lane_probe:
        if not runs:
            return route(UNKNOWN, _PROJECT_PROBE)
        status, why = _probe(c, ctx, probes)
    if status != OK:
        return route(status, why)
    if not independent:
        return route(OK)
    model, unread = _declared_model(c, ctx)
    if not model:
        if independence_level(cfg) == "off":
            return route(OK)
        return route(UNKNOWN, unread or _model_unknown(c))
    return route(*_independence(cfg, ctx, model))


def _reviewed(gate: str, gdef: GateDef) -> bool:
    """Whether the gate is cleared by a review at all: any reviewer policy it declares, or a
    shipped review gate that declares none. Independence is asked only of the stricter kind
    (`is_reviewer_gate`); a route that does not work serves neither."""
    return bool(gdef.reviewer) or is_reviewer_gate(gate, gdef)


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
    if not gdef.is_command_gate and not _reviewed(gate, gdef):
        return GateRoutes(gate, OK, "the agent performs it; its tools are aids", kept)
    if any(r.status == OK for r in serving):
        return GateRoutes(gate, OK, "a route works", kept)
    if any(r.status == UNKNOWN for r in serving):
        return GateRoutes(gate, UNKNOWN, "could not tell whether a route works", kept)
    return GateRoutes(gate, UNAVAILABLE, "no declared route works", kept)


def _not_there(named: Iterable[str], found: set[str]) -> list[Route]:
    """The reviewers a gate's own order asks for that no enabled reviewer serving it is."""
    why = "the gate's order names it, and no enabled reviewer of that name serves the gate"
    return [Route(REVIEWER, n, UNAVAILABLE, why) for n in dict.fromkeys(named) if n not in found]


def resolve(
    gate_ids: Iterable[str],
    gates: Mapping[str, GateDef],
    cfg: Config,
    ctx: Context,
    *,
    reviewers: Iterable[Any] = (),
    companions: Iterable[Any] = (),
    operator_companions: Iterable[Any] = (),
    probes: Probes | None = None,
) -> list[GateRoutes]:
    """Every gate of ``gate_ids`` with its routes, checked in ``ctx``. A gate with no definition
    is reported unknown (its id is configured and nothing defines it), never skipped.

    ``companions`` is every declared tool; ``operator_companions`` the ones the shipped registry
    and the machine-local layer declare. A tool's probe is executed only when it is one of
    theirs, line for line; any other is could-not-tell."""
    probes = probes or Probes()
    reviewers, companions = list(reviewers), list(companions)
    # the probes that may be EXECUTED: the registry is project-writable, a probe is a command
    own = {_probe_key(c) for c in operator_companions}
    order = parse_gate_order(cfg.review.gate_order)
    out: list[GateRoutes] = []
    for gate in dict.fromkeys(gate_ids):
        gdef = gates.get(gate)
        if gdef is None:
            out.append(GateRoutes(gate, UNKNOWN, "no gate of that id is defined"))
            continue
        routes = _command_route(gdef, ctx)
        if not gdef.is_command_gate and not gdef.is_human_gate:
            independent = is_reviewer_gate(gate, gdef)
            # a per-gate order names every reviewer the gate may run (`review_priority`)
            named = order.get(gate)
            mine = [
                r
                for r in reviewers
                if r.enabled and gate in r.gates and (named is None or r.name in named)
            ]
            routes += [_reviewer_route(r, independent, cfg, ctx, probes) for r in mine]
            routes += _not_there(named or (), {r.name for r in mine})
            routes += [
                _companion_route(c, independent, cfg, ctx, probes, _probe_key(c) in own)
                for c in companions
                if gate in c.gates
            ]
        out.append(_verdict(gate, gdef, routes))
    return out


def tool_env(
    companions: Iterable[Any],
    gate_ids: Iterable[str],
    environ: Mapping[str, str],
    operator_home: str = "",
) -> dict[str, str]:
    """The variables that point a lane at the operator's own store of each command-line tool
    serving one of ``gate_ids``: the launcher's own value (``environ``) of the companion's
    ``home_env`` when set, else ``home_dir`` under ``operator_home``. A tool that declares
    neither gets nothing.

    The registry is project-writable, so ``home_env`` may name ANY variable of the launcher. Only
    a value that is a store is carried: an absolute path of a directory that exists. A variable
    set to anything else (a key, a token) reaches no lane, and the default place is not guessed
    in its stead."""
    wanted = set(gate_ids)
    out: dict[str, str] = {}
    for c in companions:
        if c.is_mcp or not c.home_env or not wanted.intersection(c.gates):
            continue
        value = environ.get(c.home_env, "")
        if value:
            if _is_store(value):
                out[c.home_env] = value
        elif c.home_dir and operator_home:
            out[c.home_env] = str(Path(operator_home) / c.home_dir)
    return out


def _is_store(value: str) -> bool:
    """Whether a variable's value names a store: an absolute path of an existing directory."""
    try:
        return Path(value).is_absolute() and Path(value).is_dir()
    except (OSError, ValueError):
        return False
