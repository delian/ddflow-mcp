"""What a test file is called, in the conventions of pytest, Jest/Vitest and Go."""

from __future__ import annotations

import re
from collections.abc import Sequence
from fnmatch import fnmatchcase
from pathlib import PurePosixPath

_TEST_FILE = re.compile(
    r"(?:^|/)(?:test_[^/]*\.py|[^/]*_test\.py|[^/]*\.(?:test|spec)\.[cm]?[jt]sx?|[^/]*_test\.go)$"
)


def is_test_file(path: str, testpaths: Sequence[str] = ()) -> bool:
    """Whether ``path`` is called like a test. ``testpaths`` is where the project says pytest's
    tests are (`pyproject.testpaths`): a Python file outside them is a product module with a
    test's name (`adapters/test_runner.py`). Go and Jest tests live beside the code, so it says
    nothing about them; none declared, the name alone decides."""
    if not _TEST_FILE.search(path):
        return False
    if not testpaths or not path.endswith(".py"):
        return True
    at = [path, *(str(d) for d in PurePosixPath(path).parents)]
    return any(fnmatchcase(p, pattern) for pattern in testpaths for p in at)
