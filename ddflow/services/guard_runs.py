"""Running several guards over one tool call, so that no guard's failure drops another's refusal.

A pre-tool hook answers a call nobody refused, and one it could not check, by letting it run. An
error raised beside a refusal must therefore never reach that answer
(B-pretool-refusal-lost-when-identity-raises): the caller's name, the log and the audit note may
all fail, and what a guard decided stands.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from types import TracebackType
from typing import TypeVar

T = TypeVar("T")

_UNCHECKED: ContextVar[list[str] | None] = ContextVar("ddflow_guard_unchecked", default=None)


@contextmanager
def noting() -> Iterator[list[str]]:
    """Collect what the guards run inside say they could not check (`unchecked`)."""
    said: list[str] = []
    token = _UNCHECKED.set(said)
    try:
        yield said
    finally:
        _UNCHECKED.reset(token)


def unchecked(what: str) -> None:
    """A guard that lets a call through without having judged it says so, once each."""
    said = _UNCHECKED.get()
    note = f"ddflow: not checked: {what}. The call is allowed."
    if said is not None and note not in said:
        said.append(note)


class Attempt:
    """A block whose ordinary error is kept in ``error`` instead of raised; an interrupt or an
    exit still leaves it."""

    def __init__(self) -> None:
        self.error: Exception | None = None

    def __enter__(self) -> Attempt:
        return self

    def __exit__(
        self,
        _kind: type[BaseException] | None,
        error: BaseException | None,
        _tb: TracebackType | None,
    ) -> bool:
        if not isinstance(error, Exception):
            return False
        self.error = error
        return True


def first_refusal(guards: Iterable[Callable[[], T | None]]) -> T | None:
    """The first refusal (anything but None) a guard answers. A guard that raises leaves the rest
    to be asked; only when none refuses is the first error raised, for the caller to answer as it
    answers any check that could not run."""
    failed: Exception | None = None
    for guard in guards:
        refusal: T | None = None
        with Attempt() as tried:
            refusal = guard()
        if refusal is not None:
            return refusal
        failed = failed or tried.error
    if failed is not None:
        raise failed
    return None
