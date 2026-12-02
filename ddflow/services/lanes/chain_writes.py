"""Write each terminal operation together with its derived lane-chain audit."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from typing import Any, Protocol

from ...core.events import Event
from .chain_records import ChainLedger

EventRow = tuple[str, str, dict[str, Any]]


class TerminalLog(Protocol):
    """The existing log operations needed to decide and append under one lock."""

    def append(self, kind: str, subject: str, data: dict[str, Any]) -> Event: ...

    def read_all(self) -> list[Event]: ...

    def append_many(self, rows: Iterable[EventRow]) -> list[Event]: ...

    def decide_then_append(
        self, decide: Callable[[], list[EventRow]]
    ) -> AbstractContextManager[list[EventRow]]: ...


def record_terminal(
    log: TerminalLog, kind: str, item: str, payload: dict[str, Any], *, chain_ledger: bool
) -> None:
    record_terminals(log, [(kind, item, payload)], chain_ledger=chain_ledger)


def record_terminals(
    log: TerminalLog, terminals: Iterable[EventRow], *, chain_ledger: bool
) -> None:
    rows = list(terminals)
    if not rows:
        return
    if not chain_ledger:
        for row in rows:
            log.append(*row)
        return

    def progress() -> list[EventRow]:
        ledger = ChainLedger.from_events(log.read_all())
        records = []
        for row in rows:
            records.append(row)
            records.extend(ledger.terminal(row[0], row[1]))
        return records

    with log.decide_then_append(progress) as records:
        log.append_many(records)
