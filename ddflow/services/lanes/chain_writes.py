"""Keep task completion and any resulting lane-chain audit in one event write."""

from __future__ import annotations

from typing import Any

from ...infra.log import EventLog
from .chain_records import ChainLedger


def record_completion(
    log: EventLog, item: str, payload: dict[str, Any], *, chain_ledger: bool
) -> None:
    completion = ("item.completed", item, payload)
    if not chain_ledger:
        log.append(*completion)
        return

    def progress() -> list[tuple[str, str, dict[str, Any]]]:
        return ChainLedger.from_events(log.read_all()).complete(item)

    with log.decide_then_append(progress) as followups:
        log.append_many([completion, *followups])
