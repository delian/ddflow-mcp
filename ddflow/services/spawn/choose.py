"""The spawn engine's one decision: what to DO with a plan (P-spawn.engine). Pure.

``ddflow spawn --worker W --item I`` (no ``--plan``, no ``--run``) plans the worker and acts on the
plan's chosen route: the supervised ``run`` route is STARTED (``spawn --run`` with the plan's exact
template and item, the lane id returned at once); every other route (native, process, manual) is
an instruction the caller carries out, since only a supervised lane is something ddflow starts on
its own; a refused plan is refused. ``--blocking`` (start, then wait for the lane) is a choice the
``spawn.allow_blocking`` knob must allow: a master that blocks on a long worker holds its session.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any

START, INSTRUCT, REFUSE = "start", "instruct", "refuse"


@dataclass(frozen=True)
class Choice:
    action: str  #: start | instruct | refuse
    why: str
    blocking: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def choose(
    plan: Mapping[str, Any], *, blocking: bool = False, allow_blocking: bool = False
) -> Choice:
    """What the engine does with ``plan`` (``Plan.to_dict()``)."""
    if plan.get("refused") or not plan.get("ready"):
        return Choice(REFUSE, "the plan is refused: each refusal names its next call")
    route = plan.get("route", "")
    if route != "run" or not (plan.get("run") or {}).get("call"):
        if blocking:
            return Choice(REFUSE, f"--blocking waits for a supervised lane; the route is {route}")
        return Choice(
            INSTRUCT,
            f"route {route}: ddflow starts only a supervised lane by itself; the caller runs the "
            "plan's instruction (nothing was started)",
        )
    if blocking and not allow_blocking:
        return Choice(
            REFUSE,
            "--blocking holds the caller until the worker ends; set spawn.allow_blocking true to "
            "allow it, or start the lane and read it with ddflow spawn wait <lane>",
        )
    return Choice(START, "route run: the supervised lane is started", blocking=blocking)
