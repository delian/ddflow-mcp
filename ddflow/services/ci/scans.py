"""Which tests scan a whole top directory of the tree, and for which change (B0653773d7c).

Such a test imports nothing a change touches, so no closure selects it, and one too slow for the
guard tier and never declared a tree guard ran in no selected ci: main went red with every gate
passed. Here every one is found from its source, so none has to be listed by hand: a pattern of
`testscope_reads.TestReads.scans`, its own or that of a shared helper module whose scanning
function it calls. `ci.guards` runs the ones a change wakes. Nothing here runs a test.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path, PurePosixPath

from ..testreach import read_text_or_empty
from ..testselect import is_test_file
from . import testscope_reads as READS

#: A scanner no selected run takes, with why: ``SLOW_SCAN = "reason"`` at module level. The gate
#: evidence names it whenever a change would have woken it.
SLOW_DECLARATION = re.compile(
    r"""^SLOW_SCAN\s*(?::[^=\n]*)?=\s*\(?\s*["'](?P<why>[^"'\n]+)""", re.M
)
_SCAN_CALLS = frozenset({"glob", "rglob", "walk"})


def slow_reason(tree: Path, test: str) -> str:
    """Why ``test`` declares itself out of the selected runs ("" when it does not)."""
    found = SLOW_DECLARATION.search(read_text_or_empty(Path(tree) / test))
    return found["why"] if found else ""


def scanners(
    tree: Path, tests: list[str], index: dict[str, READS.TestReads]
) -> dict[str, tuple[str, ...]]:
    """Each of ``tests`` that scans, with the patterns it scans (``index``: `READS.build`)."""
    out = {t: index[t].scans for t in tests if index[t].scans}
    for helper, (names, patterns) in _helpers(Path(tree), tests).items():
        for test in tests:
            if _calls(read_text_or_empty(Path(tree) / test), helper, names):
                out[test] = tuple(sorted({*out.get(test, ()), *patterns}))
    return out


def _helpers(tree: Path, tests: list[str]) -> dict[str, tuple[set[str], tuple[str, ...]]]:
    """Module name -> (the names that scan when used, the patterns) of each shared test module that
    is no test itself. The whole file's patterns stand for each of its scanning names."""
    out: dict[str, tuple[set[str], tuple[str, ...]]] = {}
    homes = sorted({str(PurePosixPath(t).parent) for t in tests})
    for path in sorted({p for home in homes for p in (tree / home).glob("*.py")}):
        rel = path.relative_to(tree).as_posix()
        if is_test_file(rel):
            continue
        source = read_text_or_empty(path)
        if not any(f"{call}(" in source for call in _SCAN_CALLS):
            continue
        if patterns := READS.reads_of(source, rel).scans:
            out[path.stem] = (_scanning_names(ast.parse(source)), patterns)
    return out


def _scanning_names(module: ast.Module) -> set[str]:
    """The top-level names whose definition scans, itself or through another of them."""
    uses: dict[str, set[str]] = {}
    found: set[str] = set()
    for node in module.body:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            names = {node.name}
        elif isinstance(node, ast.Assign):
            names = {t.id for t in node.targets if isinstance(t, ast.Name)}
        else:
            continue
        inside = list(ast.walk(node))
        for name in names:
            uses[name] = {n.id for n in inside if isinstance(n, ast.Name)}
        if any(isinstance(n, ast.Attribute) and n.attr in _SCAN_CALLS for n in inside):
            found |= names
    while more := {name for name, used in uses.items() if name not in found and used & found}:
        found |= more
    return found


def _calls(source: str, helper: str, names: set[str]) -> bool:
    """Whether ``source`` imports one of ``names`` from the module ``helper``, or the module and
    uses one of them."""
    if helper not in source:
        return False
    try:
        nodes = list(ast.walk(ast.parse(source)))
    except (SyntaxError, ValueError):
        return False
    if any(isinstance(n, ast.ImportFrom) and _takes(n, helper, names) for n in nodes):
        return True
    imports = [n for n in nodes if isinstance(n, ast.Import | ast.ImportFrom)]
    aliases = {a.asname or a.name for n in imports for a in n.names if a.name == helper}
    used = {n.value for n in nodes if isinstance(n, ast.Attribute) and n.attr in names}
    return any(isinstance(base, ast.Name) and base.id in aliases for base in used)


def _takes(node: ast.ImportFrom, helper: str, names: set[str]) -> bool:
    """``from helper import name`` of one of ``names``, or of everything."""
    if (node.module or "").rpartition(".")[2] != helper:
        return False
    return any(a.name in names or a.name == "*" for a in node.names)
