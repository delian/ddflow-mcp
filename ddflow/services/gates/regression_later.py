"""A regression test that landed AFTER the fix it guards (Bebd0a49eab).

`bug fixed --landed <fix>` runs the test on the fix and on its first parent. A test written later is in
neither, so the run found nothing and the close was refused, although the test proves the fix as well as
one that came with it. Here the test files come from a later commit of the base and are placed on both
trees. The SAME files go on both: what differs between the two runs is then the fix and nothing else, so
a failure before and a pass after belong to it.

The test must first PASS on the commit it comes from, in its real surroundings: one that its own
`conftest.py` skips there guards nothing, whatever it does elsewhere. (Not seen, here or for a test that
came with its fix: `collect_ignore`, which pytest sets aside for a file named on its command line.) Then the files it runs
with (the helpers it imports, the `conftest.py` above it) go on both trees with it, and that comparison
decides. Only when it cannot run, because a newer helper needs code the old commits do not have, are the
named files placed alone. What was placed, and from which commit, is in the evidence.
A run in which no test ran settles nothing: it is `could-not-run`, never a pass and never a failure.

Ports and adapters: no new port and no new adapter. This services module decides which files go on the
trees; it copies them through ``infra.fsio``. The scratch trees are ``services.ci.merge_tree``'s (the git
port) and the runs are ``runner.run_command_gate``'s (the process port), both handed in by `mutation`.
"""

from __future__ import annotations

import ast
from collections.abc import Callable, Iterator
from pathlib import Path, PurePosixPath
from typing import Any

from ...infra import fsio
from ..testreach import imports
from .regression_run import not_a_failure
from .regression_testfix import (
    REGRESSION_COULD_NOT_RUN,
    REGRESSION_FAILS_ON_FIX,
)

Verdict = tuple[str, dict[str, Any]]


def place_tests(source: Path, target: Path, files: list[str]) -> None:
    """Copy ``files`` (paths below both trees) from ``source`` over ``target``."""
    for rel in files:
        dst = target / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        fsio.copy_file(source / rel, dst)


def _imported(tree: Path, rel: str) -> Iterator[str]:
    """The Python files of ``tree`` that ``rel`` may import, a package by its `__init__.py`. Which
    directory pytest puts on ``sys.path`` depends on the packages around the test and on the import
    mode, so every directory from the test's own up to the root of the tree is looked in, and each file
    found counts: one too many is the same on both trees, one too few would differ between them."""
    here = PurePosixPath(rel).parent
    try:
        names = imports(rel, (tree / rel).read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError):
        return
    for name in sorted(names):
        path = PurePosixPath(*name.split("."))
        for home in (here, *here.parents):
            for found in (home / f"{path}.py", home / path / "__init__.py"):
                if (tree / found).is_file():
                    yield str(found)


def _texts(node: ast.AST) -> set[str]:
    return {
        n.value
        for n in ast.walk(node)
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and n.value
    }


def _named_folders(tree: Path, here: PurePosixPath, texts: set[str]) -> set[PurePosixPath]:
    """``here`` and the folders below it that ``texts`` spell, one part after the other: where
    `sys.path.insert(0, str(Path(__file__).parent / "lib" / "plugins"))` may point."""
    found, todo = {here}, [here]
    parts = [t for t in texts if t.isprintable() and not t.startswith(("/", ".")) and ".." not in t]
    while todo:
        home = todo.pop()
        for part in parts:
            if (below := home / part) not in found and (tree / below).is_dir():
                found.add(below)
                todo.append(below)
    return found


