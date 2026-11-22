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
        doc="How long after a machine restart is seen the single RESTARTED health finding shows, and the per-lane IDLE and ORPHAN_WAIT findings of the lanes that died with it are folded into it. CRASHED is never folded. 0 turns the finding and the folding off.",
        check=int_at_least(0),
    )
    lanes_max: int = knob(
        10,
        doc="Most lanes and most vanished /tmp files the RESTARTED finding names; the rest are counted.",
        check=int_at_least(1),
    )
