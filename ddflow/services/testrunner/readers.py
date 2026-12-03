"""The failing-test readers of the runners that are not pytest, over one output.

The built-in readers (`formats.READERS`) each anchor on their own marker lines; the
`[test_runner].failure_regex` reader is set by `activate` (a gate's output evidence holds no
config, so the config last seen supplies it).
"""

from __future__ import annotations

from collections.abc import Callable
from contextvars import ContextVar

from .formats import READERS, Row, regex

_REGEX_READERS: ContextVar[tuple[Callable[[str], list[Row]], ...]] = ContextVar(
    "ddflow_failure_regex_readers", default=()
)


def set_regex(pattern: str) -> None:
    """Read the failures ``pattern`` names too (empty: none)."""
    _REGEX_READERS.set((regex(pattern),) if pattern else ())


def other_failures(text: str) -> list[Row]:
    """The failing tests of every non-pytest reading found in ``text``."""
    rows: list[Row] = []
    for read in (*READERS.values(), *_REGEX_READERS.get()):
        rows.extend(read(text))
    return rows
