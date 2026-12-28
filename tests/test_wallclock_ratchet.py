"""A new test may not assert on elapsed wall time (TS-wallclock-ratchet).

How long something takes depends on the host's load, so a bound on it fails on a busy machine and
says nothing about the code. Assert what the code DID instead: how many processes started, which
waits were asked for, what order things happened in; or measure CPU time (`time.process_time`).
The assertions that exist are the baseline in `wallclock_baseline.toml`, counted per file, which
only shrinks. A file where elapsed time IS the behaviour under test lists itself there under
`[about_time]` with the reason.

Counted from the source: an ordering comparison (`<`, `<=`, `>`, `>=`) in an `assert`, of a wall
clock minus something, of a name the function assigned from that, or of a value named `elapsed`
or `took`. A duration under another name that a helper returns is not seen.

GOVERNS: tests/**
"""

from __future__ import annotations

import ast
import re
import tomllib
from pathlib import Path

import pytest

GOVERNS = ("tests/**",)
TESTS = Path(__file__).resolve().parent
BASELINE = TESTS / "wallclock_baseline.toml"


#: Clocks that keep running while the process waits. `process_time` is CPU time: the fix.
_WALL = frozenset({"monotonic", "monotonic_ns", "perf_counter", "perf_counter_ns", "time_ns"})
_ORDER = (ast.Lt, ast.LtE, ast.Gt, ast.GtE)
#: What a counted assertion needs somewhere in its file; the rest is not worth parsing.
_HINT = re.compile(r"monotonic|perf_counter|time_ns|time\.time|elapsed|\btook\b")


def _reads_clock(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    f = node.func
    if isinstance(f, ast.Name):
        return f.id in _WALL
    # `time.time()` only on the module: many objects have a method of that name.
    return isinstance(f, ast.Attribute) and (
        f.attr in _WALL or (f.attr == "time" and getattr(f.value, "id", "") == "time")
    )


#: Calls that give a duration back when they are given one.
_SAME_UNIT = frozenset({"abs", "float", "int", "max", "min", "round", "sorted", "sum"})


def _constant(node: ast.AST) -> bool:
    """A number, or arithmetic on numbers and `CONSTANT` names: `HOURS * 3600`."""
    if isinstance(node, ast.BinOp):
        return _constant(node.left) and _constant(node.right)
    if isinstance(node, ast.Name):
        return node.id.isupper()
    return isinstance(node, ast.Constant)


def _is_duration(node: ast.AST, durations: set[str]) -> bool:
    """Is ``node`` an elapsed wall time: the clock minus a stamp, arithmetic on one, a name
    assigned one, or a value that says so by its name?"""
    if isinstance(node, ast.BinOp):
        if isinstance(node.op, ast.Sub) and _reads_clock(node.left):
            return not _constant(node.right)  # `time.time() - 3600` is a stamp, not a time taken
        return _is_duration(node.left, durations) or _is_duration(node.right, durations)
    if isinstance(node, ast.Call):
        name = getattr(node.func, "id", "")
        return name in _SAME_UNIT and any(_is_duration(a, durations) for a in node.args)
    if isinstance(node, ast.GeneratorExp | ast.ListComp):
        return _is_duration(node.elt, durations)
    name = (
        node.id
        if isinstance(node, ast.Name)
        else node.attr
        if isinstance(node, ast.Attribute)
        else node.slice.value
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant)
        else None
    )
    return isinstance(name, str) and ("elapsed" in name or name == "took" or name in durations)


def _bounds_a_time(test: ast.expr, durations: set[str]) -> bool:
    for node in ast.walk(test):
        if isinstance(node, ast.Compare) and any(isinstance(op, _ORDER) for op in node.ops):
            sides = (node.left, *node.comparators)
            if any(_is_duration(side, durations) for side in sides):
                return True
    return False


