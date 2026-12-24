"""What a shared test module scans, for the test that calls it (`ci.scans`).

A test may leave the scan to a helper: ``from support import files``. The helper's directory is its
own (``files()``) or handed to it by the test (``files(ROOT / "pkg")``)."""

from __future__ import annotations

import ast
from dataclasses import dataclass, field

from . import testscope_reads as READS

#: Stands for a directory a caller hands over: a pattern that starts with it waits for one.
_HANDED = "<handed>"


@dataclass(frozen=True)
class Helper:
    """One shared module: each top-level name that scans, itself or through another, with what."""

    path: str
    tree: ast.Module
    names: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def taken(self, wanted: set[str], calls: READS.Handed) -> set[str]:
        """What a test that takes the names ``wanted`` and makes ``calls`` scans through them."""
        mine = {n for n in self.names if n in wanted or "*" in wanted}
        out = {p for n in mine for p in self.names[n]}
        if any(p.startswith(_HANDED) for p in out):
            with_roots = _by_name(self.tree, self.path, calls)
            out |= {p for n in mine for p in with_roots.get(n, ())}
        return {p for p in out if not p.startswith(_HANDED)}


def read(source: str, path: str) -> Helper | None:
    """The shared module at repository path ``path``, None when nothing in it scans."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    names = _by_name(tree, path, _any_call(tree))
    return Helper(path, tree, names) if names else None


def _any_call(tree: ast.Module) -> READS.Handed:
    """A call of each function that hands `_HANDED` for every parameter."""
    out: READS.Handed = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            spec = node.args
            params = [a.arg for a in (*spec.posonlyargs, *spec.args, *spec.kwonlyargs)]
            out.append((node.name, [(p, _HANDED) for p in params]))
    return out


def _by_name(tree: ast.Module, path: str, calls: READS.Handed) -> dict[str, tuple[str, ...]]:
    source = READS.Source(list(ast.walk(tree)), path, calls)
    scans: dict[str, set[str]] = {}
    uses: dict[str, set[str]] = {}
    for top in tree.body:
        inside = list(ast.walk(top))
        wide = source.wide(inside)
        for name in _defined(top):
            scans.setdefault(name, set()).update(wide)
            uses.setdefault(name, set()).update(n.id for n in inside if isinstance(n, ast.Name))
    grew = True
    while grew:  # each pass adds a pattern to a name or ends: bounded by names times patterns
        grew = False
        for name, used in uses.items():
            more = set().union(*(scans[u] for u in used if u in scans)) - scans[name]
            scans[name] |= more
            grew = grew or bool(more)
    return {name: tuple(sorted(found)) for name, found in scans.items() if found}


def _defined(top: ast.stmt) -> list[str]:
    """The names a top-level statement defines."""
    if isinstance(top, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
        return [top.name]
    targets = top.targets if isinstance(top, ast.Assign) else [getattr(top, "target", None)]
    return [t.id for t in targets if isinstance(t, ast.Name)]
