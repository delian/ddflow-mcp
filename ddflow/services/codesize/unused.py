"""Code nothing reaches: modules, functions, classes and settings.

Reachability, not grep: it starts at what a person or a harness runs (the console scripts,
`__main__` modules, `scripts/`, and names held in the package's data files) and follows
names and module loads from there, so a function mentioned only by dead code is dead too.
Not seen: methods, names built at run time beyond an f-string's head, and callers outside
this repository. Every finding is a candidate to read before it is removed.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field

from . import refs as R


@dataclass(frozen=True)
class Finding:
    kind: str  # "module" | "function" | "setting"
    path: str
    line: int
    name: str
    size: int
    #: Mentioned by name in the tests: it is tested but nothing runs it.
    tested: bool = False


@dataclass
class _Walk:
    modules: dict[str, R.Module]
    names: set[str] = field(default_factory=set)
    prefixes: set[str] = field(default_factory=set)
    loaded: set[str] = field(default_factory=set)
    live: set[tuple[str, int]] = field(default_factory=set)
    queue: list[R.Refs] = field(default_factory=list)
    aliases: dict[str, set[str]] = field(default_factory=dict)

    def load(self, name: str) -> None:
        parts = name.split(".")
        for i in range(1, len(parts) + 1):
            prefix = ".".join(parts[:i])
            module = self.modules.get(prefix)
            if module and prefix not in self.loaded:
                self.loaded.add(prefix)
                self.queue.append(module.body)

    def take(self, refs: R.Refs) -> None:
        self.names |= refs.names
        for name in refs.names & self.aliases.keys():
            self.names |= self.aliases[name]
        self.prefixes |= refs.prefixes
        for name in refs.modules:
            self.load(name)
        for package in refs.packages:
            for name in [n for n in self.modules if n.startswith(package + ".")]:
                self.load(name)

    def _wanted(self, definition: R.Definition) -> bool:
        name = definition.name
        return (
            definition.registered
            or name.startswith(("__", "pytest_"))  # hooks are called by name
            or name in self.names
            or any(name.startswith(p) for p in self.prefixes)
        )

    def run(self) -> None:
        """Follow references until nothing new becomes reachable."""
        while True:
            while self.queue:
                self.take(self.queue.pop())
            found = [
                (name, d)
                for name in self.loaded
                for d in self.modules[name].definitions
                if (name, d.line) not in self.live and self._wanted(d)
            ]
            if not found:
                return
            for name, d in found:
                self.live.add((name, d.line))
                self.queue.append(d.refs)


def analyse(
    sources: dict[str, str], outside: dict[str, str], data: dict[str, str], entries: list[str]
) -> tuple[dict[str, R.Module], set[str], set[tuple[str, int]], set[str]]:
    """(modules, loaded module names, live definitions, name prefixes). ``sources`` are the package's
    `.py` files, ``outside`` Python that runs it (`scripts/`), ``data`` its other files,
    ``entries`` the console scripts (`module:function`, as pyproject.toml lists them)."""
    known = frozenset(R.module_name(p) for p in sources)
    modules = {m.name: m for m in (R.parse(p, t, known) for p, t in sources.items())}
    walk = _Walk(modules)
    for module in modules.values():
        for alias, name in module.aliases.items():
            walk.aliases.setdefault(alias, set()).add(name)
    for entry in entries:
        module, _, target = entry.partition("[")[0].partition(":")  # `[extra]`s name no code
        walk.load(module.strip())
        walk.names.update(re.findall(r"\w+", target))
    for name in modules:
        if name.endswith("__main__"):
            walk.load(name)
    for path, text in outside.items():
        walk.queue += [R.parse(path, text, known).body]
        walk.queue += [d.refs for d in R.parse(path, text, known).definitions]
    for text in data.values():
        found = set(re.findall(r"[A-Za-z_][A-Za-z0-9_.]*", text))
        walk.names |= {w.rpartition(".")[2] for w in found}
        for word in found:
            if word.startswith("ddflow."):
                walk.load(word)
    walk.run()
    return modules, walk.loaded, walk.live, walk.prefixes


def settings(sources: dict[str, str]) -> list[tuple[str, int, str]]:
    """(path, line, name) of every `name: T = knob(...)` of the config sections."""
    out = []
    for path, text in sources.items():
        if "knob(" not in text:
            continue
        for node in ast.walk(ast.parse(text, path)):
            if (
                isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and isinstance(node.value, ast.Call)
                and getattr(node.value.func, "id", "") == "knob"
            ):
                out.append((path, node.lineno, node.target.id))
    return out


def report(
    sources: dict[str, str],
    outside: dict[str, str],
    data: dict[str, str],
    tests: dict[str, str],
    entries: list[str],
) -> list[Finding]:
    """What nothing reaches, the biggest first."""
    modules, loaded, live, prefixes = analyse(sources, outside, data, entries)
    mentioned: set[str] = set()
    for text in tests.values():
        mentioned.update(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", text))
    out = []
    known = frozenset(modules)
    read: set[str] = set()  # names live code mentions; a data file naming a knob reads nothing
    for path, text in outside.items():
        script = R.parse(path, text, known)
        read |= script.body.names.union(*(d.refs.names for d in script.definitions))
    for name, module in modules.items():
        stem = name.rpartition(".")[2]
        if name not in loaded:
            out.append(Finding("module", module.path, 1, name, module.size, stem in mentioned))
            continue
        read |= module.body.names
        for d in module.definitions:
            if (name, d.line) in live:
                read |= d.refs.names
            else:
                out.append(
                    Finding("function", module.path, d.line, d.name, d.size, d.name in mentioned)
                )
    for path, line, knob in settings(sources):
        if knob not in read and not any(knob.startswith(p) for p in prefixes):
            out.append(Finding("setting", path, line, knob, 0, knob in mentioned))
    return sorted(out, key=lambda f: (f.kind, -f.size, f.path, f.line))
