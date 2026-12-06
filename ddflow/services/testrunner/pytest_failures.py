"""pytest's and unittest's failing tests, read out of a run's text output."""

from __future__ import annotations

import re

# pytest's short test summary: `FAILED tests/x.py::test_y[a-b] - AssertionError: boom`. The
# id runs to the first ` - ` (a parameter id may hold spaces: `test_y[hello world]`).
_PYTEST_LINE = re.compile(
    r"^(?:FAILED|ERROR)\s+(?P<id>\S+\.py(?:::.+?)?|\S+::.+?)(?:\s+-\s+(?P<why>.*))?$"
)
# unittest: `FAIL: test_y (pkg.mod.Class.test_y)` / `ERROR: test_y (pkg.mod.Class)`.
_UNITTEST_LINE = re.compile(
    r"^(?:FAIL|ERROR):\s+(?P<name>\w+)\s+\((?P<where>[\w.]+)\)(?:\s+\[.*\])?\s*$"
)


def _bracketed(rest: str) -> tuple[str, str] | None:
    """``(id, why)`` of a summary line whose id holds a `[...]` parameter, split after the
    balanced closing bracket: an id may itself contain ` - ` (`test_y[a - b]`)."""
    start = rest.find("[", max(rest.find("::"), 0))
    if start < 0:
        return None
    depth = 0
    for i in range(start, len(rest)):
        depth += (rest[i] == "[") - (rest[i] == "]")
        if depth == 0:
            tail = rest[i + 1 :]
            why = tail.split(" - ", 1)[1] if tail.lstrip().startswith("- ") else ""
            return rest[: i + 1], why
    return None


def _absorb_stray_brackets(tid: str, why: str) -> tuple[str, str]:
    """A parameter that holds ` - ` and `]` (`test_y[a] - b]`) ends the lazy id early, so the
    reason starts inside the id; give the id back what closes a bracket the reason never opened."""
    while why.count("]") > why.count("[") and "]" in why:
        cut = why.index("]") + 1
        rest = why[cut:]
        if ": " in why[:cut] or (rest.strip() and not rest.lstrip().startswith("- ")):
            break  # exception text with a stray `]`, not the tail of a parameter id
        tid, why = f"{tid} - {why[:cut]}", rest
        why = why.split(" - ", 1)[1] if why.lstrip().startswith("- ") else ""
    return tid, why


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
            tid, why = m["id"], m["why"] or ""
            if m["id"].count("[") > m["id"].count("]") and (
                split := _bracketed(line.split(None, 1)[1])
            ):
                tid, why = split
            if "[" in tid and tid.endswith("]"):
                tid, why = _absorb_stray_brackets(tid, why)
            seen.setdefault((tid, kind), why)
        elif m := _UNITTEST_LINE.match(line):
            where = m["where"]
            tid = where if where.endswith(m["name"]) else f"{where}.{m['name']}"
            seen.setdefault((tid, "FAILED"), "")
    return [{"id": k, "why": v, "kind": kind} for (k, kind), v in seen.items()]
