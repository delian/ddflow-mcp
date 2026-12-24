"""Which tests scan a whole top directory of the tree, and for which change (B0653773d7c).

Such a test imports nothing a change touches, so no closure selects it, and one too slow for the
guard tier and never declared a tree guard ran in no selected ci: main went red with every gate
passed. Here every one is found from its source, so none has to be listed by hand: a pattern of
`testscope_reads.TestReads.scans`, its own or that of a shared helper module whose scanning
function it calls. `ci.guards` runs the ones a change wakes. Nothing here runs a test.
"""

from __future__ import annotations

import ast
from pathlib import Path, PurePosixPath

from ..testreach import read_text_or_empty
from ..testselect import is_test_file
from . import testscope_reads as READS

#: A scanner no selected run takes, with why: ``SLOW_SCAN = "reason"`` at module level. The gate
#: evidence names it whenever a change would have woken it.
SLOW_DECLARATION = "SLOW_SCAN"
#: A module holding none of these words scans nothing; what does scan is for `READS` to say.
_SCAN_WORDS = ("glob", "walk", "ls-files", "grep")
#: Shared module (repository path) -> its scanning names -> what each scans.
Helpers = dict[str, dict[str, tuple[str, ...]]]


def slow_reason(tree: Path, test: str) -> str:
    """Why ``test`` declares itself out of the selected runs ("" when it does not)."""
    source = read_text_or_empty(Path(tree) / test)
    if SLOW_DECLARATION not in source:
        return ""
    try:
        body = ast.parse(source).body
    except (SyntaxError, ValueError):
        return ""
    for node in body:
        targets = node.targets if isinstance(node, ast.Assign) else [getattr(node, "target", None)]
        if any(isinstance(t, ast.Name) and t.id == SLOW_DECLARATION for t in targets):
            value = getattr(node, "value", None)
            if isinstance(value, ast.Constant) and isinstance(value.value, str):
                return value.value
    return ""


def scanners(
    tree: Path, tests: list[str], index: dict[str, READS.TestReads]
) -> dict[str, tuple[str, ...]]:
    """Each of ``tests`` that scans, with the patterns it scans (``index``: `READS.build`)."""
    out = {t: index[t].scans for t in tests if index[t].scans}
    helpers = _helpers(Path(tree), tests)
    for test in tests:
        source = read_text_or_empty(Path(tree) / test)
        near = [h for h in helpers if PurePosixPath(h).stem in source]
        if near and (found := _through(source, test, {h: helpers[h] for h in near})):
            out[test] = tuple(sorted({*out.get(test, ()), *found}))
    return out


def _helpers(tree: Path, tests: list[str]) -> Helpers:
    """The shared test modules, no tests themselves, that define a scanning name."""
    out: Helpers = {}
    tops = sorted({PurePosixPath(t).parts[0] for t in tests})  # a helper may lie anywhere in there
    for path in sorted(p for top in tops for p in (tree / top).rglob("*.py")):
        rel = path.relative_to(tree).as_posix()
        source = read_text_or_empty(path)
        if is_test_file(rel) or not any(word in source for word in _SCAN_WORDS):
            continue
        if names := READS.scans_by_name(source, rel):
            out[rel] = names
    return out


def _through(source: str, test: str, helpers: Helpers) -> set[str]:
    """The patterns ``test`` scans through the names it takes from ``helpers``: imported by name,
    or read from the imported module."""
    try:
        nodes = list(ast.walk(ast.parse(source)))
    except (SyntaxError, ValueError):
        return set()
    found: set[str] = set()
    modules: dict[str, list[str]] = {}  # the name a helper module has here -> the helpers it may be
    for node in nodes:
        if isinstance(node, ast.Import):
            for a in node.names:
                modules[a.asname or a.name] = _named(a.name, test, helpers)
        elif isinstance(node, ast.ImportFrom):
            for helper in _named(node.module or "", test, helpers):
                found |= _taken(helpers[helper], {a.name for a in node.names})
            for a in node.names:
                modules[a.asname or a.name] = _named(f"{node.module or ''}.{a.name}", test, helpers)
    for node in nodes:
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            for helper in modules.get(node.value.id, ()):
                found |= _taken(helpers[helper], {node.attr})
    return found


def _taken(names: dict[str, tuple[str, ...]], wanted: set[str]) -> set[str]:
    return {p for name, ps in names.items() if name in wanted or "*" in wanted for p in ps}


def _named(dotted: str, test: str, helpers: Helpers) -> list[str]:
    """The helpers the import ``dotted`` in ``test`` may mean: the one beside the test, as pytest
    puts its directory first, else every one the name fits (one test too many is the safe side)."""
    tail = dotted.strip(".").replace(".", "/") + ".py"
    fits = [h for h in helpers if h == tail or h.endswith("/" + tail)]
    beside = (PurePosixPath(test).parent / tail).as_posix()
    return [beside] if beside in fits else fits
