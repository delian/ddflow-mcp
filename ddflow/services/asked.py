"""Answers of slow probes (git), asked before the events lock and reused under it.

A door that checks git and then appends asks each question once before it takes the lock,
with a `dict` of its own, and asks the same question again under it. The key holds every
input the answer was computed from that the log can change, so an answer asked for one
input is never used for another: if the item moved in between, the key differs and the
probe runs again (under the lock, which only that lost race pays). What the key leaves out
is git's and the file system's own state, which the events lock never guarded."""

from __future__ import annotations

from collections.abc import Callable, Hashable
from typing import Any, TypeVar

T = TypeVar("T")

#: One door call's answers: key -> what the probe said.
Asked = dict[Hashable, Any]


def ask(asked: Asked, key: Hashable, probe: Callable[[], T]) -> T:
    """``probe()``, once per ``key`` in ``asked``."""
    if key not in asked:
        asked[key] = probe()
    return asked[key]
