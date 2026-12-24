"""A regression test that landed AFTER the fix it guards (Bebd0a49eab).

`bug fixed --landed <fix>` runs the test on the fix and on its first parent. A test written later is in
neither, so the run found nothing and the close was refused, although the test proves the fix as well as
one that came with it. Here the test files come from a later commit of the base and are placed on both
trees. The SAME files go on both: what differs between the two runs is then the fix and nothing else, so
a failure before and a pass after belong to it.

The fewest files first: the named test files alone, and only when that settles nothing, with the helpers
they import and the `conftest.py` above them. What was placed, and from which commit, is in the evidence.
A run in which no test ran settles nothing: it is `could-not-run`, never a pass and never a failure.
"""

from __future__ import annotations

import shutil
from collections.abc import Callable, Iterator
from pathlib import Path, PurePosixPath
from typing import Any

from ..testreach import imports
from .regression_run import NO_TEST_RAN
from .regression_testfix import (
    REGRESSION_COULD_NOT_RUN,
    REGRESSION_FAILS_ON_FIX,
    REGRESSION_PASSES_ON_PREFIX,
    REGRESSION_VERIFIED,
    VERIFIED_BY_MUTATION,
)

Verdict = tuple[str, dict[str, Any]]
#: The verdicts that end the search for enough files.
_SETTLED = (REGRESSION_VERIFIED, VERIFIED_BY_MUTATION, REGRESSION_PASSES_ON_PREFIX)


def place_tests(source: Path, target: Path, files: list[str]) -> None:
    """Copy ``files`` (paths below both trees) from ``source`` over ``target``."""
    for rel in files:
        dst = target / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / rel, dst)


def _imported(tree: Path, rel: str) -> Iterator[str]:
    """The Python files beside or above ``rel`` in ``tree`` that it imports. pytest puts a test's own
    directory on ``sys.path``, so ``import helpers`` there means the file next to it; a dotted name is
    read from the root of the tree."""
    here = PurePosixPath(rel).parent
    try:
        names = imports(rel, (tree / rel).read_text(encoding="utf-8"))
    except (OSError, SyntaxError, ValueError):
        return
    for name in sorted(names):
        path = PurePosixPath(*name.split(".")).with_suffix(".py")
        for home in (here, *here.parents) if "." not in name else (PurePosixPath(),):
            if (tree / home / path).is_file():
                yield str(home / path)
                break


def tests_support(tree: Path, tests: list[str], is_test_file: Callable[[str], bool]) -> list[str]:
    """The files of ``tree`` the test files ``tests`` run with: what they import among the test files,
    and what those import, and the `conftest.py` of each directory above them. Never a file of the
    project's own code: placing one would bring a later repair to both trees."""
    seen, todo = set(tests), list(tests)
    for rel in tests:
        for folder in PurePosixPath(rel).parents:
            conftest = str(folder / "conftest.py")
            if (tree / conftest).is_file() and conftest not in seen:
                seen.add(conftest)
                todo.append(conftest)
    while todo:
        for rel in _imported(tree, todo.pop()):
            if rel not in seen and is_test_file(rel):
                seen.add(rel)
                todo.append(rel)
    return sorted(seen)


def verify_with_later_tests(
    source: Path,
    tests_from: str,
    files: list[str],
    is_test_file: Callable[[str], bool],
    check: Callable[[list[str]], Verdict],
) -> Verdict:
    """The verdict of ``check(placed)``, a run of the whole comparison with ``placed`` on both trees, for
    the fewest files of ``source`` (a checkout of the commit ``tests_from``) that settle it."""
    absent = [rel for rel in files if not (source / rel).is_file()]
    if absent:
        return REGRESSION_COULD_NOT_RUN, {
            "reason": f"{', '.join(absent)} is neither on the landing nor on the base's head "
            f"({tests_from[:12]}), so there is no test to run"
        }
    tried = [sorted(files)]
    if (wider := tests_support(source, sorted(files), is_test_file)) != tried[0]:
        tried.append(wider)
    status, ev = REGRESSION_COULD_NOT_RUN, {}
    for placed in tried:
        status, ev = check(placed)
        ev = {**ev, "tests_from": tests_from, "tests_placed": placed}
        if status in _SETTLED:
            break
    if status == REGRESSION_FAILS_ON_FIX and ev.get("fix_exit") in NO_TEST_RAN:
        return REGRESSION_COULD_NOT_RUN, {**ev, "reason": f"no test ran: {ev.get('reason', '')}"}
    return status, ev
