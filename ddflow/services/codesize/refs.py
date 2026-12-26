"""What each piece of a module mentions: the input of the unreachable-code report.

A module is its top-level functions and classes, and the rest of its body. Each piece
records the names it mentions and the modules it could load. Over-approximate on purpose:
a name mentioned anywhere reachable keeps every definition of that name alive, so the
report under-reports and does not call live code dead.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from dataclasses import dataclass, field

#: Decorators that only wrap; any other one may register its function somewhere.
_WRAPPERS = frozenset(
    "cache cached_property classmethod contextmanager dataclass lru_cache property "
    "runtime_checkable staticmethod total_ordering wraps".split()
)
_DOTTED = re.compile(r"\b[a-z_][a-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+")
#: `pkg.module:Name`, the form lazy registries load from.
_TARGET = re.compile(r":([A-Za-z_][A-Za-z0-9_]*)")


@dataclass
class Refs:
    names: set[str] = field(default_factory=set)
    modules: set[str] = field(default_factory=set)
    #: Packages any submodule of which may be loaded (`import_module(f"pkg.{x}")`).
    packages: set[str] = field(default_factory=set)
    #: Constant heads of f-strings (`getattr(mod, f"cmd_{x}")`).
    prefixes: set[str] = field(default_factory=set)


@dataclass
class Definition:
    name: str
    line: int
    size: int
    registered: bool
    refs: Refs


@dataclass
class Module:
    name: str
    path: str
    size: int
    is_package: bool
    body: Refs
    definitions: list[Definition]
    #: `from x import f as g`: {g: f}, so that a use of ``g`` anywhere keeps ``f``.
    aliases: dict[str, str] = field(default_factory=dict)


def module_name(path: str) -> str:
    parts = path.removesuffix(".py").split("/")
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


class _Collector:
    def __init__(self, module: str, is_package: bool, known: frozenset[str], loader: bool) -> None:
        self.module = module
        self.package = module if is_package else module.rpartition(".")[0]
        self.known = known
        self.loader = loader  # this module loads modules by name
        self.aliases: dict[str, str] = {}
        #: What each imported local name stands for, as a module name.
        self.bound: dict[str, str] = {}

    def collect(self, node: ast.AST) -> Refs:
        refs = Refs()
        self._walk(node, refs)
        refs.names |= {self.aliases[n] for n in refs.names if n in self.aliases}
        return refs

    def _walk(self, node: ast.AST, refs: Refs) -> None:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            self._import(node, refs)
            return
        if _is_all(node):
            return
        if isinstance(node, ast.Call) and _callee(node) == "reexport":
            # A lazy facade: its table loads modules but uses none of the names.
            inner = Refs()
            for child in ast.iter_child_nodes(node):
                self._walk(child, inner)
            refs.modules |= inner.modules
            refs.names.add("reexport")
            return
        if isinstance(node, ast.Call) and _callee(node) in ("iter_modules", "walk_packages"):
            refs.packages |= self._scanned(node)
        if isinstance(node, ast.Name):
            if not isinstance(node.ctx, ast.Store):  # assigning a name uses nothing
                refs.names.add(node.id)
        elif isinstance(node, ast.Attribute):
            refs.names.add(node.attr)
        elif isinstance(node, ast.JoinedStr):
            self._joined(node, refs)
        elif isinstance(node, ast.BinOp) and isinstance(node.left, ast.Constant):
            self._head(node.left.value, refs)  # `getattr(cfg, "seed_" + field.name)`
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            self._string(node.value, refs)
        for child in ast.iter_child_nodes(node):
            self._walk(child, refs)

    def _scanned(self, node: ast.Call) -> set[str]:
        """The packages an `iter_modules(x.__path__)` may list: this one, and any named `x`
        (`plugins` or `ddflow.plugins`)."""
        found = {self.package}
        for arg in [*node.args, *(k.value for k in node.keywords)]:
            if isinstance(arg, ast.Attribute) and arg.attr == "__path__":
                head, dot, rest = _dotted(arg.value).partition(".")
                full = f"{self.bound.get(head, head)}{dot}{rest}"
                found |= {full} & self.known  # exact: another `plugins` is not ours
        return found

    def _import(self, node: ast.Import | ast.ImportFrom, refs: Refs) -> None:
        if isinstance(node, ast.Import):
            refs.modules |= {a.name for a in node.names}
            self.bound.update({a.asname: a.name for a in node.names if a.asname})
            return
        base = node.module or ""
        if node.level:
            parts = self.package.split(".")
            parts = parts[: len(parts) - node.level + 1]
            base = ".".join(parts + ([base] if base else []))
        refs.modules.add(base)
        for alias in node.names:
            refs.modules.add(f"{base}.{alias.name}")
            self.bound[alias.asname or alias.name] = f"{base}.{alias.name}"
            if alias.asname:
                self.aliases[alias.asname] = alias.name

    def _joined(self, node: ast.JoinedStr, refs: Refs) -> None:
        head = node.values[0] if node.values else None
        if not (isinstance(head, ast.Constant) and isinstance(head.value, str)):
            return
        if head.value.endswith(".") and head.value.startswith(("ddflow.", ".")):
            stem = head.value.strip(".")
            found = [stem, f"{self.package}.{stem}" if stem else self.package]
            refs.packages |= {p for p in found if p in self.known}
        else:
            self._head(head.value, refs)

    def _head(self, head: object, refs: Refs) -> None:
        if isinstance(head, str) and len(head) > 1 and head.endswith("_") and head.isidentifier():
            refs.prefixes.add(head)

    def _string(self, value: str, refs: Refs) -> None:
        if value.isidentifier():
            refs.names.add(value)
        for found in _DOTTED.findall(value):
            refs.modules |= {found, f"ddflow.{found}"}
            refs.names.add(found.rpartition(".")[2])
        if _DOTTED.search(value):
            refs.names.update(_TARGET.findall(value))
        if self.loader:
            relative = value.lstrip(".")
            refs.modules |= {f"{self.package}.{relative}", f"ddflow.{relative}"}


def _callee(node: ast.Call) -> str:
    fn = node.func
    return fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", "")


def _dotted(node: ast.expr) -> str:
    """`a.b.c` as written; "" for anything else."""
    if isinstance(node, ast.Attribute):
        head = _dotted(node.value)
        return f"{head}.{node.attr}" if head else ""
    return node.id if isinstance(node, ast.Name) else ""


def _is_all(node: ast.AST) -> bool:
    if isinstance(node, ast.Assign):
        return any(isinstance(t, ast.Name) and t.id == "__all__" for t in node.targets)
    if isinstance(node, (ast.AnnAssign, ast.AugAssign)):
        return isinstance(node.target, ast.Name) and node.target.id == "__all__"
    return False


def _registers(node: ast.AST) -> bool:
    fn = node.func if isinstance(node, ast.Call) else node
    name = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", "")
    return name not in _WRAPPERS


def _top_level(body: list[ast.stmt]) -> Iterator[ast.stmt]:
    """Top-level statements, looking inside module-level `if` and `try`."""
    for node in body:
        if isinstance(node, ast.If):
            yield ast.Expr(node.test)
            yield from _top_level(node.body + node.orelse)
        elif isinstance(node, ast.Try):
            handlers = [s for h in node.handlers for s in h.body]
            yield from _top_level(node.body + handlers + node.orelse + node.finalbody)
        else:
            yield node


def parse(path: str, text: str, known: frozenset[str]) -> Module:
    """``known``: the names of every module of the tree."""
    name, is_package = module_name(path), path.endswith("__init__.py")
    loader = any(word in text for word in ("import_module", "reexport", "__import__"))
    collector = _Collector(name, is_package, known, loader)
    body, definitions = Refs(), []
    lines = text.splitlines(keepends=True)
    statements = list(_top_level(ast.parse(text, path).body))
    for node in statements:  # imports first: their aliases apply to the whole module
        if isinstance(node, ast.ImportFrom):
            collector._import(node, body)
    for node in statements:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            size = sum(len(s.encode()) for s in lines[start - 1 : node.end_lineno])
            registered = any(_registers(d) for d in node.decorator_list)
            definitions.append(
                Definition(node.name, node.lineno, size, registered, collector.collect(node))
            )
        else:
            found = collector.collect(node)
            body.names |= found.names
            body.modules |= found.modules
            body.packages |= found.packages
            body.prefixes |= found.prefixes
    return Module(name, path, len(text.encode()), is_package, body, definitions, collector.aliases)
