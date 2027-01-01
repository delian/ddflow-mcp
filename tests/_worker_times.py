"""How much of the workers' time of a whole run was no test, and where it went.

On 2026-12-30 the tests of a full run explained 1269 of its 1626 seconds. Each xdist worker notes
when it had collected, when its first test began and its last ended, and the seconds of its tests;
the controller prints the split, as means over the workers, in one line for the run's record, and in
another what the end of the run waited for; a whole run also names the long tests its list misses.
`_suite_order` registers this for every run on workers.

Ports and adapters: test tooling; it takes pytest's hooks and the clock.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from time import time as _clock  # the function itself: a test may patch `time.time`
from typing import Any

import pytest

#: The line `ddflow ci run` keeps in its record (`ci_run.conditions.stages.*.measured`).
MARK = "ddflow-measure: "
END = "end of the run: "
UNLISTED = "long tests not in long_tests.txt: "
#: A test with a case of this many seconds belongs to the list a whole run starts with.
LONG_S = 40.0
#: So many tests are named in a line.
NAMED = 20
_STARTED = "worker_times_started"
_TOLD = "worker_times"
_TESTS = "worker_times_tests"


def split(workers: list[dict[str, float]], wall: float) -> dict[str, float]:
    """What the ``wall`` seconds of a run went to, as means over its ``workers``; the parts add up
    to it. A worker that ran no test waited for one to the end. {} without workers."""
    if not workers:
        return {}
    ran = [w for w in workers if w["last"]]
    idle = [w for w in workers if not w["last"]]
    waited = [w["first"] - w["collected"] for w in ran] + [wall - w["collected"] for w in idle]
    sums = {
        "collecting_s": sum(w["collected"] for w in workers),
        "until_first_test_s": sum(waited),
        "in_tests_s": sum(w["busy"] for w in ran),
        "between_tests_s": sum(w["last"] - w["first"] - w["busy"] for w in ran),
        "after_last_test_s": sum(wall - w["last"] for w in ran),
    }
    return {
        "workers": len(workers),
        "wall_s": wall,
        **{part: seconds / len(workers) for part, seconds in sums.items()},
    }


#: Test id -> (its seconds, when it ended), by the clock of its worker as all that is compared here.
Tests = Mapping[str, tuple[float, float]]


def _longest(seconds: Mapping[str, float]) -> dict[str, float]:
    return dict(sorted(seconds.items(), key=lambda kv: -kv[1])[:NAMED])


def end(workers: list[dict[str, float]], tests: Tests, wall: float) -> dict[str, Any]:
    """What the run waited for from when its first worker had no test left: the tests that ended
    since, and the clean-up after the last of them. {} when no worker ran a test."""
    done = [w["last"] for w in workers if w["last"]]
    if not done:
        return {}
    late = {one: seconds for one, (seconds, at) in tests.items() if at > min(done)}
    return {
        "first_worker_done_s": min(done),
        "last_test_ended_s": max(done),
        "after_it_s": wall - max(done),
        "ended_since": len(late),
        "longest_of_them": _longest(late),
    }


def unlisted(tests: Tests, listed: Iterable[str]) -> dict[str, float]:
    """The tests with a case of `LONG_S` or more that ``listed`` does not name, with the seconds of
    their longest case."""
    known, found = set(listed), {}
    for one, (seconds, _at) in tests.items():
        name = one.partition("[")[0]
        if seconds >= LONG_S and name not in known:
            found[name] = max(seconds, found.get(name, 0.0))
    return found


def _round(value: Any) -> Any:
    if isinstance(value, dict):
        return {name: _round(one) for name, one in value.items()}
    return round(value, 1)


def read(line: str) -> dict[str, float]:
    return json.loads(line.removeprefix(MARK))


class WorkerTimes:
    """Registered in the controller and in each worker."""

    def __init__(self, config: Any, listed: Iterable[str] = (), whole: int = 0) -> None:
        #: What a run of ``whole`` tests or more starts with; () = held to no list.
        self.listed, self.whole = tuple(listed), whole
        self.tests: dict[str, tuple[float, float]] = {}
        #: In the controller: the tests of all workers that came to their end.
        self.all: dict[str, tuple[float, float]] = {}
        self.output = getattr(config, "workeroutput", None)  # None in the controller
        began = getattr(config, "workerinput", {}).get(_STARTED)
        self.began = _clock() if began is None else began
        self.at = {"collected": 0.0, "first": 0.0, "last": 0.0, "busy": 0.0}
        self.workers: list[dict[str, float]] = []

    def _now(self) -> float:
        return _clock() - self.began

    # -- a worker

    def pytest_collection_finish(self) -> None:
        self.at["collected"] = self._now()

    def pytest_runtest_logstart(self) -> None:
        self.at["first"] = self.at["first"] or self._now()

    def pytest_runtest_logreport(self, report: Any) -> None:
        self.at["busy"] += report.duration
        self.at["last"] = self._now()
        before = self.tests.get(report.nodeid, (0.0, 0.0))[0]
        self.tests[report.nodeid] = (before + report.duration, self.at["last"])

    def pytest_sessionfinish(self) -> None:
        if self.output is not None:
            self.output[_TOLD] = self.at
            self.output[_TESTS] = {one: list(it) for one, it in self.tests.items()}

    # -- the controller

    @pytest.hookimpl(optionalhook=True)
    def pytest_configure_node(self, node: Any) -> None:
        node.workerinput[_STARTED] = self.began

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: Any) -> None:
        output = getattr(node, "workeroutput", {})
        if told := output.get(_TOLD):
            self.workers.append(told)
            self.all |= {one: (took, at) for one, (took, at) in output[_TESTS].items()}

    def pytest_terminal_summary(self, terminalreporter: Any) -> None:
        wall = self._now()
        held = self.listed and len(self.all) >= self.whole
        missing = unlisted(self.all, self.listed) if held else {}
        for mark, got in (
            (MARK, split(self.workers, wall)),
            (END, end(self.workers, self.all, wall)),
            (UNLISTED, missing and {"tests": len(missing), "longest": _longest(missing)}),
        ):
            if got:
                terminalreporter.write_line(mark + json.dumps(_round(got)))