def _plugins(tree: Path, rel: str, homes: set[PurePosixPath]) -> Iterator[str]:
    """The files of the pytest plugins ``rel`` names as text in `pytest_plugins`, however it builds the
    value: beside it and above, in ``homes``, the folders of the test files found so far, and in a
    folder it may put on ``sys.path`` itself. Every file of the name counts, as for an import."""
    try:
        source = ast.parse((tree / rel).read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError):
        return
    names: set[str] = set()
    for node in ast.walk(source):
        if isinstance(node, ast.Assign | ast.AnnAssign | ast.AugAssign) and node.value:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id == "pytest_plugins" for t in targets):
                names |= _texts(node.value)
    if not names:
        return
    here = PurePosixPath(rel).parent
    where = {*here.parents, *homes, *_named_folders(tree, here, _texts(source))}
    for name in sorted(names):
        path = PurePosixPath(*name.split("."))
        for home in sorted(where):
            for found in (home / f"{path}.py", home / path / "__init__.py"):
                if (tree / found).is_file():
                    yield str(found)


def _around(tree: Path, rel: str) -> Iterator[str]:
    """What pytest and Python load before ``rel``: the `conftest.py` of each directory above it, and the
    `__init__.py` of each package it lies in."""
    in_package = True
    for folder in PurePosixPath(rel).parents:
        if (tree / folder / "conftest.py").is_file():
            yield str(folder / "conftest.py")
        in_package = in_package and (tree / folder / "__init__.py").is_file()
        if in_package:
            yield str(folder / "__init__.py")


def support_files(tree: Path, tests: list[str], is_test_file: Callable[[str], bool]) -> list[str]:
    """The files of ``tree`` the test files ``tests`` run with: what is loaded before them, what they
    import or name as a pytest plugin among the test files, and the same again for each of those. Never a file of the project's own
    code: placing one would bring a later repair to both trees."""
    seen, todo = set(tests), list(tests)
    while todo:
        rel = todo.pop()
        homes = {PurePosixPath(f).parent for f in seen}
        for found in (*_around(tree, rel), *_imported(tree, rel), *_plugins(tree, rel, homes)):
            if found not in seen and is_test_file(found):
                seen.add(found)
                todo.append(found)
    return sorted(seen)


def verify_with_later_tests(
    source: Path,
    tests_from: str,
    files: list[str],
    is_test_file: Callable[[str], bool],
    not_working: Callable[[Path], str],
    check: Callable[[list[str]], Verdict],
) -> Verdict:
    """The verdict of ``check(placed)``, a run of the whole comparison with ``placed`` on both trees.
    ``source`` is a checkout of the commit ``tests_from``; ``not_working(source)`` says why the tests do
    not pass there ("" when they do)."""
    absent = [rel for rel in files if not (source / rel).is_file()]
    if absent:
        return REGRESSION_COULD_NOT_RUN, {
            "reason": f"{', '.join(absent)} is neither on the landing nor on the base's head "
            f"({tests_from[:12]}), so there is no test to run"
        }
    if why := not_working(source):
        return REGRESSION_COULD_NOT_RUN, {"reason": why, "tests_from": tests_from}
    named = sorted(files)
    tries = [support_files(source, named, is_test_file)]
    if tries[0] != named:
        tries.append(named)
    status, ev = REGRESSION_COULD_NOT_RUN, {}
    for placed in tries:
        status, ev = check(placed)
        ev = {**ev, "tests_from": tests_from, "tests_placed": placed}
        run = {"exit": ev.get("fix_exit"), "summary": ev.get("fix_summary")}
        broke_off = not run["summary"] and placed != tries[-1]  # exit 1, and no verdict of any test
        if status == REGRESSION_FAILS_ON_FIX and (
            broke_off or not_a_failure(run, where="the fixed tree")
        ):
            status = REGRESSION_COULD_NOT_RUN
            ev["reason"] = f"no test ran to a verdict: {ev.get('reason', '')}"
        if status != REGRESSION_COULD_NOT_RUN or _was_skipped(ev):
            break
    return status, ev


def _was_skipped(ev: dict[str, Any]) -> bool:
    """Whether the last run of a comparison that settled nothing exited 0: its test was collected and
    skipped, which its own files decided. Fewer files would only take that decision away. The parent runs
    only after the fix has passed, so an outcome there is always the last one."""
    return (ev.get("prefix_outcome") or ev.get("fix_outcome")) == "passed"
