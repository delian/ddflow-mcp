"""How much of the workers' time of a whole run was no test, and where it went.

On 2026-12-30 the tests of a full run explained 1269 of its 1626 seconds. Each xdist worker notes
when it had collected, when its first test began and its last ended, and the seconds of its tests;
the controller prints the split, as means over the workers, in one line for the run's record.
`_suite_order` registers this for every run on workers.

Ports and adapters: test tooling; it takes pytest's hooks and the clock.
"""

from __future__ import annotations

import json
from time import time as _clock  # the function itself: a test may patch `time.time`
from typing import Any

import pytest

#: The line `ddflow ci run` keeps in its record (`ci_run.conditions.stages.*.measured`).
MARK = "ddflow-measure: "
_STARTED = "worker_times_started"
_TOLD = "worker_times"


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


def read(line: str) -> dict[str, float]:
    return json.loads(line.removeprefix(MARK))


class WorkerTimes:
    """Registered in the controller and in each worker."""

    def __init__(self, config: Any) -> None:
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

    def pytest_sessionfinish(self) -> None:
        if self.output is not None:
            self.output[_TOLD] = self.at

    # -- the controller

    @pytest.hookimpl(optionalhook=True)
    def pytest_configure_node(self, node: Any) -> None:
        node.workerinput[_STARTED] = self.began

    @pytest.hookimpl(optionalhook=True)
    def pytest_testnodedown(self, node: Any) -> None:
        if told := getattr(node, "workeroutput", {}).get(_TOLD):
            self.workers.append(told)

    def pytest_terminal_summary(self, terminalreporter: Any) -> None:
        if got := split(self.workers, self._now()):
            told = {name: round(value, 1) for name, value in got.items()}
            terminalreporter.write_line(MARK + json.dumps(told))
