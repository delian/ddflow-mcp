"""A folder of tests is read once, however many of its files the command line names
(TS-collect-selected).

For every FILE among its arguments pytest collects the folder of that file anew, so that a file named
twice can run twice (`_pytest.main.Session.collect`): 448 names meant 448 walks of 2,250 files and a
node for each, 83 CPU seconds in every xdist worker. Here a folder remembers what its first walk gave.
All the rest is pytest's own work: which arguments match what, the order, the errors, what a name
outweighs. The command line stays as it is.

Not under `--keep-duplicates`, the one case that needs a second node for the same file. A folder with
an `__init__.py` is a package, not a plain folder, and is collected as before. To go without:
`-p no:_collect_selected`.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

import pytest


class Dir(pytest.Dir):
    """A plain folder whose content is collected once. Named as pytest's own, which reports show."""

    _content: list[pytest.Item | pytest.Collector] | None = None

    def collect(self) -> Iterable[pytest.Item | pytest.Collector]:
        if self._content is None:
            self._content = list(super().collect())
        return self._content


def pytest_collect_directory(path: Path, parent: pytest.Collector) -> pytest.Collector | None:
    """Asked before pytest's own hook (it was registered first) and after a project's conftest."""
    if parent.config.getoption("keepduplicates", False) or (path / "__init__.py").is_file():
        return None
    return Dir.from_parent(parent, path=path)
