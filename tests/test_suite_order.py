"""A full run starts its longest tests first, on different workers (TS-suite-long-tests-first)."""

from __future__ import annotations

import ast
from pathlib import Path

import _suite_order as SO
import pytest

ROOT = Path(__file__).resolve().parents[1]


def _blocks(order: list[str], workers: int) -> list[list[str]]:
    """What xdist's `worksteal` first gives each worker."""
    out, at = [], 0
    for n in range(workers):
        size = (len(order) - at) // (workers - n)
        out.append(order[at : at + size])
        at += size
    return out


def _ids(n: int) -> list[str]:
    return [f"tests/test_a.py::test_{i}" for i in range(n)]


@pytest.mark.parametrize(("tests", "workers"), [(100, 4), (103, 4), (97, 8), (50, 1)])
@pytest.mark.parametrize("longs", [0, 1, 3, 9])
def test_the_order_holds_each_test_once_and_deals_the_long_ones(tests, workers, longs):
    ids = _ids(tests)
    long = ids[len(ids) - longs :][::-1]  # the last ones, the longest first
    got = SO.dealt(ids, long, workers)
    assert sorted(got) == sorted(ids) and len(got) == len(ids)
    blocks = _blocks(got, workers)
    for n, one in enumerate(long):
        block = next(b for b in blocks if one in b)
        assert block.index(one) == n // workers, "behind no test that is not long"
    assert len({next(i for i, b in enumerate(blocks) if x in b) for x in long}) == min(
        longs, workers
    )
    assert [x for x in got if x not in long] == [x for x in ids if x not in long], "in their order"


def test_more_long_tests_than_a_block_holds_lose_none():
    ids = _ids(10)
    assert sorted(SO.dealt(ids, ids, 4)) == sorted(ids)
    assert sorted(SO.dealt(ids, ids[:9], 9)) == sorted(ids)


def test_a_listed_test_means_all_its_cases():
    ids = [*_ids(6), "tests/test_b.py::test_c[x]", "tests/test_b.py::test_c[y::z]"]
    got = SO.dealt(ids, ["tests/test_b.py::test_c", "tests/gone.py::test_gone"], 2)
    assert {b[0] for b in _blocks(got, 2)} == set(ids[6:])


class _Item:
    def __init__(self, nodeid: str) -> None:
        self.nodeid = nodeid


class _Config:
    def __init__(self, workers: int) -> None:
        if workers:
            self.workerinput = {"workercount": workers}


@pytest.mark.parametrize(
    ("tests", "workers", "failed_first", "moved"),
    [
        (SO.WHOLE_RUN, 4, "", True),
        (SO.WHOLE_RUN - 1, 4, "", False),
        (SO.WHOLE_RUN, 0, "", False),
        (SO.WHOLE_RUN, 4, "/a/plan.json", False),
    ],
    ids=["whole run", "some tests", "no workers", "a run that puts its failed tests first"],
)
def test_only_a_whole_run_on_workers_is_reordered(monkeypatch, tests, workers, failed_first, moved):
    monkeypatch.setenv(SO.FAILED_FIRST, failed_first)
    items = [_Item(i) for i in _ids(tests)]
    last = items[-1]
    monkeypatch.setattr(SO, "long_tests", lambda: [last.nodeid])
    SO.pytest_collection_modifyitems(_Config(workers), items)
    assert (items[0] is last) is moved and len(items) == tests


def test_every_listed_test_exists():
    """A renamed test would silently start last again."""
    names: dict[str, set[str]] = {}
    gone = []
    for one in SO.long_tests():
        file, _, name = one.partition("::")
        if file not in names:
            path = ROOT / file
            tree = ast.parse(path.read_text("utf-8")) if path.is_file() else ast.Module([], [])
            names[file] = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        if name.rpartition("::")[2] not in names[file]:
            gone.append(one)
    assert SO.long_tests() and not gone, f"rename or remove them in {SO.LIST.name}: {gone}"


def test_the_suite_loads_it(request):
    assert request.config.pluginmanager.has_plugin("_suite_order")
