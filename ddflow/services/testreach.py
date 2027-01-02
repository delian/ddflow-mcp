"""The Python import graph behind `testselect`: who imports a changed module, how near, and
through which hubs the walk refuses to continue (B4067086b6b).

A change reaches a test through an import. Not every import is evidence: a module that
nearly everything imports (the config loader, the data model, the event log) makes any
module IT imports "reach" nearly every test -- `config_sections/gates.py` selected 182 of
660 test files, `core/handlers/gates.py` 215, though only a handful exercise either. So an
edge is weighted by where it leads:

* a test importing the changed module DIRECTLY is evidence, always taken (hop 1);
* a test two hops away is evidence only when the module between is not a HUB (hop 2) --
  the walk is cut at a hub, and the cut is reported so nobody mistakes it for a pass;
* a changed module that IS a hub reaches everything by construction: the caller runs the
  whole suite then (`hubs_touched`), because no cheaper answer keeps recall.

A hub is a module imported by at least ``hub_importers`` distinct files of the repository
(0 = no hubs), a fact of the graph rather than a list that goes stale.
"""

from __future__ import annotations

import ast
import json
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from ..core.digest import content_digest
from ..core.gcpause import paused
from ..infra.tomlcfg import atomic_write

#: Where `build` keeps what each file imports, in the checkout's git-ignored local layer.
GRAPH_CACHE = Path(".ddflow") / "local" / "cache" / "test-reach.json"


def read_text_or_empty(path: Path) -> str:
    """The text of ``path`` (undecodable bytes replaced), or "" when it cannot be read: the one
    spelling of "read it, or treat it as naming nothing" the selection modules share."""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def module_name(path: str) -> str:
    """``pkg/sub/mod.py`` -> ``pkg.sub.mod``; a package's ``__init__.py`` is the package;
    a ``src/`` layout's prefix is not part of the name."""
    parts = list(PurePosixPath(path).with_suffix("").parts)
    if parts and parts[0] == "src":
        parts = parts[1:]
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _statements(body: list[ast.stmt]) -> Iterator[ast.stmt]:
    """Every statement under ``body``, nested ones included, expressions skipped: an import
    is a statement, and walking each expression of 1,200 files made the graph take seconds."""
    for node in body:
        yield node
        for field_ in ("body", "orelse", "finalbody"):
            sub = getattr(node, field_, None)
            if isinstance(sub, list):
                yield from _statements(sub)
        for part in (*getattr(node, "handlers", ()), *getattr(node, "cases", ())):
            yield from _statements(part.body)


def imports(path: str, source: str) -> set[str]:
    """Absolute dotted names ``path`` imports, relative imports resolved."""
    return _imports(path, ast.parse(source, filename=path))


def _imports(path: str, tree: ast.Module) -> set[str]:
    out: set[str] = set()
    for node in _statements(tree.body):
        if isinstance(node, ast.Import):
            out.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            target = _from_target(path, node)
            if target:
                out.add(target)
            # `from pkg import mod` imports the MODULE when `mod` is one.
            out.update(f"{target}.{a.name}" if target else a.name for a in node.names)
    return out


def _from_target(path: str, node: ast.ImportFrom) -> str:
    """The absolute module a ``from ... import`` statement of ``path`` names."""
    here = module_name(path).split(".")
    package = here if path.endswith("__init__.py") else here[:-1]
    if not node.level:
        return node.module or ""
    anchor = package[: len(package) - (node.level - 1)] if node.level > 1 else package
    return ".".join([*anchor, *([node.module] if node.module else [])])


def reexports(path: str, tree: ast.Module, resolve_: Callable[[str], str]) -> dict[str, set[str]]:
    """For a package ``__init__``: module -> the public names it re-exports from that module
    (``from .wait import wait, LIMIT as WAIT_LIMIT`` -> ``{wait: {wait, WAIT_LIMIT}}``)."""
    out: dict[str, set[str]] = {}
    for node in _statements(tree.body):
        if isinstance(node, ast.ImportFrom):
            target = _from_target(path, node)
            for a in node.names:
                sub = f"{target}.{a.name}" if target else a.name
                # `from . import wait` re-exports the MODULE `wait`, not a name of the package
                mod = sub if resolve_(sub) == sub else resolve_(target)
                if mod:
                    out.setdefault(mod, set()).add(a.asname or a.name)
    return out


