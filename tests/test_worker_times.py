"""A whole run on workers says how much of their time was no test (fix-B-long-tests-first-splits-a-shared-setup).

Ports and adapters: test tooling; the runs under test are started through pytest's `pytester`. Each
test that asks for the fixture `run` has a project already: the fixture writes its conftest and a
file of four tests before the test begins, so a test that writes no file of its own runs those four.
"""

from __future__ import annotations

import json
from pathlib import Path

import _worker_times as WT
import pytest

pytest_plugins = ("pytester",)
TESTS = Path(__file__).resolve().parent


def _worker(collected: float, first: float, last: float, busy: float) -> dict[str, float]:
    return {"collected": collected, "first": first, "last": last, "busy": busy}


def test_the_time_of_the_workers_is_split_into_what_it_went_to():
    workers = [_worker(10, 12, 90, 70), _worker(20, 22, 100, 78)]
    assert WT.split(workers, wall=104) == {
        "workers": 2,
        "wall_s": 104,
        "collecting_s": 15,
        "until_first_test_s": 2,
        "in_tests_s": 74,
        "between_tests_s": 4,
        "after_last_test_s": 9,
    }  # means over the workers: 15 + 2 + 74 + 4 + 9 = 104


def test_a_worker_that_ran_no_test_waited_all_the_time():
    got = WT.split([_worker(10, 0, 0, 0)], wall=50)
    assert got["collecting_s"] == 10 and got["until_first_test_s"] == 40
    assert got["in_tests_s"] == got["after_last_test_s"] == 0


def test_nothing_is_said_without_a_worker():
    assert WT.split([], wall=5) == {}


def test_the_end_of_a_run_names_the_tests_the_others_waited_for():
    """The mean time after a worker's last test does not say whether the others waited for a long
    test or everyone for the clean-up."""
    workers = [_worker(1, 2, 50, 40), _worker(1, 2, 90, 80), _worker(1, 0, 0, 0)]
    tests = {
        "a.py::its_last": (45.0, 50.0),
        "a.py::just_after": (0.2, 50.1),
        "a.py::t[1]": (60.0, 90.0),
        "a.py::t[2]": (3.0, 55.0),
    }
    assert WT.end(workers, tests, wall=104) == {
        "first_worker_done_s": 50,
        "last_test_ended_s": 90,
        "after_it_s": 14,
        "ended_since": 3,
        "longest_of_them": {"a.py::t[1]": 60.0, "a.py::t[2]": 3.0, "a.py::just_after": 0.2},
    }
    assert WT.end([_worker(1, 0, 0, 0)], {}, wall=5) == {}, "no worker ran a test"


def test_a_long_case_the_list_does_not_name_is_told_with_its_time():
    """By the case: the sum of 174 short ones is no long test."""
    tests = {
        "a.py::long": (41.0, 0),
        "a.py::edge": (40.0, 0),
        "a.py::under": (39.9, 0),
        "a.py::listed[x]": (90.0, 0),
        "a.py::many[x]": (39.0, 0),
        "a.py::many[y]": (39.0, 0),
        "a.py::one[x]": (40.0, 0),
        "a.py::one[y]": (70.0, 0),
    }
    assert WT.unlisted(tests, ["a.py::listed", "a.py::gone"]) == {
        "a.py::one": 70.0,
        "a.py::long": 41.0,
        "a.py::edge": 40.0,
    }


@pytest.fixture
def run(pytester):
    """Runs four tests of 0.3 s in a project whose conftest registers the plugin."""
    pytester.makeconftest(
        f"import sys\nsys.path.insert(0, {str(TESTS)!r})\nimport _worker_times\n"
        "def pytest_configure(config):\n"
        "    config.pluginmanager.register(_worker_times.WorkerTimes(config))\n"
    )
    pytester.makepyfile(
        "import time, pytest\n@pytest.mark.parametrize('n', range(4))\n"
        "def test_a(n): time.sleep(0.3)\n"
    )

    def start(*args):
        got = pytester.runpytest_subprocess("-p", "no:cacheprovider", *args)
        assert got.ret == 0
        return [line for line in got.outlines if line.startswith(WT.MARK)]

    return start


