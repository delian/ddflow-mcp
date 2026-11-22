"""The `[recovery]` section: what a new control session does about lanes it can resume (RS-session-start-resume).

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob


@declare("recovery")
@dataclass
class RecoveryConfig:
    """RESUME LANES: the lanes a restart left without a control session, shown at session start."""

    session_start: str = knob(
        "propose",
        doc="What a new control session does about lanes it could resume (their owner session is dead, the machine restarted, a lease is about to lapse, or finished work waits to be merged): 'propose' (default) prints a RESUME LANES section in `ddflow brief`, the SessionStart hook and `ddflow status`, and the managed instruction block tells the agent to ask the operator once (resume all, pick, or leave) and then run the printed rows; 'auto' also adopts each takeable lane (`ddflow lanes adopt`: a fenced compare-and-swap, nothing is signalled) within `dispatch.resume_per_lane_h` and `dispatch.actions_max`, records a `lane.resume` event for every row and prints the launch text; merges, approvals and anything outward still ask, and a lane whose owner is alive in another control session is never taken; 'off' prints nothing.",
        choices=("propose", "auto", "off"),
        strictest=("propose", "a new session asks before it resumes anything"),
    )
    max_rows: int = knob(
        6,
        doc="Most lanes the RESUME LANES section lists (default 6); the rest are counted with the command that lists them all (`ddflow lanes resume`). A row is two or three short lines, so the section stays small at session start.",
        check=int_at_least(1),
    )
    directive_chars: int = knob(
        160,
        doc="Longest excerpt of a lane's recorded or transcript directive shown in a RESUME LANES row (default 160 characters); the whole directive is `ddflow lanes brief <lane>` and `ddflow handoff` RESUME.",
        check=int_at_least(0),
    )
    ask_lanes: int = knob(
        3,
        doc="When the machine restarted and MORE than this many lanes are affected, `auto` asks the operator once instead of adopting them unattended (default 3). 0 asks after every restart; a very large number never asks.",
        check=int_at_least(0),
    )
    window_s: int = knob(
        3600,
        doc="Seconds (default 3600, one hour) a resume decision is remembered: an identical `lane.resume` event inside it is not written again, `dispatch.resume_per_lane_h` counts a lane's resumes inside it, and a lane `auto` adopted stays in RESUME LANES for that long until its lease shows a sign of life.",
        check=int_at_least(1),
    )