def _dotted(node: ast.expr) -> str:
    """``a.b.c`` for a chain of names and attributes; "" for anything else."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    return ".".join([node.id, *reversed(parts)]) if isinstance(node, ast.Name) else ""


def facade_uses(path: str, tree: ast.Module, facades: set[str]) -> dict[str, set[str]]:
    """facade -> the names ``path`` takes from it: ``from facade import n``, and ``F.n`` where
    ``F`` is the facade imported whole (``import a.b``, ``from a import b as F``)."""
    spelled: dict[str, str] = {}  # how the file spells a facade -> the facade
    out: dict[str, set[str]] = {}
    for node in _statements(tree.body):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name in facades:
                    spelled[a.asname or a.name] = a.name
        elif isinstance(node, ast.ImportFrom):
            target = _from_target(path, node)
            for a in node.names:
                if f"{target}.{a.name}" in facades:
                    spelled[a.asname or a.name] = f"{target}.{a.name}"
                elif target in facades:
                    out.setdefault(target, set()).add(a.name)
    if spelled:
        for n in ast.walk(tree):
            if isinstance(n, ast.Attribute) and (fac := spelled.get(_dotted(n.value))):
                out.setdefault(fac, set()).add(n.attr)
    return out


def resolve(name: str, known: set[str]) -> str:
    """The longest known module that ``name`` is, or lies inside (``pkg.mod.func`` ->
    ``pkg.mod``); "" when it is not this repository's code."""
    parts = name.split(".")
    for n in range(len(parts), 0, -1):
        cand = ".".join(parts[:n])
        if cand in known:
            return cand
    return ""


def _bare_homes(py: list[str]) -> dict[tuple[str, str], str]:
    """(directory, stem) -> the module, for each .py file in a directory that is not a package:
    pytest puts such a directory on ``sys.path``, so a test says ``from _wait import x`` and
    ``import conftest`` and means ``tests/_wait.py`` and ``tests/conftest.py``."""
    packages = {str(PurePosixPath(p).parent) for p in py if PurePosixPath(p).name == "__init__.py"}
    return {
        (str(PurePosixPath(p).parent), PurePosixPath(p).stem): module_name(p)
        for p in py
        if str(PurePosixPath(p).parent) not in packages
    }


def _bare(name: str, importer: str, homes: dict[tuple[str, str], str]) -> str:
    """The module a bare ``name`` imported by ``importer`` is: a file of its own directory, or
    of one above it that is not a package. It comes BEFORE the repository's top-level modules:
    pytest puts the test's directory first on ``sys.path``, so ``tests/conftest.py`` wins over
    a root ``conftest.py`` and ``tests/queue.py`` over the library's."""
    if "." in name:  # `a.b` is a package's module; `from helpers import x` also names `helpers`
        return ""
    head = name
    for d in PurePosixPath(importer).parents:
        if mod := homes.get((str(d), head)):
            return mod
    return ""


class _Facts:
    """What each file imports and takes from the facades, kept by the digest of its source: an
    unchanged file is not parsed again. The kept entries hold for this module's own code and
    this set of facades only; a checkout with no local layer keeps nothing and gets none made."""

    def __init__(self, tree: Path, facades: set[str]) -> None:
        self.facades = facades
        local = tree / GRAPH_CACHE.parts[0] / GRAPH_CACHE.parts[1]
        self.file = tree / GRAPH_CACHE if local.is_dir() else None
        self.fresh: dict[str, list] = {}
        self.held: dict[str, list] = {}
        if self.file is None:
            self.key = ""
            return
        code = read_text_or_empty(Path(__file__))
        self.key = content_digest("\0".join((code, *sorted(facades))))
        try:
            raw = json.loads(self.file.read_text(encoding="utf-8"))
            self.held = dict(raw["entries"]) if raw["key"] == self.key else {}
        except (OSError, ValueError, TypeError, KeyError):
            self.held = {}

    def of(self, path: str, source: str) -> tuple[set[str], dict[str, set[str]]]:
        """(imports, facade uses) of ``path``; raises what `ast.parse` raises."""
        key = content_digest(f"{path}\0{source}")
        if kept := self.held.get(key):
            try:
                found, used = set(kept[0]), {f: set(n) for f, n in kept[1].items()}
            except (TypeError, IndexError, KeyError, AttributeError):
                pass  # a damaged entry costs one parse
            else:
                self.fresh[key] = kept
                return found, used
        parsed = ast.parse(source)
        found, used = _imports(path, parsed), facade_uses(path, parsed, self.facades)
        self.fresh[key] = [sorted(found), {f: sorted(n) for f, n in used.items()}]
        return found, used

    def keep(self) -> None:
        if self.file is None or self.fresh == self.held:
            return
        try:
            self.file.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(self.file, json.dumps({"key": self.key, "entries": self.fresh}))
        except OSError:
            pass  # a cache that cannot be written costs one parse next time


