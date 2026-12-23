"""A ddflow-side idle and wall timeout for a launched lane (HR-lane-driver).

An agent's own stream cannot be trusted to end: Hermes retries a rate limit inside itself, ten minutes a
time, and prints nothing meanwhile. The supervisor therefore stops a lane that has been silent for
``[lanes].run_idle_s`` seconds or has run for ``[lanes].run_wall_s``, and records class ``idle_timeout``.

The verdict is a pure function of three numbers (the start, the last event, now); ``run`` is the one
small loop that asks it on a timer and calls the stop it is given. Nothing here signals a process."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from ..gates import running


@dataclass
class Watchdog:
    """The bounds of one lane (0 turns a bound off) and the clock readings they are judged on."""

    idle_s: float
    wall_s: float
    start: float
    last: float = field(default=-1.0)

    def __post_init__(self) -> None:
        if self.last < 0:
            self.last = self.start

    def touch(self, now: float) -> None:
        """An event arrived at ``now``: the lane is not silent."""
        self.last = now

    def verdict(self, now: float) -> str:
        """ "" while the lane is inside its bounds, ``wall`` past the total time (events do not help),
        else ``idle`` past the silence bound."""
        if self.wall_s and now - self.start > self.wall_s:
            return "wall"
        if self.idle_s and now - self.last > self.idle_s:
            return "idle"
        return ""


def detail(kind: str, bound_s: float) -> str:
    """The sentence the end record keeps for a verdict."""
    if kind == "wall":
        return f"the lane ran past its wall bound of {bound_s:g} s (lanes.run_wall_s)"
    return f"the lane was silent for more than {bound_s:g} s (lanes.run_idle_s)"


def item_busy(repo: Path, item: str, wall: Callable[[], float]) -> Callable[[], bool]:
    """The probe of a lane's supervisor: ``item`` has a live gate, `ci run` or review within its expected
    duration. An item-less lane is never busy."""
    return lambda: bool(item) and running.in_flight(repo, item, wall())


def run(
    wd: Watchdog,
    now: Callable[[], float],
    stop: Callable[[str], None],
    done: threading.Event,
    every_s: float = 1.0,
    busy: Callable[[], bool] | None = None,
) -> None:
    """Ask the verdict every ``every_s`` seconds until ``done`` is set; on the first verdict call
    ``stop(kind)`` once and return.

    ``busy`` says the lane is blocked in a registered run of its own item (a gate, a ci run, a review): that
    is activity, not silence, so the silence clock restarts at every tick while it holds (the bound
    counts from the run's end, not from the last probe). It never lifts the
    wall bound, and the run itself is bounded by its expected duration (``running.in_flight``)."""
    while not done.wait(every_s):
        t = now()
        if busy is not None and wd.idle_s and busy():
            wd.touch(t)
        kind = wd.verdict(t)
        if kind:
            stop(kind)
            return
