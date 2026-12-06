"""The `[dispatch]` section: the hook hint that tells a master session what to start.

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath

from ._docs import declare, knob


def _inside(v: object) -> str:
    """A path inside the project: not absolute (POSIX, drive or UNC), no backslash start, no `..`."""
    ok = (
        isinstance(v, str)
        and bool(v)
        and not PurePosixPath(v).is_absolute()
        and not PureWindowsPath(v).is_absolute()
        and not PureWindowsPath(v).drive
        and not v.startswith(("/", "\\"))
        and ".." not in PurePosixPath(v.replace("\\", "/")).parts
    )
    return "" if ok else "a path inside the project (relative, no `..`)"


def _whole(v: object) -> str:
    ok = isinstance(v, int) and not isinstance(v, bool) and v >= 0
    return "" if ok else "a whole number of zero or more"


@declare("dispatch")
@dataclass
class DispatchConfig:
    """`ddflow dispatch` and the hint its hook rung gives the master session."""

    nudge: bool = knob(
        False,
        doc="Turn the dispatch hint on (default off). When on, the SessionStart and UserPromptSubmit hooks `ddflow hooks install` writes ask `ddflow dispatch` what could start now and show the session one short line. Ordinary ready-start lines, `N slots free; start: A, B`, require a free slot, a ready item, and a changed line since the last one shown. Recovery/resume lines need no launch-template start; actionable completion, pending operator questions, and unavailable-work manual questions can appear without a free slot. It starts nothing: the session spawns the agents with its own tools. It never nags when nothing is startable, honours `schedule` caps and reserved slots (the plan already does), and a failure inside it is swallowed. Set it per project in .ddflow/config.toml, per machine in .ddflow/local/config.toml, or with `ddflow config --set dispatch.nudge=true`.",
    )
    nudge_cooldown_s: int = knob(
        1200,
        doc="Seconds a CHANGED hint waits after the last one shown before it is shown (default 1200, 20 minutes). An unchanged hint is never repeated, whatever this says; 0 shows every change at once.",
        check=_whole,
    )
    nudge_max_chars: int = knob(
        400,
        doc="Longest hint in characters (default 400, about 100 tokens). Typed continuations and approval questions are compacted with exact commands and approval identity intact; an operation that still does not fit is suppressed, never partially clipped. Ordinary start lists are cut with an ellipsis.",
        check=_whole,
    )
    nudge_max_items: int = knob(
        5,
        doc="At most this many item names on one ordinary autonomous-start hint (default 5); the rest are counted as `(+N more)`. Pending questions, merged completions, and admitted no-worktree continuations are outside that ordinary-start count because they need different/no schedule slots.",
        check=_whole,
    )
    actions_max: int = knob(
        8,
        doc="Most actions one control-session pass takes unattended (default 8): the cap `[recovery] session_start = auto` applies to the lanes it adopts at a session start, and the one a later dispatch tick shares (D-autodrive-answers). 0 takes none.",
        check=_whole,
    )
    resume_per_lane_h: int = knob(
        2,
        doc="Shared unattended resume budget (default 2): `[recovery] session_start=auto` counts `lane.resume` events per lane, while dispatch recovery counts per-item acquisitions following `item.paused`, `lease.expired`, a bare release of still-running work, or a measured wall-clock TTL lapse inside `[recovery] window_s`. Both use this same value and become unavailable when their respective count is exhausted; 0 disables both unattended routes. Guidance-only dispatch scope and person questions remain separate.",
        check=_whole,
    )
    mode: str = knob(
        "propose",
        doc="What `ddflow dispatch` does with the plan: 'propose' (default) only advises, 'launch' lets `ddflow dispatch --launch` (a tick run by a control session, cron or a scheduler job) START the planned lanes through the lane backend `dispatch.backend`, from operator-approved launch templates only. Operator-only: a committed project file cannot turn launching on; set it in .ddflow/local/config.toml or with `ddflow config --local --set dispatch.mode=launch`. Launching also needs `dispatch.enabled`, no kill file and the backend's own start gate (for `spawn`: `spawn.enabled`, its caps and kill file).",
        choices=("propose", "launch"),
        strictest=("propose", "dispatch only advises and never starts a lane"),
        operator_only=True,
    )
    enabled: bool = knob(
        True,
        doc="The kill switch of launching (default true, which launches nothing by itself: `dispatch.mode` still says propose). false refuses every `ddflow dispatch --launch` at once; `ddflow dispatch off` also creates the kill file (`dispatch.kill_file`) for the same effect without a config write. Stops no lane that already runs (`ddflow spawn stop` does).",
    )
    kill_file: str = knob(
        ".ddflow/local/dispatch.off",
        doc="The kill file of dispatch launching, relative to the project: while it exists `ddflow dispatch --launch` starts nothing. `ddflow dispatch off` creates it, `on` removes it.",
        check=_inside,
    )
    backend: str = knob(
        "spawn",
        doc="The lane backend `ddflow dispatch --launch` starts lanes through when the call names none (default `spawn`, the in-process engine); any name registered in `services.lanes.backend.BACKENDS` (tmux, paseo, orca, http, cloud agent) works with no change here. Operator-only, as it decides what runs the lane.",
        check=lambda v: "" if isinstance(v, str) and v else "a backend name",
        operator_only=True,
    )
    launch_max: int = knob(
        3,
        doc="Most lanes one `ddflow dispatch --launch` tick starts (default 3), on top of the free slots (`schedule.max_parallel_tasks`) and the backend's own caps. 0 starts none.",
        check=_whole,
    )
    launch_lock_wait_s: int = knob(
        30,
        doc="Seconds a `ddflow dispatch --launch` tick waits for another tick's per-project launch lock before it is refused (default 30). Plan and start are one step under the lock, so two ticks never plan the same free slot. 0 tries once.",
        check=_whole,
    )
