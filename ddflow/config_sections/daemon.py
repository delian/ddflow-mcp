"""The `[daemon]` declaration knobs; no launcher or resident worker lives here.

`enabled` is only the persisted intent a later DM-policy/DM-lifecycle gate may
inspect. Changing it cannot start, stop, attach to or inspect a process. The
existing scheduler's lazy/on-next-call behavior is in `[scheduler]`, unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_between, knob


@declare("daemon")
@dataclass
class DaemonConfig:
    """Safe declarative defaults for future managed-daemon lifecycle work."""

    enabled: bool = knob(
        False,
        doc="Persist the future explicit daemon-enable intent. Off by default. DM-record writes only record/config events; neither registering a daemon kind nor changing this knob starts a timer, process, resident helper, agent or session. A later DM-policy/DM-lifecycle gate must authorize any actual invocation separately.",
    )
    restart_max: int = knob(
        3,
        doc="Most restarts a future lifecycle policy may allow in `restart_window_s`; the initial start is not counted. Configurable because 3 is a policy default, not an invariant. Zero disables restarts. DM-record does not execute this budget. An integer from 0 to 100.",
        check=int_between(0, 100),
    )
    restart_window_s: int = knob(
        60,
        doc="Seconds of the future rolling window in which `restart_max` applies. The window and restart budget are separate knobs. Changing either changes only daemon declaration settings today, never existing scheduler ticks, clock launch helpers, host units or process lifetime. An integer from 1 to 86400.",
        check=int_between(1, 86_400),
    )
