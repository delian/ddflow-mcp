"""A new test may not assert on elapsed wall time (TS-wallclock-ratchet).

How long something takes depends on the host's load, so a bound on it fails on a busy machine and
says nothing about the code. Assert what the code DID instead: how many processes started, which
waits were asked for, what order things happened in; or measure CPU time (`time.process_time`).
The assertions that exist are the baseline in `wallclock_baseline.toml`, counted per file, which
only shrinks. A file where elapsed time IS the behaviour under test lists itself there under
`[about_time]` with the reason.

Counted from the source (`time`'s clocks and `datetime.now`): an ordering comparison (`<`, `<=`, `>`, `>=`) in an `assert`, of a moment
(a wall clock reading, or a name assigned one) minus something that is not a constant, of a name
the function assigned such a difference, or of a value named `elapsed` or `took`. Not seen: a
duration under another name that a helper returns, and a moment compared with a cutoff
(`row.ts > time.time() - 3600`), which is a timestamp check as often as a time bound.

Ports and adapters: none. A test of the test tree: it reads test sources and its baseline.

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
_CPU = frozenset({"process_time", "process_time_ns", "thread_time"})
_ORDER = (ast.Lt, ast.LtE, ast.Gt, ast.GtE)
#: What a counted assertion needs somewhere in its file; the rest is not worth parsing.
_HINT = re.compile(
    r"monotonic|perf_counter|time_ns|time\.time|\bimport time\b|datetime|from time import|elapsed|\btook\b"
)
#: Calls that give a duration back when they are given one.
_SAME_UNIT = frozenset({"abs", "float", "int", "max", "min", "round", "sorted", "sum"})
_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
#: What runs, in part, only on some path through a function.
_ON_SOME_PATH = (
    ast.If,
    ast.IfExp,
    ast.BoolOp,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.Try,
    ast.Match,
)


def _called(node: ast.AST) -> str:
    if not isinstance(node, ast.Call):
        return ""
    f = node.func
    return f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")


def _name(node: ast.AST) -> str:
    """The name an assignment or a reading is tracked by: `start`, `self.start`; "" otherwise."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and getattr(node.value, "id", "") == "self":
        return f"self.{node.attr}"
    return ""


