"""Where a test run's time goes: `pytest -p tests._duration_plugin --duration-report`.

Prints, and writes as JSON (`--duration-json PATH` or `TEST_DURATION_JSON`), the slowest tests and
files (setup + call + teardown), the setup share, the `python -m ddflow` processes the tests
started and the `repo` fixtures built, per test and in total, xdist workers included. Only
processes the test process starts itself are counted, not those its children start.

Budgets are read from `[tool.ddflow-tests]` of the root `pyproject.toml` (`wall_s`, `per_test_s`,
`max_starts`, `top`), each overridden by `TEST_BUDGET_<NAME>`; one over its limit is said, and
fails the run only with `--duration-enforce`. Without `--duration-report` nothing is touched.
"""

from __future__ import annotations

import itertools
import json
import os
import subprocess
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


def _starts_ddflow(args: object) -> bool:
    words = [str(a) for a in args] if isinstance(args, (list, tuple)) else []
    return any(a == "-m" and b == "ddflow" for a, b in itertools.pairwise(words))


class Profile:
    """The hooks of one enabled run: counting where tests run, adding up where reports arrive."""

    def __init__(self, config: pytest.Config) -> None:
        self.config, self.began = config, time.monotonic()
        self.starts = self.repos = 0
        self.tests: dict[str, dict] = {}
        self.over: list[dict] = []
        popen, profile = subprocess.Popen.__init__, self

        def counted(proc, args, *rest, **kwargs):
            profile.starts += _starts_ddflow(args)
            popen(proc, args, *rest, **kwargs)

        self._popen, subprocess.Popen.__init__ = popen, counted

    def pytest_unconfigure(self) -> None:
        subprocess.Popen.__init__ = self._popen

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_protocol(self, item: pytest.Item):
        self.starts = self.repos = 0
        return (yield)

    def pytest_fixture_setup(self, fixturedef) -> None:
        self.repos += fixturedef.argname == "repo"

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_teardown(self, item: pytest.Item) -> None:
        self._item = item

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

    @pytest.hookimpl(wrapper=True)
    def pytest_sessionfinish(self, session: pytest.Session):
        data = self.report()
        self.over, self.data = data["over_budget"], data
        path = self.config.getoption("duration_json") or os.environ.get("TEST_DURATION_JSON")
        if path:
            Path(path).write_text(json.dumps(data, indent=2), encoding="utf-8")
        result = yield
        if self.over and self.config.getoption("duration_enforce") and not session.exitstatus:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
        return result

    def pytest_terminal_summary(self, terminalreporter) -> None:
        data, say = self.data, terminalreporter.write_line
        terminalreporter.section("duration report")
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
