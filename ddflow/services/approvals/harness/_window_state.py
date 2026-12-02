"""Live item and gate evidence for privileged standing-window choices.
No boolean witness or approval row can replace this source of eligibility.
"""
from __future__ import annotations

from ....config import Config
from ....core.model import fold
from ....infra.log import EventLog
from ... import gate_accept as GA


def _item_for_verification(item_id: str, cfg: Config):
    """Read the named item from its event store, never from a witness-looking property."""
    if cfg.root is None or not item_id:
        return None
    return fold(EventLog(cfg.root, "harness-verifier").read_all(), strict=False).items.get(item_id)


def _eligible_auto_red_partial(item, targets: str, cfg: Config | None = None) -> bool:
    """Require currently accepted automatic baseline-red partials on every target gate."""
    gates = [gate for gate in str(targets).split(",") if gate]
    if item is None or not gates:
        return False
    return all(GA.auto_ids(item, gate, cfg) for gate in gates)
