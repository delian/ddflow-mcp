"""What a test file is called, in the conventions of pytest, Jest/Vitest and Go."""

from __future__ import annotations

import re

_TEST_FILE = re.compile(
    r"(?:^|/)(?:test_[^/]*\.py|[^/]*_test\.py|[^/]*\.(?:test|spec)\.[cm]?[jt]sx?|[^/]*_test\.go)$"
)


def is_test_file(path: str) -> bool:
    return bool(_TEST_FILE.search(path))
