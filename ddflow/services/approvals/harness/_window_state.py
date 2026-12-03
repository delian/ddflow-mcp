"""Live item and gate evidence for privileged standing-window choices.
No boolean witness or approval row can replace this source of eligibility.
"""

from __future__ import annotations

from ....config import Config
from ....config_sections.approvals import STANDING_WINDOW_MAX_S
from ....core.model import fold
from ....infra.log import EventLog
from ... import gate_accept as GA
from ...ask import engine as E


def window_hours(cfg: Config) -> float:
    """Configured duration of the generic in-question window, in hours."""
    return cfg.approvals.window_choice_s / 3600


def window_label(ask_id: str, cfg: Config | None = None) -> str:
    """The generic third choice, labelled with the configured opening duration."""
    hours = window_hours(cfg or Config())
    return f"Approve {ask_id} + standing window ({hours:g}h)"


def is_window_label(answer: str, ask_id: str) -> bool:
    """Recognize the bounded window option without tying an old answer to current display settings."""
    prefix = f"Approve {ask_id} + standing window ("
    if not answer.startswith(prefix) or not answer.endswith("h)"):
        return False
    try:
        seconds = float(answer[len(prefix) : -2]) * 3600
    except (TypeError, ValueError):
        return False
    return 0 < seconds <= STANDING_WINDOW_MAX_S


def _item_for_verification(item_id: str, cfg: Config, *, state=E.STATE_UNSET):
    """Get the named item from the caller's verified fold, or resolve it from the live store."""
    if state is None:
        return None
    if state is not E.STATE_UNSET:
        return state.items.get(item_id)
    if cfg.root is None or not item_id:
        return None
    return fold(EventLog(cfg.root, "harness-verifier").read_all(), strict=False).items.get(item_id)


def _eligible_auto_red_partial(item, targets: str, cfg: Config | None = None) -> bool:
    """Require currently accepted automatic baseline-red partials on every target gate."""
    gates = [gate for gate in str(targets).split(",") if gate]
    if item is None or not gates:
        return False
    return all(GA.auto_ids(item, gate, cfg) for gate in gates)