class _Scope:
    """What the names of one function hold, as far as its assignments say."""

    def __init__(self, outer: _Scope | None = None):
        held = ("clocks", "cpu_clocks", "modules", "dates", "stamps", "durations", "cpu")
        for name in held:  # a function sees the names around it
            setattr(self, name, set(getattr(outer, name)) if outer else set())
        self.modules |= {"time"}
        self.dates |= {"datetime", "datetime.datetime"}  #: what `.now()` is read from

    def imports(self, node: ast.Import | ast.ImportFrom) -> None:
        """`import time as t`, `from time import monotonic as clock`."""
        for alias in node.names:
            name = alias.asname or alias.name
            self.shadow([name])
            if isinstance(node, ast.Import):
                if alias.name == "time":
                    self.modules.add(name)
                elif alias.name == "datetime":
                    self.dates.add(f"{name}.datetime")
            elif node.module == "datetime" and alias.name == "datetime":
                self.dates.add(name)
            elif node.module == "time" and (alias.name in _WALL or alias.name == "time"):
                self.clocks.add(name)
            elif node.module == "time" and alias.name in _CPU:
                self.cpu_clocks.add(name)

    def shadow(self, names: list[str]) -> None:
        """``names`` mean something else from here on."""
        for held in (self.clocks, self.cpu_clocks, self.stamps, self.durations, self.cpu):
            held.difference_update(names)

    def constant(self, node: ast.AST) -> bool:
        """A number, a `timedelta` of numbers, or arithmetic on those and `CONSTANT` names that
        hold no clock reading: `HOURS * 3600`."""
        if isinstance(node, ast.BinOp):
            return self.constant(node.left) and self.constant(node.right)
        if isinstance(node, ast.Name):
            return node.id.isupper() and node.id not in self.stamps
        if isinstance(node, ast.Call) and _called(node) == "timedelta":
            return all(self.constant(a) for a in [*node.args, *(k.value for k in node.keywords)])
        return isinstance(node, ast.Constant)

    def reads_clock(self, node: ast.AST) -> bool:
        if not isinstance(node, ast.Call):
            return False
        f = node.func
        if isinstance(f, ast.Name):
            return f.id in _WALL - self.cpu_clocks or f.id in self.clocks
        # `time.time()` only on the module: many objects have a method of that name.
        if not isinstance(f, ast.Attribute):
            return False
        if f.attr in ("now", "utcnow"):  # `datetime.now()`, `datetime.datetime.now()`
            return ast.unparse(f.value) in self.dates
        return f.attr in _WALL or (f.attr == "time" and getattr(f.value, "id", "") in self.modules)

    def reads_cpu(self, value: ast.AST) -> bool:
        """Does ``value`` come from the CPU clock, directly or through a name that did?"""
        return any(
            _called(n) in _CPU | self.cpu_clocks or (isinstance(n, ast.Name) and n.id in self.cpu)
            for n in ast.walk(value)
        )

    def is_stamp(self, node: ast.AST) -> bool:
        """A moment: a clock reading, or one moved by a constant."""
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add | ast.Sub):
            return self.is_stamp(node.left) and self.constant(node.right)
        return self.reads_clock(node) or _name(node) in self.stamps

    def is_duration(self, node: ast.AST) -> bool:
        """An elapsed wall time: a moment minus something, arithmetic on one, a name assigned
        one, or a value that says so by its name."""
        if isinstance(node, ast.BinOp):
            if isinstance(node.op, ast.Sub) and self.is_stamp(node.left):
                return not self.constant(node.right)  # `time.time() - 3600` is a moment
            if isinstance(node.op, ast.Sub) and _name(node.right) in self.stamps:
                return True  # since a saved start: `end - start`
            return self.is_duration(node.left) or self.is_duration(node.right)
        if isinstance(node, ast.Call):
            if _called(node) == "total_seconds" and isinstance(node.func, ast.Attribute):
                return self.is_duration(node.func.value)
            return _called(node) in _SAME_UNIT and any(self.is_duration(a) for a in node.args)
        if isinstance(node, ast.GeneratorExp | ast.ListComp):
            return self.is_duration(node.elt)
        if isinstance(node, ast.NamedExpr):
            return self.is_duration(node.value)
        if isinstance(node, ast.Name):
            if node.id in self.durations:
                return True
            return node.id not in self.cpu and _says_time(node.id)
        if isinstance(node, ast.Attribute):
            if node.attr == "seconds" and self.is_duration(node.value):  # of a `timedelta`
                return True
            if (name := _name(node)) in self.durations:
                return True
            return name not in self.cpu and _says_time(node.attr)
        if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant):
            return _says_time(node.slice.value)
        return False

    def kind(self, value: ast.AST) -> set[str] | None:
        """The set a name belongs to once it holds ``value``; None for a value that is no time."""
        if self.reads_cpu(value):
            return self.cpu
        if self.is_stamp(value):
            return self.stamps
        return self.durations if self.is_duration(value) else None

    def assign(self, pairs: list[tuple[str, ast.expr]], *, maybe: bool = False) -> None:
        """Each name now holds its value, all judged before any is set (`a, b = b, a`).
        ``maybe``: only on some path (a branch, a loop, `x and ...`), so it takes away nothing
        the name may still hold."""
        judged = [(name, self.kind(value)) for name, value in pairs]
        for name, into in judged:
            if not maybe:
                self.shadow([name])
            if into is not None:
                into.add(name)

    def bounds_a_time(self, test: ast.expr) -> bool:
        return any(
            isinstance(node, ast.Compare)
            and any(isinstance(op, _ORDER) for op in node.ops)
            and any(self.is_duration(side) for side in (node.left, *node.comparators))
            for node in ast.walk(test)
        )


def _says_time(name: object) -> bool:
    return isinstance(name, str) and ("elapsed" in name or name == "took")


def _own_nodes(scope: ast.AST) -> tuple[list[ast.AST], list[ast.AST]]:
    """The nodes of ``scope`` in source order, and the functions it holds (not entered)."""
    nodes, inner, pending = [], [], list(ast.iter_child_nodes(scope))
    while pending:
        node = pending.pop()
        if isinstance(node, _FUNCTIONS):
            inner.append(node)
            continue
        nodes.append(node)
        pending.extend(ast.iter_child_nodes(node))
    nodes.sort(key=lambda n: (getattr(n, "lineno", 0), getattr(n, "col_offset", 0)))
    return nodes, inner


def _pairs(node: ast.Assign) -> list[tuple[str, ast.expr]]:
    """Each tracked name an assignment sets, with its value: `a, b = x, y` sets two."""
    found = []
    for target in node.targets:
        if isinstance(target, ast.Tuple) and isinstance(node.value, ast.Tuple):
            found += [(_name(t), v) for t, v in zip(target.elts, node.value.elts, strict=False)]
        else:
            found.append((_name(target), node.value))
    return [(name, value) for name, value in found if name]


