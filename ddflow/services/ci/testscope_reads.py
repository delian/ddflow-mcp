"""A static index from test sources to the repository paths they read (GM-test-reads-index).

Test selection follows Python imports, so a change to a doc, a template, a golden file or the
README selects no test, and two red mains came through that. A test reads such a file by its
path, never by an import, so the path is what this reads back out of the test's source:

* a path expression, evaluated over the ast: ``ROOT / "docs" / "guide" / "x.md"``,
  ``Path("a/b")``, ``.joinpath``, ``os.path.join``, ``open(...)``, ``.glob`` / ``.rglob``, with
  ``ROOT`` and any other name followed to its assignment (``Path(__file__).resolve().parents[1]``
  is the repository root), a parametrized argument or a loop over literals read for each value,
  and a run-time tail (``f"{kind}.toml"``) read as the directory it is joined to;
* a string literal holding a ``/`` that is spelt as a path: it selects the
  test when exactly that path, or a path below it, changes;
* the golden snapshot a test of ``tests/**/test_x.py`` owns: ``__snapshots__/test_x.ambr``.

What it leaves out, by choice: a bare top directory (``ddflow``, ``tests``) read by a scanner is
the guard tier's business, not a change's; a path built entirely at run time names nothing.
Nothing is run and nothing is guessed from a test's NAME. An index entry is cached by the digest
of the test's source, so a warm build parses nothing.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ...core import globs
from ...core.digest import content_digest
from ...infra.tomlcfg import atomic_write
from ..testreach import read_text_or_empty

#: How many values a name may take (a parametrize list) before it is a data table, not a path.
_VALUES = 64
_GLOB_CHARS = "*?["
#: Methods that make a path from a path (a step of a longer expression, not a read of its own).
_PATH_STEPS = frozenset(
    {"resolve", "absolute", "expanduser", "joinpath", "glob", "rglob", "as_posix"}
)
_CACHE_VERSION = 1
SNAPSHOT_DIR = "__snapshots__"


@dataclass(frozen=True)
class TestReads:
    """What one test source reads: ``paths`` (a file, or a directory with anything below it),
    ``globs`` (patterns), ``literals`` (path-shaped strings: exact path or a directory)."""

    __test__ = False  # not a pytest class, whatever its name

    paths: tuple[str, ...] = ()
    globs: tuple[str, ...] = ()
    literals: tuple[str, ...] = ()

    def as_json(self) -> list[list[str]]:
        return [list(self.paths), list(self.globs), list(self.literals)]

    @classmethod
    def from_json(cls, raw: object) -> TestReads | None:
        if not (isinstance(raw, list) and len(raw) == 3 and all(isinstance(x, list) for x in raw)):  # noqa: PLR2004 -- paths, globs, literals
            return None
        return cls(*(tuple(str(i) for i in part) for part in raw))


#: A joined path and whether its tail is unknown (read as the directory).
_Val = tuple[PurePosixPath, bool]


def _is_dir_name(path: PurePosixPath) -> bool:
    """A single segment with no suffix: a bare top directory (`ddflow`, `tests`, `docs`)."""
    return len(path.parts) <= 1 and not path.suffix


class _Names:
    """Every ``name = expr`` of the module (any scope), a literal loop's and a parametrize's
    values, kept as the expressions or constants the evaluator reads."""

    def __init__(self, nodes: list[ast.AST]) -> None:
        self.assigns: dict[str, list[ast.expr]] = {}
        self.values: dict[str, list[str]] = {}
        for node in nodes:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        self.assigns.setdefault(target.id, []).append(node.value)
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                if isinstance(node.target, ast.Name):
                    self.assigns.setdefault(node.target.id, []).append(node.value)
            elif isinstance(node, ast.For) and isinstance(node.target, ast.Name):
                found = _literal_strings(node.iter)
                if found:
                    self.values.setdefault(node.target.id, []).extend(found)
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                for deco in node.decorator_list:
                    self._parametrize(deco)

    def _parametrize(self, deco: ast.expr) -> None:
        if not (
            isinstance(deco, ast.Call)
            and isinstance(deco.func, ast.Attribute)
            and deco.func.attr == "parametrize"
            and len(deco.args) >= 2  # noqa: PLR2004 -- names and values
        ):
            return
        names, values = deco.args[0], deco.args[1]
        if isinstance(names, ast.Constant) and isinstance(names.value, str):
            first = names.value.split(",")[0].strip()
            self.values.setdefault(first, []).extend(_literal_strings(values, first_only=True))


def _literal_strings(node: ast.expr, *, first_only: bool = False) -> list[str]:
    """The string constants of a literal list/tuple/set (a tuple of tuples: its first item when
    ``first_only``)."""
    if not isinstance(node, ast.List | ast.Tuple | ast.Set):
        return []
    out: list[str] = []
    for item in node.elts[:_VALUES]:
        if isinstance(item, ast.Constant) and isinstance(item.value, str):
            out.append(item.value)
        elif first_only and isinstance(item, ast.Tuple | ast.List) and item.elts:
            head = item.elts[0]
            if isinstance(head, ast.Constant) and isinstance(head.value, str):
                out.append(head.value)
    return out


class _Eval:
    """Evaluates the path expressions of one test file to repository-relative paths."""

    def __init__(self, test: str, names: _Names) -> None:
        self.test = PurePosixPath(test)
        self.names = names
        self._active: set[str] = set()  # names being resolved: a cycle reads as unknown

    # -- strings

    def strings(
        self,
        node: ast.expr,
    ) -> list[str] | None:
        """The string values of ``node``; None when any part is unknown at run time."""
        if isinstance(node, ast.Constant):
            return [node.value] if isinstance(node.value, str) else None
        if isinstance(node, ast.Name):
            found = list(self.names.values.get(node.id, ()))
            if node.id not in self._active:
                self._active.add(node.id)
                for expr in self.names.assigns.get(node.id, ())[:4]:
                    found += self.strings(expr) or []
                self._active.discard(node.id)
            return found[:_VALUES] or None
        if isinstance(node, ast.JoinedStr):  # an f-string with a hole is a run-time value
            if all(isinstance(v, ast.Constant) for v in node.values):
                return ["".join(str(getattr(v, "value", "")) for v in node.values)]
            return None
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = self.strings(node.left), self.strings(node.right)
            return [a + b for a in left for b in right][:_VALUES] if left and right else None
        return None

    # -- paths

    def paths(
        self,
        node: ast.expr,
    ) -> list[_Val]:
        if isinstance(node, ast.Name):
            out: list[_Val] = []
            if node.id not in self._active:
                self._active.add(node.id)
                for expr in self.names.assigns.get(node.id, ())[:4]:
                    out += self.paths(expr)
                self._active.discard(node.id)
            return out[:_VALUES]
        if isinstance(node, ast.Attribute):
            return self._attribute(node)
        if isinstance(node, ast.Subscript):
            return self._parents(node)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            return self._join(self.paths(node.left), node.right)
        if isinstance(node, ast.Call):
            return self._call(node)
        return []

    def _attribute(self, node: ast.Attribute) -> list[_Val]:
        if node.attr == "parent":
            return [(p.parent, partial) for p, partial in self.paths(node.value)]
        return []

    def _parents(self, node: ast.Subscript) -> list[_Val]:
        base = node.value
        if not (isinstance(base, ast.Attribute) and base.attr == "parents"):
            return []
        idx = node.slice
        if not (isinstance(idx, ast.Constant) and isinstance(idx.value, int) and idx.value >= 0):
            return []
        out: list[_Val] = []
        for path, partial in self.paths(base.value):
            parents = list(path.parents)
            if idx.value < len(parents):
                out.append((parents[idx.value], partial))
        return out

    def _join(self, lefts: list[_Val], right: ast.expr) -> list[_Val]:
        tails = self.strings(right)
        out: list[_Val] = []
        for left, partial in lefts:
            if tails is None:  # a run-time tail: the directory it is joined to
                out.append((left, True))
            else:
                out += [(left / t, partial) for t in tails if t]
        return out[:_VALUES]

    def _call(self, node: ast.Call) -> list[_Val]:
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
        if name in ("Path", "PurePath", "PurePosixPath") and node.args:
            return self._path_of(node.args[0])
        if name == "open" and node.args:
            return self._path_of(node.args[0])
        if isinstance(func, ast.Attribute):
            return self._method(node, func)
        return []

    def _path_of(self, arg: ast.expr) -> list[_Val]:
        if isinstance(arg, ast.Name) and arg.id == "__file__":
            return [(self.test, False)]
        got = self.strings(arg)
        if got is not None:
            return [(PurePosixPath(s), False) for s in got if s]
        return self.paths(arg)

    def _method(self, node: ast.Call, func: ast.Attribute) -> list[_Val]:
        attr = func.attr
        if attr in ("resolve", "absolute", "expanduser", "as_posix"):
            return self.paths(func.value)
        if attr == "joinpath":
            out = self.paths(func.value)
            for arg in node.args:
                out = self._join(out, arg)
            return out
        if attr == "join" and _is_os_path(func.value):
            return self._os_join(node.args)
        if attr in ("glob", "rglob") and node.args:
            return self._glob(func, node.args[0])
        return []

    def _os_join(self, args: list[ast.expr]) -> list[_Val]:
        if not args:
            return []
        out = self._path_of(args[0])
        for arg in args[1:]:
            out = self._join(out, arg)
        return out

    def _glob(self, func: ast.Attribute, pattern: ast.expr) -> list[_Val]:
        got = self.strings(pattern)
        out: list[_Val] = []
        for base, _partial in self.paths(func.value):
            for pat in got or ["**"]:
                prefix = "**/" if func.attr == "rglob" and not pat.startswith("**") else ""
                out.append((base / (prefix + pat), "*" not in pat and got is None))
        return out


def _is_os_path(node: ast.expr) -> bool:
    """``os.path`` or a bare ``path`` (`from os import path`): what ``join`` is called on."""
    return (isinstance(node, ast.Attribute) and node.attr == "path") or (
        isinstance(node, ast.Name) and node.id == "path"
    )


def _docstrings(nodes: list[ast.AST]) -> set[int]:
    skip: set[int] = set()
    for node in nodes:
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                skip.add(id(body[0].value))
    return skip


def _literal_path(value: str) -> str | None:
    """``value`` as a repository path a literal may name, or None for prose and shell lines."""
    if (
        not value
        or any(c in value for c in " \t\n\r:{}()'\"")
        or value.startswith(("/", "-", "http"))
    ):
        return None
    path = value.strip("/")
    if not path or ".." in path.split("/"):
        return None
    return path if "/" in path else None  # a bare `README.md` is as often a file a test writes


def _inner_nodes(nodes: list[ast.AST]) -> set[int]:
    """The path-expression nodes that are only a step of a longer one (the left of a ``/``, the
    object a method or attribute is read from): ``ROOT / "docs"`` inside ``ROOT / "docs" / "x"``."""
    inner: set[int] = set()
    for node in nodes:
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            inner.add(id(node.left))
        elif isinstance(node, ast.Attribute) and node.attr in ("parent", "parents"):
            inner.add(id(node.value))
        elif isinstance(node, ast.Subscript):
            inner.add(id(node.value))
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and node.func.attr in _PATH_STEPS:
                inner.add(id(node.func.value))
            if isinstance(node.func, ast.Name) and node.func.id in ("Path", "PurePath"):
                inner.update(id(a) for a in node.args)
    return inner


def _expression_read(
    ev: _Eval, node: ast.AST, owner: PurePosixPath, test: str
) -> tuple[list[tuple[str, bool]], list[str]]:
    """``(paths, patterns)`` one outermost path expression reads (see `reads_of`)."""
    found: list[tuple[str, bool]] = []
    patterns: list[str] = []
    for path, partial in ev.paths(node):  # type: ignore[arg-type]
        text = path.as_posix()
        if text in (".", "", test):
            continue
        if any(c in text for c in _GLOB_CHARS):
            if not _too_wide(text):
                patterns.append(text)
        elif not (partial and _is_dir_name(path) and path.name == owner.parts[0]):
            # the tests' own directory read with a run-time tail is a scanner's business
            found.append((text + "/" if partial else text, partial))  # `dir/`: read below it
    return found, patterns


def reads_of(source: str, test: str) -> TestReads:
    """The paths ``source`` (the test file at repository path ``test``) reads, statically."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return TestReads()
    nodes = list(ast.walk(tree))
    ev = _Eval(test, _Names(nodes))
    owner = PurePosixPath(test)
    inner, skip = _inner_nodes(nodes), _docstrings(nodes)
    found: set[str] = set()
    patterns: set[str] = set()
    literals: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.BinOp | ast.Call) and id(node) not in inner:
            # a step of a longer expression is skipped: the longest one counts
            got, pats = _expression_read(ev, node, owner, test)
            found.update(p for p, _ in got)
            patterns.update(pats)
        elif (
            isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip
        ):
            lit = _literal_path(node.value)
            if lit and not any(c in lit for c in _GLOB_CHARS):
                literals.add(lit)
    if owner.parent.name != SNAPSHOT_DIR and owner.suffix == ".py":
        literals.add((owner.parent / SNAPSHOT_DIR / (owner.stem + ".ambr")).as_posix())
    return TestReads(tuple(sorted(found)), tuple(sorted(patterns)), tuple(sorted(literals)))


