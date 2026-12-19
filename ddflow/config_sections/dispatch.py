"""The `[dispatch]` section: the hook hint that tells a master session what to start.

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath

from ..core.dispatch_action import VERBS
from ._docs import declare, knob

_MAX_TICK_ATTEMPTS = 8
_LAST_SHORT_IDLE_DELAY_S = 269
_FIRST_LONG_IDLE_DELAY_S = 3600
_MAX_IDLE_DELAY_S = 86400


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


def _idle_delay(v: object) -> str:
    ok = (
        isinstance(v, int)
        and not isinstance(v, bool)
        and (
            1 <= v <= _LAST_SHORT_IDLE_DELAY_S or _FIRST_LONG_IDLE_DELAY_S <= v <= _MAX_IDLE_DELAY_S
        )
    )
    return (
        ""
        if ok
        else f"an integer from 1 through {_LAST_SHORT_IDLE_DELAY_S} or "
        f"{_FIRST_LONG_IDLE_DELAY_S} through {_MAX_IDLE_DELAY_S}"
    )


def _action_modes(v: object) -> str:
    ok = isinstance(v, dict) and all(
        isinstance(k, str)
        and k in VERBS
        and isinstance(mode, str)
        and mode in {"ask", "auto", "off"}
        for k, mode in v.items()
    )
    return "" if ok else f"a table of dispatch verb ({', '.join(VERBS)}) = ask, auto or off"


def _tick_attempts(v: object) -> str:
    ok = isinstance(v, int) and not isinstance(v, bool) and 1 <= v <= _MAX_TICK_ATTEMPTS
    return "" if ok else "an integer from 1 through 8"


_MIN_DERIVED_MARKER_BYTES = 4096
_MAX_DERIVED_MARKER_BYTES = 16777216


def _derived_marker_bytes(v: object) -> str:
    ok = (
        isinstance(v, int)
        and not isinstance(v, bool)
        and _MIN_DERIVED_MARKER_BYTES <= v <= _MAX_DERIVED_MARKER_BYTES
    )
    return "" if ok else "an integer from 4096 through 16777216 bytes"


@declare("dispatch")
@dataclass
class DispatchConfig:
    """`ddflow dispatch` and the hint its hook rung gives the master session."""

    enabled: bool = knob(
        True,
        doc="Whether dispatch advice and launching are enabled (default true, which launches nothing by itself: `dispatch.mode` still says propose). False drains new refill/recovery/resume advice and refuses every `ddflow dispatch --launch`, without cancelling running work. The independent `.ddflow/local/dispatch.stop` file refuses the action stream; `ddflow dispatch off` creates the separate `dispatch.kill_file` launch kill switch without a config write. Neither kill file is removed automatically by advice, and stopping an already-running lane remains the lane backend's operation.",
    )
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
    verify_window_s: int = knob(
        3600,
        doc="Age of completed work eligible for a dispatch verify action (default 3600, one hour). 0 disables the producer, not `ddflow verify` itself. Only scope-matching item.completed events in this window are bound and re-derived through the existing verifier; their FAILED, unavailable and cannot-tell results are never treated as passes. 0 event age defaults to a fresh window, with separately bounded candidate scans.",
        check=_whole,
    )
    verify_scan_limit: int = knob(
        32,
        doc="Most distinct completed candidates VERIFY.check inspects per dispatch pass (default 32). A non-completing probe does not consume a completed verify action, whose count remains bounded separately by actions_max. 0 disables candidate probing, not `ddflow verify` itself. Keep sufficient headroom for stale completions ahead of a valid windowed completion, and raise it only when a larger backlog intentionally needs scanning.",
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
    tick_attempts: int = knob(
        2,
        doc="Bounded optimistic and guarded attempts for one tick lease audit (default 2, allowed 1-8). This limits reservation/marker recovery and writer-lock overhead independently of resume_per_lane_h, whose per-lane resume budget is unchanged.",
        check=_tick_attempts,
    )
    derived_marker_max_bytes: int = knob(
        1048576,
        doc="Maximum serialized bytes in a derived pause or done marker (default 1048576, allowed 4096-16777216). Small pending reservations keep their independent 4096-byte cap. Marker reads are capped and incremental writes fail before exceeding this budget; authoritative event-log history is never truncated. Rebuild or return a bounded cold-proof failure instead of accepting an oversized checkpoint.",
        check=_derived_marker_bytes,
    )
    launches_per_h: int = knob(
        4,
        doc="Most fresh refill claims per rolling hour (default 4, D-autodrive-answers), including a new refill after deliberate release. A paused or interrupted item's recovery uses resume_per_lane_h. Configurable by file, CLI or MCP. The allowance governs mechanical advice.",
        check=_whole,
    )
    next_check_s: int = knob(
        240,
        doc="Seconds after which the control session should re-read an idle dispatch stream (default 240, allowed 1-269 or 3600-86400). A short delay reuses the prompt cache, while a long delay avoids frequent cold reads. A wait action suggests this delay, and an unchanged --since fingerprint remains a cheap no-op.",
        check=_idle_delay,
    )
    send_max_chars: int = knob(
        4000,
        doc="Maximum characters, including the provenance fence, in one refill action's bounded send text (default 4000). The text is truncated inside the closing fence, never allowed to escape as agent-authored instructions.",
        check=_whole,
    )
    act: dict[str, str] = knob(
        factory=lambda: {
            "recover": "auto",
            "complete": "auto",
            "resume": "auto",
            "verify": "auto",
            "approve-relay": "ask",
            "refill": "auto",
            "park": "ask",
            "wait": "auto",
            "stop": "ask",
        },
        doc="Control-session permission per dispatch verb: auto may be performed inside the action and per-lane caps, ask is relayed to the operator, and off is omitted. Mechanical recover/complete/verify/refill/resume/wait default auto; approval relay, park and stop default ask (D-autodrive-answers). No provider, model or native resume method is implied.",
        check=_action_modes,
    )
    mode: str = knob(
        "propose",
        doc="What `ddflow dispatch` does with the plan: 'propose' (default) only advises, 'launch' lets `ddflow dispatch --launch` (a tick run by a control session, cron or a scheduler job) START the planned lanes through the lane backend `dispatch.backend`, from operator-approved launch templates only. Operator-only: a committed project file cannot turn launching on; set it in .ddflow/local/config.toml or with `ddflow config --local --set dispatch.mode=launch`. Launching also needs `dispatch.enabled`, no kill file and the backend's own start gate (for `spawn`: `spawn.enabled`, its caps and kill file).",
        choices=("propose", "launch"),
        strictest=("propose", "dispatch only advises and never starts a lane"),
        operator_only=True,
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