def _count(node: ast.AST, scope: _Scope) -> int:
    nodes, inner = _own_nodes(node)
    found = 0
    maybe = {id(child) for n in nodes if isinstance(n, _ON_SOME_PATH) for child in ast.walk(n)}
    for n in nodes:
        if isinstance(n, ast.Assign):
            scope.assign(_pairs(n), maybe=id(n) in maybe)
        elif isinstance(n, ast.AnnAssign | ast.NamedExpr) and _name(n.target):
            if n.value is not None:
                scope.assign([(_name(n.target), n.value)], maybe=id(n) in maybe)
        elif isinstance(n, ast.Import | ast.ImportFrom):
            scope.imports(n)
        elif isinstance(n, ast.Assert):
            found += scope.bounds_a_time(n.test)
    for f in inner:
        nested = _Scope(scope)
        args = f.args
        given = [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]
        nested.shadow([a.arg for a in given if a])
        found += _count(f, nested)
    return found


def timed_asserts(source: str) -> int:
    """How many assertions of ``source`` order an elapsed wall time."""
    if "assert" not in source or not _HINT.search(source):
        return 0
    return _count(ast.parse(source), _Scope())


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
        "start = time.monotonic(); end = time.monotonic(); assert end - start < 1",
        "now = time.time(); assert now - row.ts < 60",
        "duration: float = time.monotonic() - start; assert duration < 5",
        "from time import time; start = time(); assert time() - start < 5",
        "from time import monotonic as clock; assert clock() - start < 5",
        "import time as t; start = t.time(); end = t.time(); assert end - start < 1",
        "assert (elapsed := time.monotonic() - start) < 5",
        "START = time.monotonic(); assert time.monotonic() - START < 1",
        "START = time.monotonic(); END = time.monotonic(); assert END - START < 1",
        "start, end = time.monotonic(), time.monotonic(); assert end - start < 5",
        "self.duration = time.monotonic() - self.start; assert self.duration < 5",
        "self.began = time.monotonic(); assert time.monotonic() - self.began < 5",
        "spent = time.monotonic() - start\n    if flag:\n        spent = 0\n    assert spent < 5",
        "start = datetime.now(); assert datetime.now() - start < timedelta(seconds=5)",
        "import datetime as d; a = d.datetime.now(); assert d.datetime.now() - a < limit",
        "from datetime import datetime as wall; a = wall.now(); assert wall.now() - a < limit",
        "limit = 1; assert time.monotonic() - timedelta(limit) < start",
        "a = time.time(); x = time.time() - a\n    if cond:\n        x = time.time()\n    assert x > 1",
        "a = time.time(); x = time.time() - a; flag and (x := 0); assert x > 1",
        "a = time.time(); x = time.time() - a; y = (x := 0) if cond else 1; assert x > 1",
        "a = time.time(); b = time.time() - a; b, a = a, b; assert a > 1",
        "start = datetime.datetime.now(); assert (datetime.datetime.now() - start).seconds < 5",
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
        "a = time.monotonic(); b = time.monotonic(); assert b > a",
        "t0 = time.process_time(); elapsed = time.process_time() - t0; assert elapsed < 1",
        "start = time.monotonic(); start = 2; assert end - start < 1",
        "a = time.process_time(); b = time.process_time(); elapsed = b - a; assert elapsed < 1",
        "from time import process_time as cpu; a = cpu(); elapsed = cpu() - a; assert elapsed < 1",
        "from time import process_time as clock; a = clock(); assert clock() - a < 5",
        "cut = datetime.now() - timedelta(days=1); assert row.at > cut",
        "a, b = 1, 2; assert b - a < 5",
        "A = 0; A, B = time.monotonic(), A; assert time.monotonic() - B < 5",
    ],
)
def test_other_assertions_are_not_counted(body):
    assert timed_asserts(_fn(body)) == 0


def test_each_assertion_is_counted_once_and_at_any_depth():
    source = _fn("assert time.monotonic() - a < 1; assert time.monotonic() - b < 1")
    nested = "class T:\n    def test_y(self):\n        def check():\n"
    nested += "            assert time.monotonic() - a < 1\n"
    assert timed_asserts(source) == 2 and timed_asserts(nested) == 1


def test_one_tests_names_say_nothing_about_another():
    source = (
        "def test_a():\n    spent = time.monotonic() - start\n    assert spent < 5\n"
        "def test_b():\n    spent = 2\n    assert spent < 3\n"
    )
    assert timed_asserts(source) == 1


def test_a_stamp_of_the_enclosing_test_is_known_inside():
    source = (
        "def test_a():\n    start = time.monotonic()\n    def check(end):\n"
        "        assert end - start < 5\n"
    )
    assert timed_asserts(source) == 1


def test_a_parameter_hides_the_name_around_it():
    source = (
        "def test_a():\n    start = time.monotonic()\n    def check(start, end):\n"
        "        assert end - start < 5\n"
    )
    assert timed_asserts(source) == 0


def test_an_import_inside_one_test_names_nothing_in_the_next():
    source = (
        "def test_wall():\n    from time import monotonic as clock\n    assert clock() - a < 5\n"
        "def test_cpu():\n    from time import process_time as clock\n    assert clock() - a < 5\n"
    )
    assert timed_asserts(source) == 1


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
