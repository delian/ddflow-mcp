"""``ddflow spawn --run``: the refusals, judged before anything is claimed or started.

Pure: every fact (the kill file, the template and its approval, the live lanes in the registry,
the endpoint's headroom, whether the route's key NAME is set) is gathered by the caller
(``ddflow.api.spawn_run``) and handed in, so this module touches no file, process or clock. A run
starts only when ``refusals`` is empty; each refusal carries a ``code``, the reason and the exact
``next`` call (r-no-shell), and a refused run claims nothing and starts nothing.

Caps (all in ``[spawn]``): children per master (``max_children``), depth (``max_depth``: a worker
that is itself a live spawned lane is at depth 1, so with the default 1 it may not spawn), the
total budget the live workers may be approved for (``max_total_budget_usd``) and the endpoint's
slots (the route's ``concurrency``, shared with every other lane on it).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from ..lanes import registry as REG
from ..lanes.capacity import STRUCTURAL


@dataclass(frozen=True)
class Refusal:
    code: str
    reason: str
    next: str

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "reason": self.reason, "next": self.next}


def task_too_large(why: str, command: str) -> Refusal:
    """The registry entry cannot hold the caller's ``--task``; ``command`` takes a shorter one."""
    return Refusal(
        "task_too_large", f"{why}: shorten the task", f"{command} --task <a shorter text>"
    )


@dataclass(frozen=True)
class Inputs:
    spawn: Any  #: the ``[spawn]`` config section
    kill_file: str  #: its path as configured (for the message)
    kill_file_present: bool
    template: str  #: the name asked for
    template_found: bool
    template_problems: Sequence[str]
    template_budget_usd: float
    approval_reason: str  #: "" when a person approved the template at its current digest
    item: str
    item_known: bool
    caller: str  #: the caller's agent id
    caller_depth: int  #: 0 = top-level; a live spawned lane is its own depth
    live: Sequence[REG.Entry] = field(default_factory=tuple)  #: lanes that count against the caps
    started: Sequence[REG.Entry] = field(default_factory=tuple)  #: every kept lane (`max_starts`)
    key_missing: str = ""  #: the NAME of a key variable the route needs and this process lacks
    endpoint_refusals: Sequence[str] = ()  #: ``capacity.refusals``: a full or too small pool
    plugin_reason: str = ""  #: why current plugin bytes lack person consent ("" = approved/none)
    plugin_digest: str = ""  #: current lanehooks plugin-source digest, for diagnostics
    plugin_harness: str = ""  #: harness of the exact `lanes approve plugin:<harness>` route


def _switch(inp: Inputs) -> list[Refusal]:
    """The kill file and the knob: the two halves of the one switch."""
    out: list[Refusal] = []
    if inp.kill_file_present:
        out.append(
            Refusal(
                "kill_file",
                f"the kill file {inp.kill_file} exists: spawning is switched off",
                f"remove it to allow runs: rm {inp.kill_file}",
            )
        )
    if not inp.spawn.enabled:
        out.append(
            Refusal(
                "disabled",
                "spawn.enabled is false: ddflow starts no worker by itself",
                "ddflow config spawn.enabled true --local",
            )
        )
    return out


def _template(inp: Inputs) -> list[Refusal]:
    """The template exists, is valid and a person approved it at its digest; the item is known."""
    out: list[Refusal] = []
    if not inp.template_found:
        out.append(
            Refusal(
                "no_template",
                f"no lane template {inp.template!r} (the file named by swarm.launch_templates_file)",
                "ddflow lanes",
            )
        )
    else:
        out += [Refusal("bad_template", p, "ddflow lanes") for p in inp.template_problems]
        if inp.approval_reason:
            out.append(
                Refusal(
                    "unapproved",
                    f"template {inp.template!r} is not approved at its digest: {inp.approval_reason}",
                    f"a person runs: ddflow lanes approve {inp.template}",
                )
            )
        if inp.plugin_reason:
            out.append(
                Refusal(
                    "unapproved",
                    f"lane hook plugin consent is missing or stale at digest "
                    f"{inp.plugin_digest or 'unavailable'}: {inp.plugin_reason}",
                    f"a person runs: ddflow lanes approve plugin:{inp.plugin_harness}",
                )
            )
    if not inp.item_known:
        out.append(Refusal("no_item", f"no such item {inp.item!r}", "ddflow next"))
    return out


def _caps(inp: Inputs) -> list[Refusal]:
    """Children per master, depth and the total budget."""
    sp = inp.spawn
    out: list[Refusal] = []
    if sp.max_children < 1 or sp.max_depth < 1:
        out.append(
            Refusal(
                "caps_zero",
                "spawn.max_children or spawn.max_depth is 0: no worker may be started",
                "ddflow config spawn.max_children 3",
            )
        )
    if inp.caller_depth >= sp.max_depth:
        out.append(
            Refusal(
                "depth_cap",
                f"the caller is a worker at depth {inp.caller_depth} and spawn.max_depth is "
                f"{sp.max_depth}: a worker may not spawn another",
                "spawn from the top-level caller, or raise spawn.max_depth",
            )
        )
    mine = [e for e in inp.live if e.master == inp.caller]
    if len(mine) >= sp.max_children >= 1:
        out.append(
            Refusal(
                "max_children",
                f"{inp.caller or 'the caller'} already has {len(mine)} live worker(s) and "
                f"spawn.max_children is {sp.max_children}",
                "ddflow spawn status <lane> to see them, or raise spawn.max_children",
            )
        )
    if sp.max_starts > 0 and inp.caller:  # an anonymous start has no identity to count
        began = sum(1 for e in inp.started if e.master == inp.caller)
        if began >= sp.max_starts:
            out.append(
                Refusal(
                    "max_starts",
                    f"{inp.caller or 'the caller'} has started {began} lane(s) and "
                    f"spawn.max_starts is {sp.max_starts}",
                    "a person raises spawn.max_starts, or ddflow spawn status to see them",
                )
            )
    spent = sum(e.budget_usd for e in inp.live)
    if inp.template_found and spent + inp.template_budget_usd > sp.max_total_budget_usd:
        out.append(
            Refusal(
                "total_budget",
                f"live workers are approved for {spent:.2f} USD and this one adds "
                f"{inp.template_budget_usd:.2f}: above spawn.max_total_budget_usd "
                f"{sp.max_total_budget_usd:.2f}",
                "wait for a worker to end, or raise spawn.max_total_budget_usd",
            )
        )
    return out


def _route(inp: Inputs) -> list[Refusal]:
    """The route's key variable NAME and its endpoint slots."""
    out: list[Refusal] = []
    if inp.key_missing:
        out.append(
            Refusal(
                "key_unset",
                f"the route's key variable {inp.key_missing} is not set in this environment",
                f"export {inp.key_missing}=... (its value is never printed or stored)",
            )
        )
    out += [
        Refusal(
            "endpoint_slots",
            f"endpoint slot: {why}",
            # a static declaration never ends: waiting cannot help (capacity.STRUCTURAL)
            "lower [lanes.external_consumers], or raise [lanes] endpoint_slots (or the route's concurrency)"
            if STRUCTURAL in why
            else "wait for the holder named above to end, or raise [lanes] endpoint_slots (or the route's concurrency)",
        )
        for why in inp.endpoint_refusals
    ]
    return out


def refusals(inp: Inputs) -> list[Refusal]:
    """Every reason this run may not start, in a fixed order; empty means it may."""
    return [*_switch(inp), *_template(inp), *_caps(inp), *_route(inp)]
