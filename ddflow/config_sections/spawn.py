"""The `[spawn]` section: how a caller starts another agent (`ddflow spawn --plan`).

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, knob

#: The routes a plan may choose, as the knob and the planner both spell them.
ROUTES = ("native", "process", "manual")


def _routes(v: object) -> str:
    ok = (
        isinstance(v, list)
        and bool(v)
        and all(isinstance(x, str) and x in ROUTES for x in v)
        and len(set(v)) == len(v)
    )
    return "" if ok else f"a non-empty list of distinct routes from {list(ROUTES)}"


def _whole(v: object) -> str:
    ok = isinstance(v, int) and not isinstance(v, bool) and v >= 0
    return "" if ok else "a whole number of zero or more"


@declare("spawn")
@dataclass
class SpawnConfig:
    """Starting a worker agent from a caller: the plan (`ddflow spawn --plan`), its caps and defaults."""

    route_order: list[str] = knob(
        factory=lambda: ["native", "process", "manual"],
        doc="The routes `ddflow spawn --plan` tries, first usable wins: `native` (the caller's own harness starts a subagent with its built-in call), `process` (an argv run as a separate process, through the shell tool of the caller or by ddflow itself), `manual` (a printed brief a person carries to the worker). A route left out is never chosen. `manual` is the last resort a plan may always fall back to.",
        check=_routes,
    )
    max_children: int = knob(
        3,
        doc="Most workers one master may have running at once. The plan states the cap in force; it cannot count workers started by hand, which no record names (that count is `unverified` in the plan). 0 refuses every spawn.",
        check=_whole,
    )
    max_depth: int = knob(
        1,
        doc="Deepest chain of spawns: a caller that is itself a worker at this depth may not spawn another (1: a worker never spawns). The plan refuses when the depth the caller reports is at the cap. 0 refuses every spawn.",
        check=_whole,
    )
    default_profile: str = knob(
        "",
        doc="The permissions profile a plan uses when the caller names none (`ddflow spawn --plan --permissions`), such as `auto` for a harness that has one. Empty (the default): no permission flag is passed, so the worker's own default applies, which is the most restrictive a headless run has. A name the worker's harness has no profile for is refused by the plan.",
    )
    require_model: bool = knob(
        True,
        doc="Refuse a plan that names no model: a worker whose model the harness chooses is a hidden model, and its cost and quality cannot be told afterwards. false lets the harness's default model run, which the plan then lists as `unverified`.",
    )
    require_budget_cap: bool = knob(
        True,
        doc="Refuse a plan that asks for a budget (`--budget-usd`) on a harness with no budget flag, because ddflow cannot yet stop a spawned process on cost and a cap nobody enforces is not a cap. false accepts it and lists the cap as `unverified` in the plan.",
    )
    where: str = knob(
        "auto",
        doc="Where ddflow runs relative to the caller's machine. `local`: the same machine, so the plan may say ddflow could run the worker itself. `remote`: a remote server or a container with no access to the caller's shell and files, so the plan only instructs (the exact argv, cwd and expected outcome for the caller to run, then the call that records the result as `agent_reported`). `auto` (the default) is `remote` inside a container and `local` elsewhere. `ddflow spawn --plan --remote` forces `remote` for one call.",
        choices=("auto", "local", "remote"),
        strictest=("remote", "ddflow runs nothing itself and only instructs the caller"),
    )
    brief_chars: int = knob(
        4000,
        doc="Characters of the task brief a plan quotes in its text form (the JSON form carries it whole). 0 quotes none.",
        check=_whole,
    )
