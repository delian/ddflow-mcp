"""Which store keeps the commands that ddflow refused (`adapters.refusal_store`): asked in this one
place, by those who note a refusal (`api.refusal_notes`) and by the closing report
(`services.report_closing`).

Ports and adapters: the port `RefusalStore` with its default adapter, a file of this machine. Whatever
goes into the event log (the kept final report) names only how many there are."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..adapters.refusal_store import FAILED, REFUSED, LocalRefusals, Refusal, RefusalStore

__all__ = ["FAILED", "REFUSED", "Refusal", "RefusalStore", "store"]


def store(repo: Path, cfg: Any) -> RefusalStore:
    """The store of ``repo``: the one line to change for another place."""
    del cfg
    return LocalRefusals(repo)
