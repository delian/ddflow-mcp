"""Start the longest tests of a full run first, each on another worker (TS-suite-long-tests-first).

Loaded as a plugin by the root ``conftest.py``. xdist's ``worksteal`` first cuts the collection into
one consecutive block for each worker. In the order of the file names the long upgrade and write
tests come last, so a full run ended with minutes in which a few workers finished them. The tests
listed in ``long_tests.txt`` are dealt over the fronts of the blocks; all others keep their order,
so the tests of a file still share its fixtures, and those that share a setup with a listed one go
with it. Sorting everything by length would not help: one
block would hold all the long ones (R-suite-long-first-dealt).

The list is committed, not read from this machine's timings: each worker must find the same order.

Ports and adapters: the environment through `ddflow.adapters.env`; the list is read with pathlib.
"""

from __future__ import annotations

from collections.abc import Mapping
from itertools import islice
from pathlib import Path
from typing import Any

import pytest

from ddflow.adapters.env import DEFAULT as ENV

#: Test ids without their parameters, the longest first: those with a case of 40 s or more (the median
#: of the last five recorded runs, 2026-12-31). A whole run names the ones that are missing at its end
#: ("long tests not in long_tests.txt", `_worker_times`): add them here.
LIST = Path(__file__).with_name("long_tests.txt")
#: A run of fewer tests is a selection: it keeps its order.
WHOLE_RUN = 10_000
#: Set by ddflow for a run that puts its failed tests first (`ci.failed_first`): that order stands.
FAILED_FIRST = "DDFLOW_FAILED_FIRST_FILE"


def long_tests() -> list[str]:
    return LIST.read_text("utf-8").split()


#: What a test shares with others of its module: "file::fixture" names.
Shared = Mapping[str, frozenset[str]]


def shared_setup(item: Any) -> frozenset[str]:
    """The fixtures ``item`` asks for, itself or through another, that its module builds once for
    all of its tests on a worker: on several workers, each builds them again. Not the ones pytest
    gives to every test unasked."""
    defs = item._fixtureinfo.name2fixturedefs
    marks = item.iter_markers("usefixtures")
    asked = [*item._fixtureinfo.argnames, *(name for mark in marks for name in mark.args)]
    seen: set[str] = set()
    while asked:
        if (name := asked.pop()) not in seen and defs.get(name):
            seen.add(name)
            asked += defs[name][-1].argnames
    file = item.nodeid.partition("::")[0]
    return frozenset(f"{file}::{name}" for name in seen if defs[name][-1].scope == "module")


def _units(ids: list[str], long: list[str], shared: Shared) -> list[list[int]]:
    """The listed tests in the order of the list, each with those that share a setup with it."""
    rank = {one: n for n, one in enumerate(long)}
    first = [i for i, one in enumerate(ids) if one.partition("[")[0] in rank]
    first.sort(key=lambda i: rank[ids[i].partition("[")[0]])
    users: dict[str, list[int]] = {}
    for i, one in enumerate(ids):
        for setup in shared.get(one, ()):
            users.setdefault(setup, []).append(i)
    units: list[list[int]] = []
    taken: set[int] = set()
    for i in first:
        if i in taken:
            continue  # it goes with the group of a longer one
        with_it = {u for setup in shared.get(ids[i], ()) for u in users[setup]} - taken - {i}
        units.append([i, *sorted(with_it)])
        taken.update(units[-1])
    return units


def _order(
    ids: list[str], long: list[str], workers: int, shared: Shared | None = None
) -> list[int]:
    """The indexes of ``ids`` in run order. The groups are dealt before the single tests, the largest
    first, and one that does not fit into its worker's block goes to the next with room for it: cut
    in two, it would build its setup twice. One that fits into none stays where it was, as do the
    tests that share a setup with no listed test: a block may end within those, as in any order."""
    sizes: list[int] = []
    for n in range(workers):
        sizes.append((len(ids) - sum(sizes)) // (workers - n))  # as xdist cuts the blocks
    fronts: list[list[int]] = [[] for _ in sizes]
    for turn, unit in enumerate(sorted(_units(ids, long, shared or {}), key=len, reverse=True)):
        for n in range(turn, turn + workers):
            front = fronts[n % workers]
            if len(front) + len(unit) <= sizes[n % workers]:
                front += unit
                break
    moved = {i for front in fronts for i in front}
    rest = iter([i for i in range(len(ids)) if i not in moved])
    out: list[int] = []
    for front, size in zip(fronts, sizes, strict=True):
        out += [*front, *islice(rest, size - len(front))]
    return out


def dealt(ids: list[str], long: list[str], workers: int, shared: Shared | None = None) -> list[str]:
    """``ids`` with the ``long`` ones at the fronts of the blocks xdist gives ``workers``."""
    return [ids[i] for i in _order(ids, long, workers, shared)]


@pytest.hookimpl(trylast=True)  # after `-m` and `-k` have taken theirs out
def pytest_collection_modifyitems(config: Any, items: list[Any]) -> None:
    workers = int(getattr(config, "workerinput", {}).get("workercount", 0))
    if not workers or len(items) < WHOLE_RUN or ENV.get(FAILED_FIRST):
        return
    shared = {i.nodeid: setup for i in items if (setup := shared_setup(i))}
    items[:] = [items[i] for i in _order([i.nodeid for i in items], long_tests(), workers, shared)]


def pytest_configure(config: Any) -> None:
    """A run on workers also says where their time went (`_worker_times`)."""
    from _worker_times import WorkerTimes

    if hasattr(config, "workerinput") or getattr(config.option, "numprocesses", None):
        config.pluginmanager.register(WorkerTimes(config, long_tests(), WHOLE_RUN), "worker_times")
