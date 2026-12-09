"""The launch decision of a dispatch tick: may it start lanes, and which of the planned ones.

Pure (P-agent-parity.dispatch-launch). The facts (mode, kill switch, kill file, caps) arrive as
values; nothing here reads a file, a clock or the registry. The API half
(`ddflow.api.dispatch_launch`) gathers the facts, runs each admitted start through the lane
backend registry and records the audit note.

Launching is a person's choice at every layer: the mode is operator-only and defaults to
`propose`, a kill switch (knob or file) refuses the whole tick, and a template that no person
approved at its current digest is never started.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class Gate:
    """Everything the tick judges before it starts anything."""

    mode: str
    enabled: bool
    kill_file_present: bool
    launch_max: int


@dataclass(frozen=True)
class Refusal:
    code: str
    reason: str
    next: str


def refusals(g: Gate) -> tuple[Refusal, ...]:
    """Every reason the tick may not launch; empty means it may."""
    out: list[Refusal] = []
    if g.mode != "launch":
        out.append(
            Refusal(
                "mode-propose",
                f"dispatch.mode is {g.mode!r}: dispatch only proposes",
                "a person sets it: ddflow config --local --set dispatch.mode=launch",
            )
        )
    if not g.enabled:
        out.append(
            Refusal(
                "disabled",
                "dispatch.enabled is false (the kill switch)",
                "ddflow config --set dispatch.enabled=true",
            )
        )
    if g.kill_file_present:
        out.append(
            Refusal(
                "kill-file",
                "the dispatch kill file exists",
                "ddflow dispatch on (a kill file made by hand with touch: remove it by hand)",
            )
        )
    if g.launch_max <= 0:
        out.append(
            Refusal(
                "launch-max",
                "dispatch.launch_max is 0: a tick starts no lane",
                "ddflow config --set dispatch.launch_max=N",
            )
        )
    return tuple(out)


@dataclass(frozen=True)
class Pick:
    """The starts to run now and those the per-tick cap held back."""

    take: tuple[dict, ...]
    held: tuple[dict, ...]


def pick(starts: Sequence[dict], launch_max: int) -> Pick:
    """The first ``launch_max`` starts in plan order; the plan's order is the start order."""
    n = max(0, int(launch_max))
    return Pick(tuple(starts[:n]), tuple(starts[n:]))
