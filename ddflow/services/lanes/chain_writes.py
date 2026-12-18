"""Write each terminal operation together with its derived lane-chain audit."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from typing import Any, Protocol

from ...core.events import Event
from ..logview import log_view_of, view_events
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


def prepare_terminal_ledger(
    log: TerminalLog, *, enabled: bool, events: Iterable[Event] | None = None
) -> ChainLedger | None:
    """Fold from the caller's optimistic snapshot before it takes the append lock."""
    if not enabled:
        return None
    return ChainLedger.from_events(view_events(log) if events is None else events)


def _audited_rows(ledger: ChainLedger, rows: Iterable[EventRow]) -> list[EventRow]:
    records = []
    for kind, item, data in rows:
        records.append((kind, item, data))
        records.extend(ledger.terminal(kind, item))
    return records


def append_prepared_terminals(
    log: TerminalLog, rows: Iterable[EventRow], ledger: ChainLedger | None
) -> None:
    """Append inside the existing lock after its caller verified the prepared snapshot."""
    if ledger is None:
        for row in rows:
            log.append(*row)
    elif records := _audited_rows(ledger, rows):
        log.append_many(records)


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
        append_prepared_terminals(log, rows, None)
        return

    def progress() -> list[EventRow]:
        return _audited_rows(ChainLedger.from_events(view_events(log)), rows)

    with log_view_of(log), log.decide_then_append(progress) as records:
        log.append_many(records)