@dataclass
class Graph:
    """Module -> the files importing it, over the repository's own modules."""

    importers: dict[str, set[str]] = field(default_factory=dict)
    names: set[str] = field(default_factory=set)
    unparsed: list[str] = field(default_factory=list)  #: .py files that could not be read
    #: package `__init__` module -> {module behind it -> the names it re-exports from it}
    exports: dict[str, dict[str, set[str]]] = field(default_factory=dict)
    #: file -> {package `__init__` module it imports -> the names it takes from it}
    uses: dict[str, dict[str, set[str]]] = field(default_factory=dict)

    def hubs(self, threshold: int) -> dict[str, int]:
        """Module -> its importer count, for each imported by ``threshold`` files or more."""
        if threshold <= 0:
            return {}
        return {m: len(fs) for m, fs in self.importers.items() if len(fs) >= threshold}


def build(tree: Path, py: list[str], changed: list[str]) -> Graph:
    """The graph of ``py`` (every .py file of the tree). A deleted (or renamed-away)
    module is still a name its importers use -- and they are now broken, the tests most
    worth running -- so it resolves like a live one."""
    known = {module_name(p): p for p in py}
    gone = {module_name(c) for c in changed if c.endswith(".py") and c not in py}
    g = Graph(names=set(known) | gone)
    homes = _bare_homes(py)
    facades = {m for m, p in known.items() if p.endswith("__init__.py")}
    facts = _Facts(tree, facades)
    with paused():  # thousands of trees, none kept past its own turn (B8f77e6375f)
        for p in py:
            try:
                source = (tree / p).read_text(encoding="utf-8", errors="replace")
                found, used = facts.of(p, source)
            except (OSError, SyntaxError, ValueError):
                g.unparsed.append(p)
                continue
            for n in found:
                mod = _bare(n, p, homes) or resolve(n, g.names)
                if mod and known.get(mod) != p:
                    g.importers.setdefault(mod, set()).add(p)
            if p.endswith("__init__.py"):  # few, and what they re-export depends on the names
                parsed = ast.parse(source)
                g.exports[module_name(p)] = reexports(p, parsed, lambda n: resolve(n, g.names))
            if used:
                g.uses[p] = used
    facts.keep()
    return g


@dataclass
class Reach:
    """What the walk found: file -> (why, hops), and the hubs it would not walk through."""

    files: dict[str, tuple[str, int]] = field(default_factory=dict)
    cut_at: set[str] = field(default_factory=set)


def reach(g: Graph, changed: list[str], hubs: dict[str, int], max_hops: int = 2) -> Reach:
    """Every file within ``max_hops`` imports of a changed module (`[gates].unit_tests_max_hops`:
    the file imports the changed module (1), or imports a module that does (2); unbounded,
    the top layer a CLI or an MCP registry makes every test "reach" every module), breadth first so the
    reason names the nearest changed module and the path to it. The walk does not continue
    through a hub (recorded in ``cut_at``) nor through a package `__init__` re-exporting
    everything -- importing the facade is not evidence a test exercises what is behind it."""
    roots = [module_name(c) for c in changed if c.endswith(".py")]
    queue = deque((m, m, f"imports {m}", 1) for m in roots if m in g.names)
    seen: set[str] = {m for m, *_ in queue}
    out = Reach()
    while queue:
        mod, origin, why, hops = queue.popleft()
        for f in sorted(g.importers.get(mod, ())):
            fm = module_name(f)
            if f not in out.files or hops < out.files[f][1]:  # noted through a facade before
                out.files[f] = (why, hops)
            if f.endswith("__init__.py") and hops < max_hops:
                _through_facade(g, fm, mod, hops, out)
            if hops >= max_hops or fm in seen:
                continue
            if fm in hubs:
                out.cut_at.add(fm)
                continue
            if f.endswith("__init__.py"):
                continue
            seen.add(fm)
            queue.append((fm, origin, f"imports {fm}, which imports {origin}", hops + 1))
    return out


def _through_facade(g: Graph, facade: str, mod: str, hops: int, out: Reach) -> None:
    """The files importing the package ``facade`` AND spelling a name it re-exports from
    ``mod``: that is evidence they use ``mod`` (the walk through the whole facade is not --
    it raised a selection by 50 tests, Beb27076db4). They sit one hop further."""
    names = g.exports.get(facade, {}).get(mod, set())
    for t in sorted(g.importers.get(facade, ())):
        if t not in out.files and names & g.uses.get(t, {}).get(facade, set()):
            out.files[t] = (
                f"uses {', '.join(sorted(names & g.uses[t][facade]))} of {facade}, "
                f"which re-exports from {mod}",
                hops + 1,
            )


def hubs_touched(changed: list[str], hubs: dict[str, int]) -> list[str]:
    """The changed modules that are themselves hubs, with their importer counts."""
    return sorted(
        f"{m} ({hubs[m]} importing files)"
        for m in {module_name(c) for c in changed if c.endswith(".py")}
        if m in hubs
    )
