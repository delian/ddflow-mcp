"""``[resources]``: the marks of the one host pressure level (ok / busy / overloaded).

The level is the worst of the host figures (cpu, stall, memory, disk, inode, pids and fd) ``ddflow resources`` reads (``core/resources``).
cpu is the one signal with a second owner: its default marks FOLLOW the adaptive-parallelism
governor's ``[schedule.signals.load_per_core]`` ``low`` and ``high`` (times 100), so the agent
hint and the governor never disagree about what "busy" is (D-load-and-parallel-defaults).
Setting a cpu knob here to a number above 0 overrides it for the level alone.
"""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, float_between, knob

_PCT = float_between(0.0, 100.0)
_CPU_PCT = float_between(0.0, 10000.0)  # load can exceed the cores: 250 is a queue 2.5x deep


@declare("resources")
@dataclass
class ResourcesConfig:
    """Where a host figure turns the pressure level to busy and then to overloaded. A figure
    the platform cannot read is unknown and never raises the level."""

    cpu_busy_pct: float = knob(
        0.0,
        doc="cpu (load over effective cores, percent) at which the level is busy. 0 follows the governor: [schedule.signals.load_per_core] low times 100, so there is one source of truth. A number above 0 overrides it for the level only.",
        check=_CPU_PCT,
    )
    cpu_overloaded_pct: float = knob(
        0.0,
        doc="cpu percent at which the level is overloaded. 0 follows [schedule.signals.load_per_core] high times 100; a number above 0 overrides it for the level only.",
        check=_CPU_PCT,
    )
    psi_busy_pct: float = knob(
        10.0,
        doc="Kernel pressure-stall percent (some avg10, for cpu, io and memory alike) at which the level is busy.",
        check=_PCT,
    )
    psi_overloaded_pct: float = knob(
        30.0,
        doc="Kernel pressure-stall percent at which the level is overloaded.",
        check=_PCT,
    )
    mem_available_busy_pct: float = knob(
        25.0,
        doc="Available memory (percent, clamped by a cgroup limit) at or under which the level is busy. Lower is worse for this figure.",
        check=_PCT,
    )
    mem_available_overloaded_pct: float = knob(
        10.0,
        doc="Available memory percent at or under which the level is overloaded.",
        check=_PCT,
    )
    disk_busy_pct: float = knob(
        85.0,
        doc="Used share of the worst of the repo, worktree and temp filesystems at which the level is busy.",
        check=_PCT,
    )
    disk_overloaded_pct: float = knob(
        93.0,
        doc="Used share of the worst filesystem at which the level is overloaded; the hint then says to run ddflow cleanup.",
        check=_PCT,
    )
    inode_busy_pct: float = knob(
        85.0,
        doc="Used-inode share of the worst filesystem at which the level is busy.",
        check=_PCT,
    )
    inode_overloaded_pct: float = knob(
        95.0,
        doc="Used-inode share of the worst filesystem at which the level is overloaded.",
        check=_PCT,
    )
    pids_busy_pct: float = knob(
        80.0,
        doc="Used share of the cgroup process limit (pids.current over pids.max, the tightest level) at which the level is busy; unknown when the limit is unset.",
        check=_PCT,
    )
    pids_overloaded_pct: float = knob(
        95.0,
        doc="Used share of the process limit at which the level is overloaded.",
        check=_PCT,
    )
    fd_busy_pct: float = knob(
        80.0,
        doc="Open file descriptors over the soft limit, in percent, at which the level is busy.",
        check=_PCT,
    )
    fd_overloaded_pct: float = knob(
        95.0,
        doc="Open file descriptor share at which the level is overloaded.",
        check=_PCT,
    )
    surface_line: bool = knob(
        True,
        doc="Carry the one-line host figure (level, cpu, io, memory, disk, inodes) in the brief, status, lanes, next, claim, the ci and unit_tests gate evidence and doctor, so an agent needs no uptime, df or free call. False leaves every surface exactly as it was.",
    )
