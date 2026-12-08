"""The recording `ProgressQueue` fake: stdlib bounded FIFO semantics, without drift."""

from __future__ import annotations

import queue

from . import fake


@fake
class FakeProgressQueue(queue.Queue):
    """Record successful operations while inheriting capacity, FIFO and exception behavior."""

    def __init__(self, maxsize: int = 1) -> None:
        if maxsize < 1:
            raise ValueError("maxsize must be at least 1: Queue(0) would be unbounded")
        super().__init__(maxsize=maxsize)
        self.put_records: list[object] = []
        self.get_records: list[object] = []

    def put(self, item: object, block: bool = True, timeout: float | None = None) -> None:
        # stdlib put_nowait delegates here, so one override records every successful put
        super().put(item, block, timeout)
        self.put_records.append(item)

    def get(self, block: bool = True, timeout: float | None = None) -> object:
        item = super().get(block, timeout)
        self.get_records.append(item)
        return item


__all__ = ["FakeProgressQueue"]
