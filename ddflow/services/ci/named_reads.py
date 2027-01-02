"""The tests that ask for a packaged data file by its bare name (B-selector-misses-prompt-by-name).

`resolve("review_user")` reads `templates/prompts/review_user.md`, and no path in the test's source
says so, so `testscope_reads` cannot link the two. What can be seen without running anything is the
name: a string literal that is exactly the stem of the changed file."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from pathlib import Path, PurePosixPath

from ..testreach import read_text_or_empty


def _packaged(tree: Path, path: str) -> bool:
    """Data inside a Python package. A document is read by its path, a module is imported."""
    above = PurePosixPath(path).parents[:-1]  # the root is no package, whatever it holds
    return not path.endswith(".py") and any((tree / d / "__init__.py").is_file() for d in above)


def named(
    tree: Path, changed: Iterable[str], sources: Mapping[str, str], limit: int
) -> dict[str, str]:
    """Test -> why, for each test of ``sources`` that holds the stem of a changed data file as a
    whole literal. More than ``limit`` of them (`[gates].unit_tests_name_max_tests`): then it is a
    word and not a name, as for a changed identifier."""
    out: dict[str, str] = {}
    for path in changed:
        stem = PurePosixPath(path).stem
        if not _packaged(Path(tree), path):
            continue
        literal = re.compile(rf"(['\"]){re.escape(stem)}\1")
        hits = [t for t, text in sources.items() if stem in text and literal.search(text)]
        if len(hits) <= limit:
            out.update({t: f"asks for {path} by its name" for t in hits if t not in out})
    return out


def in_tree(tree: Path, changed: Iterable[str], tests: Iterable[str], limit: int) -> dict[str, str]:
    """`named` over the test files of ``tree``, which are read only when packaged data changed."""
    data = [c for c in changed if _packaged(Path(tree), c)]
    sources = {t: read_text_or_empty(Path(tree) / t) for t in tests} if data else {}
    return named(tree, data, sources, limit)
