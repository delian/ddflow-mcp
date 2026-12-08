"""A caller-owned, bounded synchronous FIFO for deferred MCP progress frames."""

from __future__ import annotations

import queue
from typing import Protocol, runtime_checkable

from .ports import port


@port
@runtime_checkable
class ProgressQueue(Protocol):
    """The non-blocking queue seam. The stdlib adapter is `ddflow.adapters.progress_io`."""

    def empty(self) -> bool:
        """Whether no frame is currently queued; this is only an instantaneous observation."""
        ...

    def put(self, frame: object, block: bool = True, timeout: float | None = None) -> None:
        """Enqueue the frame, waiting up to `timeout` at capacity, then raise `queue.Full`."""
        ...

    def get(self, block: bool = True, timeout: float | None = None) -> object:
        """Remove the oldest frame, waiting for one; `queue.Empty` after `timeout`."""
        ...

    def put_nowait(self, frame: object) -> None:
        """Enqueue the identical frame, or raise `queue.Full` at the declared capacity."""
        ...

    def get_nowait(self) -> object:
        """Remove the oldest frame, or raise `queue.Empty` when none is queued."""
        ...


def bounded_progress_queue(maxsize: int) -> ProgressQueue:
    """Return the stdlib FIFO; reject zero, whose stdlib meaning would be unbounded."""
    if maxsize < 1:
        raise ValueError("maxsize must be at least 1: Queue(0) would be unbounded")
    return queue.Queue(maxsize=maxsize)


__all__ = ["ProgressQueue", "bounded_progress_queue"]
