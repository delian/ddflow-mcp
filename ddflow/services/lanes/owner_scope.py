"""Whose dead lanes the automatic recovery may take (AR-owner-scope, D-auto-recovery-details).

A lapsed lease is taken by nobody's say-so but the owner record's (`lane.owned`, see `owner`):
the recorded process must be provably dead -- this host and pid namespace, a changed boot id or
a gone process -- and the record must name the coding agent that owned the lane. Under
``[recover].owners = "own"`` (the default) that agent must be this one, on this clone; under
``"any"`` any agent's. Everything else is only proposed. No side effects.

`owner` imports this module to record the agent, so it takes the record as an argument.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ...core import provenance as PV
from ...infra import procowner as PO
from .. import agentdetect as AD

if TYPE_CHECKING:  # `owner` imports this module
    from ...config import Config
    from ...core.model import Lease
    from .owner import Owned


@dataclass(frozen=True)
class Me:
    """Who is recovering: the coding agent ('' when unknown), the clone, and the process the
    other owners are judged from."""

    harness: str
    clone: str
    here: PO.Instance


def harness_of(here: PO.Instance | None, environ: Mapping[str, str]) -> str:
    """The coding agent (a harness descriptor id) that the control session ``here`` is, or ""
    when it cannot be told: its own process name first, then the harness's variables."""
    if here is None:
        return ""
    found = AD.resolve(processes=AD.ancestry_names(here.pid, 1))
    if not found.known:
        found = AD.resolve(environ=environ)
    return found.id if found.known else ""


def me(log: Any, harness: str) -> Me:
    return Me(harness, log.clone_id(create=False), PO.probe())


def refusal(rec: Owned | None, lease: Lease, cfg: Config, mine: Me) -> str:
    """Why the lapsed ``lease`` of the lane whose latest owner record is ``rec`` is only
    proposed, or "" when the automatic pass may recover it."""
    if rec is None:
        return "no owner on record, so no proof that it is dead"
    if rec.at < lease.acquired_at:
        return "the owner record is older than the claim: it names a past owner"
    if rec.launch_parent:
        return "only launch parent evidence of the owner, which proves no death"
    if not rec.harness:
        return "no harness on record for its owner"
    state, why = PO.verdict(rec.instance, mine.here)
    if state != "dead":
        return f"its owner is not proven dead: {why}"
    if cfg.recover.owners == "any":
        return ""
    if rec.harness != mine.harness:
        return (
            f"owned by {PV.clean(rec.harness)}, not by this agent "
            f"({PV.clean(mine.harness) or 'unknown'}); [recover].owners = any takes it"
        )
    if not rec.clone or rec.clone != mine.clone:
        return "claimed from another clone, or from one not on record"
    return ""
