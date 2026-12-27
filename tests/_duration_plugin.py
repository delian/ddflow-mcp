"""Where a test run's time goes: `pytest -p tests._duration_plugin --duration-report`.

Prints, and writes as JSON (`--duration-json PATH` or `TEST_DURATION_JSON`), the slowest tests and
files (setup + call + teardown), the setup share, the `python -m ddflow` processes the tests
started and the `repo` fixtures built, per test and in total, xdist workers included. Only
processes the test process starts itself are counted, not those its children start.

Budgets are read from `[tool.ddflow-tests]` of the root `pyproject.toml` (`wall_s`, `per_test_s`,
`max_starts`, `top`), each overridden by `TEST_BUDGET_<NAME>`; one over its limit is said, and
fails the run only with `--duration-enforce`. Without `--duration-report` nothing is touched.

Ports and adapters: test tooling, outside the product's layers. It takes pytest's hooks, the
process boundary (`subprocess.Popen`), the environment, the clock and two files directly, and
adds no port.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import tomllib
from pathlib import Path

import pytest

_BUDGETS = ("wall_s", "per_test_s", "max_starts")


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("duration report")
    group.addoption("--duration-report", action="store_true", help="say where the time went")
    group.addoption("--duration-json", default="", help="also write the report to this file")
    group.addoption("--duration-enforce", action="store_true", help="fail on a budget over")


#: Interpreter switches that take no value and leave `-m` to run its module.
_SWITCHES = frozenset(("-B", "-E", "-I", "-O", "-OO", "-P", "-S", "-s", "-u", "-q"))


#: A python interpreter's file name (not `python3-config`).
_PYTHON = re.compile(r"python(\d+(\.\d+)?)?(\.exe)?")


def _starts_ddflow(args: object) -> bool:
    """Whether this argument vector is a launch the suite makes: the `ddflow` program, or a
    python given only `_SWITCHES` and then `-m ddflow`. Python's command line is not parsed: a
    launch written any other way is not counted, and nothing that is no launch is."""
    if not isinstance(args, (list, tuple)) or not args:
        return False
    words = [str(a) for a in args]
    program = Path(words[0]).name
    if program == "ddflow":
        return True
    at = next((i for i, w in enumerate(words[1:], 1) if w not in _SWITCHES), len(words))
    return bool(_PYTHON.fullmatch(program)) and words[at : at + 2] == ["-m", "ddflow"]


class Profile:
    """The hooks of one enabled run: counting where tests run, adding up where reports arrive."""

    def __init__(self, config: pytest.Config) -> None:
        self.config, self.began = config, time.monotonic()
        self.starts = self.repos = 0
        self.tests: dict[str, dict] = {}
        popen, profile, lock = subprocess.Popen.__init__, self, threading.Lock()

        def counted(proc, args, *rest, **kwargs):
            popen(proc, args, *rest, **kwargs)
            # Only a process that did start, and only when `args` says what it runs.
            if _starts_ddflow(args) and not (kwargs.get("executable") or kwargs.get("shell")):
                with lock:  # tests start processes from threads
                    profile.starts += 1

        self._popen, subprocess.Popen.__init__ = popen, counted

    def pytest_unconfigure(self) -> None:
        subprocess.Popen.__init__ = self._popen

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_protocol(self, item: pytest.Item):
        self.starts = self.repos = 0
        return (yield)

    @pytest.hookimpl(wrapper=True)
    def pytest_fixture_setup(self, fixturedef):
        built = yield  # raises when the fixture failed: that one was not built
        self.repos += fixturedef.argname == "repo"
        return built

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_makereport(self, item: pytest.Item, call):
        # The teardown report is the last: it carries the test's counts to the controller.
        if call.when == "teardown":
            item.user_properties.append(("ddflow_counts", [self.starts, self.repos]))
        return (yield)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        row = self.tests.setdefault(
            report.nodeid,
            {"id": report.nodeid, "seconds": 0.0, "setup": 0.0, "ddflow_starts": 0, "repos": 0},
        )
        row["seconds"] += report.duration
        if report.when == "setup":
            row["setup"] += report.duration
        if report.when == "teardown":
            for name, value in report.user_properties:
                if name == "ddflow_counts":
                    row["ddflow_starts"], row["repos"] = value

    def _budgets(self) -> dict[str, float]:
        try:
            with (self.config.rootpath / "pyproject.toml").open("rb") as fh:
                table = tomllib.load(fh).get("tool", {}).get("ddflow-tests", {})
        except (OSError, tomllib.TOMLDecodeError):
            table = {}
        for name in (*_BUDGETS, "top"):
            if value := os.environ.get(f"TEST_BUDGET_{name.upper()}"):
                table[name] = float(value)
        return table

    def report(self) -> dict:
        budgets = self._budgets()
        top = int(budgets.get("top", 20))
        rows = sorted(self.tests.values(), key=lambda r: -r["seconds"])
        files: dict[str, float] = {}
        for row in rows:
            name = row["id"].partition("::")[0]
            files[name] = files.get(name, 0.0) + row["seconds"]
        total = sum(files.values())
        data = {
            "wall_s": round(time.monotonic() - self.began, 3),
            "tests_run": len(rows),
            "test_seconds": round(total, 3),
            "setup_share": round(sum(r["setup"] for r in rows) / total, 3) if total else 0.0,
            "ddflow_starts": sum(r["ddflow_starts"] for r in rows),
            "repo_fixtures": sum(r["repos"] for r in rows),
            "tests": [{**r, "seconds": round(r["seconds"], 3)} for r in rows[:top]],
            "files": [
                {"file": f, "seconds": round(s, 3)}
                for f, s in sorted(files.items(), key=lambda kv: -kv[1])[:top]
            ],
        }
        slowest = rows[0]["seconds"] if rows else 0.0
        measured = {
            "wall_s": data["wall_s"],
            "per_test_s": slowest,
            "max_starts": data["ddflow_starts"],
        }
        data["over_budget"] = [
            {"budget": n, "limit": budgets[n], "measured": round(measured[n], 3)}
            for n in _BUDGETS
            if n in budgets and measured[n] > budgets[n]
        ]
        return data

    @pytest.hookimpl(wrapper=True, tryfirst=True)
    def pytest_sessionfinish(self, session: pytest.Session):
        result = yield  # everyone else's end of session is part of the wall time
        if hasattr(self.config, "workerinput"):  # an xdist worker: the controller reports
            return result
        self.data = self.report()
        path = self.config.getoption("duration_json") or os.environ.get("TEST_DURATION_JSON")
        if path:
            Path(path).write_text(json.dumps(self.data, indent=2), encoding="utf-8")
        over = self.data["over_budget"]
        if over and self.config.getoption("duration_enforce") and not session.exitstatus:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
        self._say()
        return result

    def _say(self) -> None:
        reporter = self.config.pluginmanager.get_plugin("terminalreporter")
        if reporter is None:
            return
        data, say = self.data, reporter.write_line
        reporter.section("duration report")
        say(
            f"{data['tests_run']} tests, {data['test_seconds']}s in them, "
            f"setup share {data['setup_share']:.0%}, wall {data['wall_s']}s"
        )
        say(f"ddflow starts: {data['ddflow_starts']}, repo fixtures: {data['repo_fixtures']}")
        for row in data["files"]:
            say(f"  file {row['seconds']:>9.2f}s {row['file']}")
        for row in data["tests"]:
            say(f"  test {row['seconds']:>9.2f}s {row['ddflow_starts']:>4} starts {row['id']}")
        for over in data["over_budget"]:
            say(f"over budget: {over['budget']} {over['measured']} > {over['limit']}")


@pytest.hookimpl(trylast=True)
def pytest_configure(config: pytest.Config) -> None:
    if config.getoption("duration_report"):
        config.pluginmanager.register(Profile(config), "duration-profile")
