"""The `[autodrive]` section: the unattended resumer (AD-unattended-resumer).

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob


@declare("autodrive")
@dataclass
class AutodriveConfig:
    """Whether and how ddflow resumes its own controller's stopped lanes without being asked (D-autodrive-answers, D-TE-Q8)."""

    resume: str = knob(
        "advise",
        doc="What an autodrive tick does about a stopped lane with unfinished work: 'off' reads nothing, 'advise' (default) only reports which lanes it would resume and why not the others, 'auto' adopts each resumable lane of THIS controller under its own identity (`lane.owned` adopt, a compare-and-swap, so two controllers never both take it) and relaunches it through the lane backend, inside `lane_cap`, `per_tick`, `retries` and `backoff_s`. It never resumes a lane while dispatch is paused, a lane a peer owns or lives under, an item waiting on an approval or on a held glob (it waits with `ddflow wait`), nor work that needs a person (a dirty tree, a merge), and it never kills a process. Every decision is a `lane.resume` event with actor 'autodrive'.",
        choices=("off", "advise", "auto"),
        strictest=("advise", "ddflow only reports what it would resume"),
    )
    lane_cap: int = knob(
        5,
        doc="Most lanes running at once, resumed ones included (default 5, D-autodrive-answers). A resume that would exceed it is skipped with the reason.",
        check=int_at_least(0),
    )
    per_tick: int = knob(
        2,
        doc="Most lanes one autodrive tick resumes (default 2). 0 resumes none.",
        check=int_at_least(0),
    )
    retries: int = knob(
        3,
        doc="Most resume attempts per lane inside `window_s`, failed launches included (default 3). Past it the lane is left to the operator, with the reason recorded; repeated identical attempts never become another silent wait.",
        check=int_at_least(0),
    )
    backoff_s: int = knob(
        300,
        doc="Seconds to wait after a lane's first resume attempt before the next (default 300); it doubles with every further attempt inside `window_s`.",
        check=int_at_least(0),
    )
    window_s: int = knob(
        21600,
        doc="Seconds a resume attempt counts against a lane's `retries` and its backoff (default 21600, six hours).",
        check=int_at_least(1),
    )