def test_a_run_on_workers_reports_the_split(run):
    (line,) = run("-n", "2")
    got = WT.read(line)
    assert got["workers"] == 2 and got["wall_s"] > got["collecting_s"] > 0
    parts = [seconds for part, seconds in got.items() if part not in ("workers", "wall_s")]
    assert len(parts) == 5 and abs(sum(parts) - got["wall_s"]) < 0.5
    assert got["in_tests_s"] >= 0.6, "four tests of 0.3 s on two workers"


def test_a_run_tells_of_its_end(pytester, run):
    """What holds in any order of the tests; which of them are named is
    `test_the_end_of_a_run_names_the_tests_the_others_waited_for`."""
    got = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-n", "2")
    assert got.ret == 0
    (line,) = [one for one in got.outlines if one.startswith(WT.END)]
    told = json.loads(line.removeprefix(WT.END))
    assert 0 < told["first_worker_done_s"] <= told["last_test_ended_s"] and told["after_it_s"] >= 0
    assert told["ended_since"] == len(told["longest_of_them"]) < 4, "one worker's last is not one"
    assert not [one for one in got.outlines if one.startswith(WT.UNLISTED)], "no list was given"


@pytest.mark.parametrize(("whole", "told"), [(5, True), (6, False)], ids=["whole", "some tests"])
def test_only_a_whole_run_names_what_its_list_misses(pytester, run, whole, told):
    pytester.makeconftest(
        f"import sys\nsys.path.insert(0, {str(TESTS)!r})\nimport _worker_times as WT\n"
        "WT.LONG_S = 1.0\n"
        "def pytest_configure(config):\n"
        f"    config.pluginmanager.register(WT.WorkerTimes(config, ['a.py::test_b'], {whole}))\n"
    )
    pytester.makepyfile(test_long="import time\ndef test_one(): time.sleep(1.2)\n")
    # ddflow's ci keeps its temp folder inside the project: pytest would take that for the root
    root = f"--rootdir={pytester.path}"
    got = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-n", "2", root)
    got.assert_outcomes(passed=5)
    assert got.ret == 0
    lines = [one for one in got.outlines if one.startswith(WT.UNLISTED)]
    assert bool(lines) is told
    if told:
        missing = json.loads(lines[0].removeprefix(WT.UNLISTED))
        assert missing["tests"] == 1 and missing["longest"]["test_long.py::test_one"] >= 1.2


def test_a_run_without_workers_says_nothing(run):
    assert run("-p", "no:xdist") == []


def test_a_test_that_patches_the_clock_does_not_stop_its_worker(pytester, run):
    """Its patch still holds when its result is reported (B3dee13fc00). The worker ended there: the
    run lost tests, and could exit 0 all the same."""
    pytester.makepyfile(
        test_clock="import time\n"
        "def no_clock(): raise AssertionError('the clock was read')\n"
        "def test_raises(monkeypatch): monkeypatch.setattr(time, 'time', no_clock)\n"
        "def test_stands(monkeypatch): monkeypatch.setattr(time, 'time', lambda: 0.0)\n"
    )
    got = pytester.runpytest_subprocess("-p", "no:cacheprovider", "-n", "2")
    got.assert_outcomes(passed=6)
    got.stdout.no_fnmatch_line("*INTERNALERROR*")
    (line,) = [one for one in got.outlines if one.startswith(WT.MARK)]
    split = WT.read(line)
    parts = [seconds for part, seconds in split.items() if part not in ("workers", "wall_s")]
    assert split["workers"] == 2 and min(parts) >= 0 and abs(sum(parts) - split["wall_s"]) < 0.5
