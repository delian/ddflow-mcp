"""Start the longest tests of a full run first, each on another worker (TS-suite-long-tests-first).

Loaded as a plugin by the root ``conftest.py``. xdist's ``worksteal`` first cuts the collection into
one consecutive block for each worker. In the order of the file names the long upgrade and write
tests come last, so a full run ended with minutes in which a few workers finished them. The tests
listed in ``long_tests.txt`` are dealt over the fronts of the blocks; all others keep their order,
so the tests of a file still share its fixtures. Sorting everything by length would not help: one
block would hold all the long ones (R-suite-long-first-dealt).

The list is committed, not read from this machine's timings: each worker must find the same order.

Ports and adapters: the environment through `ddflow.adapters.env`; the list is read with pathlib.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from ddflow.adapters.env import DEFAULT as ENV

#: Test ids without their parameters, the longest first: those measured at 60 s or more.
LIST = Path(__file__).with_name("long_tests.txt")
#: A run of fewer tests is a selection: it keeps its order.
WHOLE_RUN = 10_000
#: Set by ddflow for a run that puts its failed tests first (`ci.failed_first`): that order stands.
FAILED_FIRST = "DDFLOW_FAILED_FIRST_FILE"


def long_tests() -> list[str]:
    return LIST.read_text("utf-8").split()


def _order(ids: list[str], long: list[str], workers: int) -> list[int]:
    """The indexes of ``ids`` in run order."""
    rank = {one: n for n, one in enumerate(long)}
    first = [i for i, one in enumerate(ids) if one.partition("[")[0] in rank]
    first.sort(key=lambda i: rank[ids[i].partition("[")[0]])
    moved = set(first)
    rest = iter([i for i in range(len(ids)) if i not in moved])
    out: list[int] = []
    for n in range(workers):
        size = (len(ids) - len(out)) // (workers - n)
        front = first[n::workers][:size]
        moved.difference_update(front)
        out += [*front, *(i for _, i in zip(range(size - len(front)), rest, strict=False))]
    return [*out, *(i for i in first if i in moved), *rest]


def dealt(ids: list[str], long: list[str], workers: int) -> list[str]:
    """``ids`` with the ``long`` ones at the fronts of the blocks xdist gives ``workers``."""
    return [ids[i] for i in _order(ids, long, workers)]


@pytest.hookimpl(trylast=True)  # after `-m` and `-k` have taken theirs out
def pytest_collection_modifyitems(config: Any, items: list[Any]) -> None:
    workers = int(getattr(config, "workerinput", {}).get("workercount", 0))
    if not workers or len(items) < WHOLE_RUN or ENV.get(FAILED_FIRST):
        return
    items[:] = [items[i] for i in _order([i.nodeid for i in items], long_tests(), workers)]
