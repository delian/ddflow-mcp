"""The `[lane_owner]` section: which control session owns each lane (RS-owner-epoch).

Re-exported from `ddflow.config`, which assembles `Config` from every section."""

from __future__ import annotations

from dataclasses import dataclass

from ._docs import declare, int_at_least, knob


def _bool(v: object) -> str:
    return "" if isinstance(v, bool) else "must be true or false"


@declare("lane_owner")
@dataclass
class LaneOwnerConfig:
    """The named control-agent owner of a lane, its epoch and the adoption of an orphan."""

    record_on_claim: bool = knob(
        True,
        doc="Whether `ddflow claim` records the control session that makes the claim as the lane's owner (a `lane.owned` event: session id, boot id, pid and process start time, epoch). A new owner instance claiming the same lane takes the next epoch. Off records nothing at a claim: `ddflow lanes owners` then lists the lane as unowned and only `ddflow lanes adopt` writes owners.",
        check=_bool,
    )
    ttl_s: int = knob(
        5400,
        doc="Seconds without any sign of life (the owner record, or a renewal of one of the lane's leases) after which an owner that cannot be checked (recorded on another host or in another pid namespace) is listed as an orphan by `ddflow lanes owners`. An owner on this host is decided by its boot id, pid and start time at once, never by waiting for this. 0 never ages an undecidable owner into an orphan.",
        check=int_at_least(0),
    )
    fence: str = knob(
        "refuse",
        doc="What a write by a stale owner does after its lane was adopted (`ddflow lanes adopt`): 'refuse' (default) refuses the lane's heartbeat and claim with the new owner and epoch named; 'off' does not check. Only a control session that owned the lane at an older epoch is ever fenced, never a stranger.",
        choices=("refuse", "off"),
        strictest=("refuse", "a paused old owner cannot act after a takeover"),
    )
    sessions_dir: str = knob(
        "",
        doc="Directory where the harness keeps one `<pid>.json` per live control session (`sessionId`, `procStart`). Empty (the default) uses the one each harness descriptor declares (`[env] sessions_dir`). ddflow reads it, nearest ancestor first, to name the control session a command runs under; without a file the process id and session id variables the descriptor names are used. A command under no known session records no owner.",
    )