def _too_wide(pattern: str) -> bool:
    """A pattern whose fixed head is a bare top directory or nothing (`ddflow/**/*.py`): the
    scanner of a whole package, which no single change is the reason to run."""
    head: list[str] = []
    for part in pattern.split("/"):
        if any(c in part for c in _GLOB_CHARS):
            break
        head.append(part)
    return len(head) <= 1 and not (head and PurePosixPath(head[0]).suffix)


def matches(reads: TestReads, changed: str) -> str | None:
    """The path of ``reads`` that ``changed`` meets, the most specific first: the read itself,
    else the longest directory above the change, else a pattern; None when it does not read it.
    A bare name (`ddflow`, `LICENSE`) is a root file or a scanned top directory: exact only."""
    best = ""
    for path in (*reads.paths, *reads.literals):
        if changed == path:
            return path
        if "/" in path and changed.startswith(path.rstrip("/") + "/") and len(path) > len(best):
            best = path
    if best:
        return best
    return next((p for p in reads.globs if globs.match(changed, p)), None)


# ---- the index, cached by the digest of each test's source ---------------------------------


def _load(cache: Path | None) -> dict[str, list[list[list[str]]]]:
    if cache is None:
        return {}
    try:
        raw = json.loads(cache.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict) or raw.get("version") != _CACHE_VERSION:
        return {}
    entries = raw.get("entries")
    return entries if isinstance(entries, dict) else {}


