"""pytest's and unittest's failing tests, read out of a run's text output."""

from __future__ import annotations

import re

# pytest's short test summary: `FAILED tests/x.py::test_y[a-b] - AssertionError: boom`. The
# id runs to the first ` - ` (a parameter id may hold spaces: `test_y[hello world]`).
_PYTEST_LINE = re.compile(
    r"^(?:FAILED|ERROR)\s+(?P<id>\S+\.py(?:::.+?)?|\S+::.+?)(?:\s+-\s+(?P<why>.*))?$"
)
# unittest: `FAIL: test_y (pkg.mod.Class.test_y)` / `ERROR: test_y (pkg.mod.Class)`.
_UNITTEST_LINE = re.compile(r"^(?:FAIL|ERROR):\s+(?P<name>\w+)\s+\((?P<where>[\w.]+)\)\s*$")


def pytest_failures(text: str) -> list[dict[str, str]]:
    """``[{"id", "why", "kind"}]`` for every pytest or unittest failure the output names, in order. ``kind``
    is ERROR for pytest's `ERROR` lines (a fixture or teardown error: the test body may never
    have run) and FAILED for the rest. A test that failed AND errored in teardown has a row of
    each kind; a row is never repeated."""
    seen: dict[tuple[str, str], str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if m := _PYTEST_LINE.match(line):
            kind = "ERROR" if line.startswith("ERROR") else "FAILED"
            seen.setdefault((m["id"], kind), m["why"] or "")
        elif m := _UNITTEST_LINE.match(line):
            where = m["where"]
            tid = where if where.endswith(m["name"]) else f"{where}.{m['name']}"
            seen.setdefault((tid, "FAILED"), "")
    return [{"id": k, "why": v, "kind": kind} for (k, kind), v in seen.items()]
