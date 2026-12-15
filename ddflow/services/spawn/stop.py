"""``ddflow spawn stop <lane>``: the refusals, judged before anything is signalled.

Pure: the caller (``ddflow.api.spawn_run.stop``) reads the registry entry and whether its supervisor
is the SAME process still running, and hands both in. The one target a stop may signal is the
supervisor pid the registry says ddflow itself started, proven by its kernel start time; nothing
is found by a name or a pattern, and no other process is ever a target. The supervisor then does
the contract's stop: the interrupt first, then a stop after ``[lanes].stop_grace_s``.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..lanes import registry as REG


@dataclass(frozen=True)
class Verdict:
    """``pid`` is the supervisor to signal when ``code`` is empty; else why not, and the next call.
    ``queued``: no pid exists yet (the supervisor is starting): leave a marker it reads at start."""

    code: str = ""
    reason: str = ""
    next: str = ""
    pid: int = 0
    queued: bool = False
    settle: bool = False  #: nothing is alive: settle the lane's end from its stream, signal nothing

    @property
    def ok(self) -> bool:
        return not self.code


def judge(
    lane: str,
    entry: REG.Entry | None,
    *,
    supervisor_alive: bool,
    known: str = "",
    starting: bool = False,
    agent_alive: bool = True,
    launcher_alive: bool = False,
) -> Verdict:
    """May ``lane`` be stopped, and which pid carries the signal. ``starting``: the lane is still
    inside its start grace (``registry.live``), so a missing pid means "not yet", not "never".
    ``launcher_alive``: the job that was to run its supervisor still runs, however long it takes."""
    if entry is None:
        return Verdict(
            "unknown_lane",
            f"no spawned lane {lane!r} (known: {known or 'none'})",
            "ddflow lanes",
        )
    if entry.state not in REG.LIVE_STATES:
        return Verdict(
            "ended",
            f"lane {lane} already ended ({entry.state}): there is nothing to stop",
            f"ddflow spawn status {lane}",
        )
    if not entry.supervisor_pid:
        if starting or launcher_alive:  # the supervisor reads the marker as it starts
            return Verdict(queued=True)
        if entry.state == REG.STARTING and not entry.lane_pid:  # it never ran: end it (Bd32f14f505)
            return Verdict(settle=True)
        return Verdict(
            "not_started",
            f"lane {lane} never recorded a supervisor: its start failed",
            f"ddflow spawn status {lane}",
        )
    if not entry.supervisor_start:
        return Verdict(
            "no_identity",
            f"lane {lane} has no recorded start time for its supervisor pid {entry.supervisor_pid}: "
            "ddflow cannot prove that pid is still its own process, so it signals nothing",
            f"ddflow spawn status {lane}",
        )
    if not supervisor_alive and not agent_alive:  # both dead: nobody will ever write the end
        return Verdict(settle=True)
    if not supervisor_alive:
        return Verdict(
            "gone",
            f"lane {lane}: its supervisor (pid {entry.supervisor_pid}) is no longer the process "
            "ddflow started; nothing it owns is signalled",
            f"ddflow lanes brief {lane}",
        )
    return Verdict(pid=entry.supervisor_pid)
