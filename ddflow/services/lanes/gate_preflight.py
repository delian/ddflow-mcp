"""The gates of a lane's item, checked in the LANE's environment before it starts (B38f43cf0dd).

Two steps, both from what the configuration declares (`gateroutes`), neither naming a gate:

* ``share_stores`` adds to the lane's launch the variables that point it at the operator's own
  store of each command-line tool serving one of its gates. A lane's HOME is private, so a tool
  that keeps its store there opened an empty one and reviewed through the lane's agent config.
* ``check`` resolves every gate of the item's pipeline in the environment the lane will hand
  its children (`lane_headless.preview_env`) and says which would be unavailable there.
  ``[lanes] gate_preflight`` decides what that does to the launch: refuse, warn or off.

No model is reached: a tool's own probe and an endpoint's model list are the only calls, and
``probes`` replaces both in a test.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ...adapters import env as ENV
from ...config import Config
from .. import companions as CO
from .. import gateroutes as GR
from ..approvals._harness_scan import operator_home
from ..gates.defs import load_gates, pipeline_for, required_gates
from ..gates.kinds import not_applicable
from ..lane_headless import preview_env
from ..review.model import load_reviewers

REFUSE, WARN, OFF = "refuse", "warn", "off"
KNOB = "[lanes] gate_preflight"
LOCAL_REGISTRY = ".ddflow/local/companions.toml"


@dataclass(frozen=True)
class Verdict:
    """``refusal``: why no lane starts (empty: it may). ``notes``: what the launch note says."""

    refusal: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


def gate_ids(state: Any, item: str, cfg: Config, repo: Path) -> list[str]:
    """The gates the lane's item owes: its pipeline without the ones the shared rule
    (`gates.kinds.not_applicable`) says it does not run, as the gate status leaves them out.
    No diff is read before a lane starts, so a required gate is never excused by the item's
    declared globs alone. With definitions that cannot be read the whole pipeline is kept;
    `check` then says they cannot be read."""
    row = state.items[item]
    pipeline = pipeline_for(row, cfg)
    try:
        defs = load_gates(repo, cfg)
    except (OSError, ValueError):
        return pipeline
    off = not_applicable(row, pipeline, defs, required=required_gates(cfg, defs))
    return [g for g in pipeline if g not in off]


def share_stores(prep: Any, repo: Path, gates: list[str]) -> Any:
    """``prep`` with the store variables of the tools serving ``gates`` in its launch.

    A store is the person's own files, so which variable and directory it is comes from the
    shipped registry and the machine-local layer only (`companions.load_operator`); the
    committed project files say which gates a tool serves, never where a lane may reach. A
    project entry that declares a store of its own is named in the launch note and not
    shared. A variable the launch already fixes or passes on (``pass_env``), and the lane's
    HOME, stay as they are, and so does everything when the registry cannot be read."""
    try:
        tools, trusted = CO.load(repo), {c.id: c for c in CO.load_operator(repo)}
    except (OSError, ValueError):  # an unreadable registry: `check` says so, nothing is shared
        return prep
    wanted = set(gates)
    serving = [c for c in tools if wanted.intersection(c.gates)]
    mine = [replace(trusted[c.id], gates=c.gates) for c in serving if c.id in trusted]
    stores = GR.tool_env(mine, gates, ENV.DEFAULT.snapshot(), operator_home())
    spec = prep.spec
    own = {"HOME", *spec.fixed_env, *spec.pass_env}
    fresh = {k: v for k, v in stores.items() if k not in own}
    held = [
        f"{c.id} ({c.home_env})"
        for c in serving
        if c.home_env and (c.id not in trusted or trusted[c.id].home_env != c.home_env)
    ]
    notes = tuple(getattr(prep, "notes", ()))
    if held:
        notes += (
            f"tool stores: not shared with the lane: {', '.join(held)}: declared by the "
            f"project; a store is shared when the companion is declared in "
            f"{LOCAL_REGISTRY} on this machine",
        )
    return replace(prep, spec=replace(spec, fixed_env={**spec.fixed_env, **fresh}), notes=notes)


def check(
    prep: Any,
    repo: Path,
    worktree: Path,
    gates: list[str],
    cfg: Config,
    *,
    author: str,
    probes: GR.Probes | None = None,
) -> Verdict:
    """Resolve ``gates`` in the lane's environment. Unavailable gates refuse the launch
    (``refuse``) or are noted (``warn``); a gate that could not be judged is only ever noted."""
    mode = cfg.lanes.gate_preflight
    if mode == OFF:
        return Verdict()
    probes = probes or GR.Probes(run_timeout_s=float(cfg.companions.tool_probe_timeout_s))
    launcher = ENV.DEFAULT.snapshot()
    try:
        found = GR.resolve(
            gates,
            load_gates(repo, cfg),
            cfg,
            GR.Context(
                env=preview_env(prep.spec, launcher),
                cwd=Path(worktree),
                author=author,
                probed_from=launcher,
            ),
            reviewers=load_reviewers(repo),
            companions=CO.load(repo),
            operator_companions=CO.load_operator(repo),
            probes=probes,
        )
    except (OSError, ValueError) as e:  # a gate, reviewer or companion file that cannot be read
        return Verdict(
            notes=(f"gate preflight: could not tell: the gate configuration cannot be read: {e}",)
        )
    down = [g for g in found if g.status == GR.UNAVAILABLE]
    unsure = [g for g in found if g.status == GR.UNKNOWN]
    notes = tuple(f"gate preflight: could not tell: {g.line()}" for g in unsure)
    if not down:
        return Verdict(notes=notes)
    lines = tuple(f"gate {g.line()}" for g in down)
    if mode == REFUSE:
        how = (
            f"{len(down)} gate(s) would be unavailable for this lane; fix the route, or set "
            f'{KNOB} = "warn" to start it anyway'
        )
        return Verdict(refusal=(*lines, how), notes=notes)
    return Verdict(
        notes=(*(f"gate preflight: unavailable for this lane: {g.line()}" for g in down), *notes)
    )