def build(tree: Path, tests: Iterable[str], *, cache: Path | None = None) -> dict[str, TestReads]:
    """Each test file's reads (``tests`` are repository paths under ``tree``). With a ``cache``
    file the entries are kept by the digest of the source: an unchanged test is not parsed again,
    and an entry no listed test holds any more is dropped."""
    held = _load(cache)
    fresh: dict[str, list[list[list[str]]]] = {}
    out: dict[str, TestReads] = {}
    for test in tests:
        text = read_text_or_empty(Path(tree) / test)
        key = content_digest(test + "\0" + text)
        reads = TestReads.from_json(held.get(key))
        if reads is None:
            reads = reads_of(text, test)
        fresh[key] = reads.as_json()  # type: ignore[assignment]
        out[test] = reads
    if cache is not None and fresh != held:
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(cache, json.dumps({"version": _CACHE_VERSION, "entries": fresh}))
        except OSError:
            pass  # a cache that cannot be written costs one parse next time
    return out


def readers(
    index: dict[str, TestReads], changed: Iterable[str], *, cap: int
) -> tuple[dict[str, str], dict[str, str]]:
    """``(picked, cut)``: for each test that reads a changed path, ``why`` (``reads <path>``).
    A path read by more than ``cap`` tests (0 = no cap) keeps the ``cap`` tests that name it
    most exactly (the file itself before a directory or a pattern, then by test name) and the
    rest go to ``cut`` with the reason ``... over the fan-out cap``."""
    picked: dict[str, str] = {}
    cut: dict[str, str] = {}
    for path in changed:
        hits: list[tuple[int, str, str]] = []
        for test, reads in index.items():
            hit = matches(reads, path)
            if hit is not None:
                hits.append((0 if hit == path else 1, test, hit))
        hits.sort()
        for rank, (_, test, _hit) in enumerate(hits):
            why = f"reads {path}"
            if cap > 0 and rank >= cap:
                cut.setdefault(test, f"{why} (over the fan-out cap)")
            else:
                picked.setdefault(test, why)
    return picked, {t: w for t, w in cut.items() if t not in picked}
