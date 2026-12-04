"""The failing-test readers of the runners that are not pytest, over one output.

The built-in readers (`formats.READERS`) each anchor on their own marker lines; the
`[test_runner].failure_regex` reader is set by `activate` (a gate's output evidence holds no
config, so the config last seen supplies it).
"""

from __future__ import annotations

from collections.abc import Callable
from contextvars import ContextVar

from .formats import READERS, Row, json_lines, regex

_REGEX_READERS: ContextVar[tuple[Callable[[str], list[Row]], ...]] = ContextVar(
    "ddflow_failure_regex_readers", default=()
)


def set_regex(pattern: str, json_fields: tuple[str, str, str] | None = None) -> None:
    """Read the failures ``pattern`` names too (empty: none), and the json-lines records the
    ``json_fields`` (test, status, fail value) name."""
    readers = [regex(pattern)] if pattern else []
    if json_fields:
        readers.append(json_lines(*json_fields))
    _REGEX_READERS.set(tuple(readers))


def other_failures(text: str) -> list[Row]:
    """The failing tests of every non-pytest reading found in ``text``."""
    rows: list[Row] = []
    for read in (*READERS.values(), *_REGEX_READERS.get()):
        rows.extend(read(text))
    return rows
