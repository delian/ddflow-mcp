"""The `[restart]` section: the RESTARTED health finding (RS-restart-finding).

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob


@declare("restart")
@dataclass
class RestartConfig:
    window_s: int = knob(
        3600,
        doc="How long after a machine restart is seen the per-lane IDLE and ORPHAN_WAIT findings of the lanes that died with it are folded into the single RESTARTED health finding. The finding itself shows for that long and then for as long as a lane that died with the restart still holds a lease. CRASHED is never folded. 0 turns the finding and the folding off.",
        check=int_at_least(0),
    )
    lanes_max: int = knob(
        10,
        doc="Most lanes and most vanished /tmp files the RESTARTED finding names; the rest are counted.",
        check=int_at_least(1),
    )
    settle_lanes: bool = knob(
        True,
        doc="Whether the periodic health pass (`ddflow health --run`) records a machine restart as a `host.restarted` event and ends every lane the registry still shows running that started before the boot: its `lane.ended` is class `transient`, its lease is released so the item is ready again and a lane can resume under the same identity, and the claim is not counted as a failure. Nothing is signalled. Off leaves the restart a local file and the lanes 'stopped (reason unknown)' until their leases expire.",
        check=lambda v: "" if isinstance(v, bool) else "must be true or false",
    )
