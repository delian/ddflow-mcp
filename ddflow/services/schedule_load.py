"""The load of the command a schedule tick rides on, for judging that nothing is due.

Reading and folding the log costs seconds on a large one, and most ticks do nothing. A stage asks
`TickEnv.loaded` first; what it writes is decided from the log all the same.

Ports and adapters: a service helper over the event-log port's own shard path; it adds no port.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from ..core.model import State, strict_refuses
from ..infra.log import EventLog, _last_line


@dataclass
class Loaded:
    """``state`` and the ``events`` it was folded from. Only read: the command goes on with them."""

    log: EventLog
    state: State
    events: list[Any]
    #: The size of this caller's shard; None: the load is not all the caller wrote.
    _written: int | None = field(init=False)

    def __post_init__(self) -> None:
        size = self._shard_size()  # before the line: what comes in between makes a difference
        self._written = size if self._holds_the_last_line(size) else None

    def _holds_the_last_line(self, size: int | None) -> bool:
        """Did this caller write nothing between its load and now (session start does)?"""
        if size is None:
            return False
        if not size:  # nothing written yet, or a shard that was there and is not
            return not any(e.agent == self.log.agent_id for e in self.events)
        try:
            last = json.loads(_last_line(self.log.shard))["id"]
        except (OSError, ValueError, KeyError, TypeError):
            return False
        return any(e.id == last for e in reversed(self.events))

    def _shard_size(self) -> int | None:
        try:
            return self.log.shard.stat().st_size
        except FileNotFoundError:
            return 0
        except OSError:
            return None

    def usable(self) -> bool:
        """Not when it holds what a decision must not be made from (a damaged line, an event this
        ddflow does not know), nor once this caller wrote: the next stage must see that."""
        return not (
            self.log.skipped_lines
            or strict_refuses(self.state)
            or self._written is None
            or self._shard_size() != self._written
        )