def timed_asserts(source: str) -> int:
    """How many assertions of ``source`` order an elapsed wall time."""
    if "assert" not in source or not _HINT.search(source):
        return 0
    tree = ast.parse(source)
    counted: set[int] = set()
    for fn in [tree, *ast.walk(tree)]:
        if not isinstance(fn, ast.Module | ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        durations: set[str] = set()
        nodes = sorted(ast.walk(fn), key=lambda n: getattr(n, "lineno", 0))
        for node in nodes:
            if isinstance(node, ast.Assign) and _is_duration(node.value, durations):
                durations |= {t.id for t in node.targets if isinstance(t, ast.Name)}
            elif isinstance(node, ast.Assert) and _bounds_a_time(node.test, durations):
                counted.add(id(node))
    return len(counted)


def _fn(body: str) -> str:
    return "def test_x():\n" + "".join(f"    {line}\n" for line in body.split("; "))


@pytest.mark.parametrize(
    "body",
    [
        "assert time.monotonic() - start < 5",
        "assert time.time() - path.stat().st_mtime < 60",
        "assert time.perf_counter() - t0 >= 0.15",
        "assert monotonic() - start <= LIMIT",
        "took = time.monotonic() - start; assert took < 20",
        "spent = clock.monotonic() - start; assert spent * 1000 < 5",
        "assert res.stop_elapsed <= GRACE + SLACK",
        'assert row["elapsed_s"] < 2',
        "assert 0 < time.monotonic() - start < 5, 'slow'",
        "assert ok and time.monotonic() - start < 5",
        "best = min(time.monotonic() - s for s in starts); assert best < 2",
        "took = round(time.monotonic() - start, 1); assert took < 2",
    ],
)
def test_a_bound_on_elapsed_time_is_counted(body):
    assert timed_asserts(_fn(body)) == 1


@pytest.mark.parametrize(
    "body",
    [
        "start = time.monotonic(); assert start > 0",
        "assert kept.until - time.time() <= 300",
        "t0 = time.process_time(); assert time.process_time() - t0 < 1",
        "assert elapsed == 3",
        "assert len(took) == 2",
        "deadline = time.monotonic() + 5; assert run() == 'done'",
        "assert cost - start < 5",
        "took = time.monotonic() - start; print(took)",
        'assert "time.monotonic() - start < 5" in text',
        "ago = time.time() - 3600; assert path.stat().st_mtime > ago + 60",
        "cut = time.time() - HOURS * 3600; assert row.ts > cut",
        "rows = report(elapsed=1); assert rows['b'] >= rows['a'] > 0",
        "assert len(elapsed_rows) < 3",
    ],
)
def test_other_assertions_are_not_counted(body):
    assert timed_asserts(_fn(body)) == 0


def test_each_assertion_is_counted_once_and_at_any_depth():
    source = _fn("assert time.monotonic() - a < 1; assert time.monotonic() - b < 1")
    nested = "class T:\n    def test_y(self):\n        def check():\n"
    nested += "            assert time.monotonic() - a < 1\n"
    assert timed_asserts(source) == 2 and timed_asserts(nested) == 1


def _measured() -> dict[str, int]:
    found = {}
    for path in TESTS.rglob("*.py"):
        if count := timed_asserts(path.read_text(encoding="utf-8")):
            found[path.relative_to(TESTS.parent).as_posix()] = count
    return found


def _problems(measured: dict[str, int], legacy: dict[str, int], about: dict[str, str]) -> list[str]:
    """Why the tree and the baseline disagree, one line each."""
    found = []
    for name in sorted(set(measured) | set(legacy) | set(about)):
        now, held = measured.get(name, 0), legacy.get(name, 0)
        if name in about:
            if not now:
                found.append(f"{name}: no longer bounds a time: delete its line.")
            elif not about[name].strip():
                found.append(f"{name}: give the reason.")
        elif now > held:
            found.append(
                f"{name}: {now} assertion(s) on elapsed wall time, {held} allowed. Assert what the "
                f"code did (starts, waits asked for, order) or use CPU time; a test ABOUT time "
                f"lists itself under [about_time] in {BASELINE.name}."
            )
        elif now < held:
            found.append(f"{name}: {now} now: " + (f"write {now}." if now else "delete its line."))
    return found


@pytest.mark.parametrize(
    ("measured", "legacy", "about", "said"),
    [
        ({"t.py": 1}, {}, {}, "0 allowed"),
        ({"t.py": 3}, {"t.py": 2}, {}, "2 allowed"),
        ({"t.py": 1}, {"t.py": 2}, {}, "write 1"),
        ({}, {"t.py": 2}, {}, "delete its line"),
        ({}, {}, {"t.py": "why"}, "delete its line"),
        ({"t.py": 1}, {}, {"t.py": " "}, "give the reason"),
    ],
)
def test_a_disagreement_is_named(measured, legacy, about, said):
    (line,) = _problems(measured, legacy, about)
    assert said in line and "t.py" in line


def test_agreement_has_nothing_to_say():
    assert not _problems({"a.py": 2, "b.py": 9}, {"a.py": 2}, {"b.py": "why"})


def test_no_new_assertion_on_elapsed_wall_time():
    held = tomllib.loads(BASELINE.read_text(encoding="utf-8"))
    problems = _problems(_measured(), held.get("legacy", {}), held.get("about_time", {}))
    assert not problems, "\n".join(problems)
