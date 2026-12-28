"""Where the low-level writers of agent settings say what they write, for whoever listens.

`agent_settings_record.ddflow_writes` listens while a ddflow command installs something; anywhere
else a write says it to nobody (a lane's private home, a test). Kept apart so that the writers do
not depend on the record, which reads the descriptors they serve.

Ports and adapters: none; it holds one context variable."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from pathlib import Path

Listener = Callable[[Path, str], AbstractContextManager[None]]
_NOW: ContextVar[Listener | None] = ContextVar("agent_settings_listener", default=None)


@contextmanager
def recording(path: Path, text: str) -> Iterator[None]:
    """Around one write of ``text`` to ``path``."""
    if (listener := _NOW.get()) is None:
        yield
        return
    with listener(Path(path), text):
        yield


@contextmanager
def heard_by(listener: Listener) -> Iterator[None]:
    token = _NOW.set(listener)
    try:
        yield
    finally:
        _NOW.reset(token)
