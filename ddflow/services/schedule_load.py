"""The load of the command a schedule tick rides on, for judging that nothing is due.

Reading and folding the log costs seconds on a large one, and most ticks do nothing. A stage asks
`TickEnv.loaded` first; what it writes is decided from the log all the same.

Ports and adapters: a service helper over the event-log port's own shard path; it adds no port.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..core.model import State, strict_refuses
from ..infra.log import EventLog


@dataclass
class Loaded:
    """``state`` and the ``events`` it was folded from. Only read: the command goes on with them."""

    log: EventLog
    state: State
    events: list[Any]
    _written: int = field(init=False)

    def __post_init__(self) -> None:
        self._written = self._shard_size()

    def _shard_size(self) -> int:
        try:
            return self.log.shard.stat().st_size
        except FileNotFoundError:
            return 0

    def usable(self) -> bool:
        """Not when it holds what a decision must not be made from (a damaged line, an event this
        ddflow does not know), nor once this caller wrote: the next stage must see that."""
        return not (
            self.log.skipped_lines
            or strict_refuses(self.state)
            or self._shard_size() != self._written
        )
