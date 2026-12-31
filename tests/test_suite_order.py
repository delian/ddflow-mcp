"""A full run starts its longest tests first, on different workers (TS-suite-long-tests-first)."""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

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
    assert sorted(got) == sorted(ids), "each test once"


def test_tests_that_share_a_setup_stay_together_behind_the_long_one():
    """A module fixture of 250 s was built once for each worker its five tests were dealt to
    (B-long-tests-first-splits-a-shared-setup)."""
    ids = _ids(40)
    dear = frozenset({"tests/test_a.py::clean"})
    shared = {ids[i]: dear for i in (7, 20, 31)} | {ids[5]: frozenset({"tests/test_a.py::cheap"})}
    got = SO.dealt(ids, [ids[39], ids[20], ids[31]], 4, shared)
    assert sorted(got) == sorted(ids)
    blocks = _blocks(got, 4)
    assert blocks[0][:3] == [ids[20], ids[7], ids[31]], "the listed one, then who shares with it"
    assert blocks[1][0] == ids[39], "a test on its own goes to a worker without a group"
    assert not {ids[20], ids[7], ids[31]} & {*blocks[1], *blocks[2], *blocks[3]}


def _cut(got: list[str], workers: int, groups: list[list[str]]) -> list[list[str]]:
    """The ``groups`` whose tests are not all in one block."""
    blocks = [set(b) for b in _blocks(got, workers)]
    return [g for g in groups if not any(b.issuperset(g) for b in blocks)]


@pytest.mark.parametrize(
    ("tests", "workers", "groups"),
    [
        (10, 2, [[1, 2], [6, 7, 8]]),
        (6, 2, [[4, 5]]),
        (40, 4, [[3, 9, 12, 20], [5, 6], [7, 30, 31, 32, 33, 34], [38, 39]]),
        (12, 3, [[0, 5], [1, 6], [2, 7, 8, 9]]),
        (10, 2, [[0, 1, 2, 3], [4, 5, 6], [7, 8]]),  # the third goes to the next block
    ],
)
def test_no_listed_group_is_cut_while_a_block_has_room(tests, workers, groups):
    """Also when all tests are listed, and when the group does not fit into the block whose turn it is."""
    ids = _ids(tests)
    shared = {ids[i]: frozenset({f"f::{n}"}) for n, group in enumerate(groups) for i in group}
    for long in (ids, [ids[g[0]] for g in groups], [ids[g[-1]] for g in groups][::-1]):
        got = SO.dealt(ids, long, workers, shared)
        assert sorted(got) == sorted(ids)
        assert not _cut(got, workers, [[ids[i] for i in g] for g in groups])


def test_a_group_is_moved_whole_or_not_at_all():
    ids = _ids(12)
    shared = {one: frozenset({"tests/test_a.py::clean"}) for one in ids[4:9]}
    assert SO.dealt(ids, [ids[8]], 3, shared) == ids, "five do not fit into a block of four"
    got = SO.dealt(ids, [ids[8], ids[0]], 2, shared)
    assert _blocks(got, 2)[0] == [ids[8], *ids[4:8], ids[1]] and _blocks(got, 2)[1][0] == ids[0]


@pytest.fixture(scope="module")
def dear():
    return 1


@pytest.fixture
def through(dear):
    return dear


def test_what_a_test_shares_is_read_from_pytest(request, through, tmp_path_factory):
    """Also what it asks for through another fixture; not one of the whole session, nor the module
    fixtures `conftest.py` gives to every test."""
    assert SO.shared_setup(request.node) == {f"{Path(__file__).relative_to(ROOT)}::dear"}


@pytest.mark.usefixtures("dear")
def test_what_a_mark_asks_for_is_shared_too(request):
    assert len(SO.shared_setup(request.node)) == 1


class _Item:
    def __init__(self, nodeid: str) -> None:
        self.nodeid = nodeid
        self._fixtureinfo = SimpleNamespace(name2fixturedefs={}, argnames=())

    def iter_markers(self, _name: str) -> list:
        return []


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


def _tests_of(source: str) -> set[str]:
    """The ids, without the file, of the functions a test module defines, in classes or not."""
    found = set()
    todo: list[tuple[str, ast.AST]] = [("", ast.parse(source))]
    while todo:
        prefix, at = todo.pop()
        for node in ast.iter_child_nodes(at):
            if isinstance(node, ast.ClassDef):
                todo.append((f"{prefix}{node.name}::", node))
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                found.add(prefix + node.name)
            else:  # an `if` or a `try` around it
                todo.append((prefix, node))
    return found


def test_a_listed_test_is_looked_up_with_its_class():
    source = "class TestB:\n    def test_a(self): pass\nif 1:\n    def test_c(): pass\n"
    assert _tests_of(source) == {"TestB::test_a", "test_c"}


def test_the_hook_keeps_the_tests_of_a_shared_setup_together(monkeypatch):
    monkeypatch.setenv(SO.FAILED_FIRST, "")
    items = [_Item(i) for i in _ids(SO.WHOLE_RUN)]
    using = [items[10], items[5000], items[-1]]
    for item in using:
        found = {"clean": [SimpleNamespace(scope="module", argnames=())]}
        item._fixtureinfo = SimpleNamespace(name2fixturedefs=found, argnames=("clean",))
    monkeypatch.setattr(SO, "long_tests", lambda: [items[-1].nodeid])
    last = items[-1]
    SO.pytest_collection_modifyitems(_Config(4), items)
    assert items[:3] == [last, using[0], using[1]] and len(items) == SO.WHOLE_RUN


def test_every_listed_test_exists():
    """A renamed test would silently start last again."""
    listed = [one.partition("::") for one in SO.long_tests()]
    files = {file for file, _, _ in listed}
    there = {f: _tests_of((ROOT / f).read_text("utf-8")) for f in files if (ROOT / f).is_file()}
    gone = [f"{f}::{name}" for f, _, name in listed if name not in there.get(f, ())]
    assert listed and not gone, f"rename or remove them in {SO.LIST.name}: {gone}"


def test_the_suite_loads_it(request):
    assert request.config.pluginmanager.has_plugin("_suite_order")
