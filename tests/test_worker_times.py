"""A whole run on workers says how much of their time was no test (fix-B-long-tests-first-splits-a-shared-setup)."""

from __future__ import annotations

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
