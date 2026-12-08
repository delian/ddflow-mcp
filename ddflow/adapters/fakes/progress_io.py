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

    def put_nowait(self, item: object) -> None:
        super().put_nowait(item)
        self.put_records.append(item)

    def get_nowait(self) -> object:
        item = super().get_nowait()
        self.get_records.append(item)
        return item


__all__ = ["FakeProgressQueue"]
