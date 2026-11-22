"""The `[health]` section: its dataclass, the values it accepts and its knob docs.

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob


@declare("health")
@dataclass
class HealthConfig:
    """The watchdog: idle, stalled, unresponsive, locked, crashed and runaway lanes, found and corrected."""

    mode: str = knob(
        "propose",
        doc="What the watchdog does about a lane it finds unhealthy: 'off' inspects nothing in the periodic pass; 'propose' (default) reports each finding with the exact command that corrects it; 'apply' also performs the corrections that lose nothing -- it nudges an idle lane, asks a stalled lane to stop and, once that request has gone unanswered for reply_s, PARKS the holder (a logged park record: worktree, branch and the lane it waits for) and only then breaks its lease for the agent waiting (the same logged break as `claim --break`, the holder's branch and worktree kept), adds the auto-order `needs` edges that end a lease deadlock (this mode decides for the pass, whatever [schedule].auto_order says), and records a crashed lane's lease as expired so `ddflow recover` and any claim can pick its work up. It never kills a process and never deletes a worktree, a branch or a commit. This is the default for every finding kind; mode_idle, mode_stalled, mode_unresponsive, mode_locked, mode_crashed and mode_runaway override it for one kind.",
        choices=("off", "propose", "apply"),
        strictest=("propose", "a finding is reported, never acted on, by a typo"),
    )
    stall_s: int = knob(
        3600,
        doc="A lane whose lease is current but which has shown no progress (an event on its item other than lease bookkeeping, a commit, a test job in flight, or the newest change in its worktree) for this many seconds is STALLED. Only the NEWEST change counts: a file written once, long ago, is not progress now. 0 turns the stalled check off. A heartbeat is not progress.",
        check=int_at_least(0),
    )
    runaway_s: int = knob(
        14400,
        doc="A job started for an item whose process is still running after this many seconds is a RUNAWAY. It is only reported: the watchdog never signals a process. 0 turns the check off.",
        check=int_at_least(0),
    )
    interval_s: int = knob(
        900,
        doc="How often the periodic watchdog pass falls due, in seconds: `ddflow cadence` lists 'health_watch' as due when `ddflow health --run` has not been recorded within this long, and `--run` is the pass a scheduler, loop or hook invokes. 0 never falls due.",
        check=int_at_least(0),
    )
    shown: int = knob(
        10,
        doc="How many findings `doctor` and `status` print in full; the rest are counted. 0 prints none.",
        check=int_at_least(0),
    )
    idle_s: int = knob(
        900,
        doc="A lane whose lease keeps being renewed but which has shown no progress for this many seconds is IDLE (earlier than STALLED, which is stall_s): the correction is a nudge, nothing is taken. 0 turns the check off.",
        check=int_at_least(0),
    )
    check_budget_s: int = knob(
        60,
        doc="`ddflow doctor` times its potentially-expensive checks (the log read, the repairs context, planning and the progress sweep) and reports any single one that takes longer than this many seconds, so a slow check is visible and diagnosed instead of the whole run silently waiting (FOC-doctor-slow). The per-check timings are recorded on the outcome either way. 0 turns the report off.",
        check=int_at_least(0),
    )
    reply_s: int = knob(
        600,
        doc="How long a nudge or stop request to a lane may go unanswered (no progress, no release) before the lane is UNRESPONSIVE, which is what lets the watchdog park it and break its lease. 0 turns the check off and the park-and-break follows the stop request at once.",
        check=int_at_least(0),
    )
    crash_s: int = knob(
        300,
        doc="A lane whose holder's process is gone (the harness that declared its identity has exited; `ddflow_identify` records it) and whose lease has not been renewed for this many seconds is CRASHED, minutes before the lease TTL lapses. Only a holder that declared its identity can be seen to die; others fall back to the lease TTL. 0 turns the check off.",
        check=int_at_least(0),
    )
    orphan_s: int = knob(
        300,
        doc="A lane that has shown no progress for this many seconds while its newest live-run registry entry (a gate, review, ci or pins run) is already finished -- the outcome recorded -- or whose process is gone with no recorded outcome, is ORPHAN_WAIT: it is 'waiting on nothing' and the finding names the log and the command to rerun. 0 turns the check off.",
        check=int_at_least(0),
    )
    mode_idle: str = knob(
        "inherit",
        doc="The mode for an idle lane (nudge): 'inherit' (default) takes [health].mode; otherwise 'off', 'propose' or 'apply' as for mode, for this finding kind alone.",
        choices=("inherit", "off", "propose", "apply"),
        strictest=("propose", "a finding is reported, never acted on, by a typo"),
    )
    mode_stalled: str = knob(
        "apply",
        doc="The mode for a stalled lane (stop request): 'apply' (default) acts as mode's 'apply' — it asks a stalled lane a waiter needs to stop and, once that request has gone unanswered for reply_s, parks the holder and breaks its lease (worktree, branch and commits kept), so the lease is auto-expired and the work becomes recoverable; 'inherit' takes [health].mode; otherwise 'off', 'propose' or 'apply' as for mode, for this finding kind alone.",
        choices=("inherit", "off", "propose", "apply"),
        strictest=("propose", "a finding is reported, never acted on, by a typo"),
    )
    mode_unresponsive: str = knob(
        "inherit",
        doc="The mode for an unresponsive lane (park, then break): 'inherit' (default) takes [health].mode; otherwise 'off', 'propose' or 'apply' as for mode, for this finding kind alone.",
        choices=("inherit", "off", "propose", "apply"),
        strictest=("propose", "a finding is reported, never acted on, by a typo"),
    )
    mode_locked: str = knob(
        "inherit",
        doc="The mode for a lease deadlock (the auto-order edges): 'inherit' (default) takes [health].mode; otherwise 'off', 'propose' or 'apply' as for mode, for this finding kind alone.",
        choices=("inherit", "off", "propose", "apply"),
        strictest=("propose", "a finding is reported, never acted on, by a typo"),
    )
    mode_crashed: str = knob(
        "apply",
        doc="The mode for a crashed lane (record its lease expired): 'apply' (default) acts as mode's 'apply' — it records the dead holder's lease as expired (the worktree, branch and commits kept), so `ddflow recover` and any claim can pick the work up; 'inherit' takes [health].mode; otherwise 'off', 'propose' or 'apply' as for mode, for this finding kind alone.",
        choices=("inherit", "off", "propose", "apply"),
        strictest=("propose", "a finding is reported, never acted on, by a typo"),
    )
    mode_runaway: str = knob(
        "inherit",
        doc="The mode for a runaway job (report only): 'inherit' (default) takes [health].mode; otherwise 'off', 'propose' or 'apply' as for mode, for this finding kind alone.",
        choices=("inherit", "off", "propose", "apply"),
        strictest=("propose", "a finding is reported, never acted on, by a typo"),
    )
    mode_orphan_wait: str = knob(
        "inherit",
        doc="The mode for a lane waiting on nothing (a run that ended or died with no outcome): 'inherit' (default) takes [health].mode; otherwise 'off', 'propose' or 'apply' as for mode, for this finding kind alone.",
        choices=("inherit", "off", "propose", "apply"),
        strictest=("propose", "a finding is reported, never acted on, by a typo"),
    )
    host_checks: bool = knob(
        True,
        doc="Whether `ddflow doctor` reads the hosting arrangement and notes what would not survive a restart (RS-host-selfheal): lingering of the user, the systemd user manager's state, the restart policy, start limit and KillMode of the units named by host_units, a pending reboot (`/var/run/reboot-required`) and a boot id that changed since ddflow last looked. Each note carries an owner, the next call and a dedupe key. Read-only: ddflow never edits a unit, enables linger or reboots. Skipped silently where systemd is absent. False turns every host check off.",
    )
    host_units: list[str] = knob(
        factory=lambda: ["claude-rc@*.service"],
        doc="Glob patterns of the systemd USER units that host this project's agents (default the Claude Code remote-control template `claude-rc@*.service`). `ddflow doctor` checks linger, the user manager and these units' restart policy, start limit and KillMode only on a host where at least one such unit is loaded; an empty list leaves those checks off (a pending reboot and a changed boot id are still noted).",
    )
