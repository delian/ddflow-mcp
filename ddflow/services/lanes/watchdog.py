"""A ddflow-side idle and wall timeout for a launched lane (HR-lane-driver).

An agent's own stream cannot be trusted to end: Hermes retries a rate limit inside itself, ten minutes a
time, and prints nothing meanwhile. The supervisor therefore stops a lane that has been silent for
``[lanes].run_idle_s`` seconds or has run for ``[lanes].run_wall_s``, and records class ``idle_timeout``.
The end record also keeps what was pending then (``pending``), so a hung model request can be told from a
long foreground command.

The verdict is a pure function of three numbers (the start, the last event, now); ``run`` is the one
small loop that asks it on a timer and calls the stop it is given. Nothing here signals a process."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...adapters import proc as P
from ..gates import running

#: Bounds of the evidence sentence, so an end record stays one line.
_NAME_CHARS, _PROCESSES = 80, 8


@dataclass
class Watchdog:
    """The bounds of one lane (0 turns a bound off) and the clock readings they are judged on."""

    idle_s: float
    wall_s: float
    start: float
    last: float = field(default=-1.0)
    heard: str = ""  #: the newest stream event (`label`), "" before the first
    heard_at: float = 0.0
    unread: int = 0  #: stdout lines no stream rule had read, as counted at that event

    def __post_init__(self) -> None:
        if self.last < 0:
            self.last = self.start

    def touch(self, now: float, what: str = "", unread: int = 0) -> None:
        """An event arrived at ``now``: the lane is not silent. ``what`` names a stream event; a
        touch without one (a busy probe) is not remembered as the last thing heard."""
        self.last = now
        if what:
            self.heard, self.heard_at, self.unread = what, now, unread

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


def _short(value: Any) -> str:
    return " ".join(str(value).split())[:_NAME_CHARS]


def label(ev: Any) -> str:
    """One stream event as evidence: its kind, and for a tool its name and status. Never the tool's
    input, output or the model's words."""
    fields = ev.fields or {}
    if ev.event != "tool" or not fields.get("name"):
        return str(ev.event)
    status = fields.get("status")
    return f"tool {_short(fields['name'])}" + (f" ({_short(status)})" if status else "")


def pending(wd: Watchdog, now: float, unread: int, processes: list[str] | None) -> str:
    """What the lane was doing when it was stopped, as far as ddflow can see it: its last stream
    event, the lines printed since that no rule read, and the processes under it. A lane whose last
    event is a finished tool call and that runs no command of its own was waiting on its client."""
    if wd.heard:
        said = f"last stream event: {wd.heard}, {now - wd.heard_at:.0f} s before the stop"
    else:
        said = "no stream event since the start"
    if unread > wd.unread:
        said += f"; {unread - wd.unread} stdout line(s) since that no stream rule read"
    names = "not readable here" if processes is None else ", ".join(processes) or "none"
    return f"; {said}; processes under the lane: {names}"


def evidence(wd: Watchdog, clock: Callable[[], float], handle: Any, pid: int) -> str:
    """``pending`` for a running lane: read BEFORE the stop, which ends its processes."""
    names = P.descendant_names(pid, limit=_PROCESSES) if pid > 0 else None
    return pending(wd, clock(), getattr(handle, "skipped", 0), names)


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
