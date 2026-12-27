"""The duration profile (fix-test-duration-profile): `-p tests._duration_plugin
--duration-report` says which tests and files are slow, how much is setup, and how many
`python -m ddflow` processes and `repo` fixtures the run made, also as JSON.

GOVERNS: tests/_duration_plugin.py
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent

SLOW = """
import subprocess, sys, time
import pytest

@pytest.fixture
def repo():
    time.sleep(0.3)

def test_slowest(repo):
    time.sleep(0.4)
    for _ in range(2):
        subprocess.run([sys.executable, "-m", "ddflow", "--version"], capture_output=True)

def test_quick(repo):
    subprocess.run([sys.executable, "-c", "pass"])
"""
OTHER = """
def test_nothing():
    pass
"""


def _session(tmp_path: Path, *args: str, budgets: str = ""):
    (tmp_path / "test_slow.py").write_text(SLOW)
    (tmp_path / "test_other.py").write_text(OTHER)
    (tmp_path / "pyproject.toml").write_text(f"[tool.pytest.ini_options]\n{budgets}")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "TEST_BUDGET_"))}
    env.pop("TEST_DURATION_JSON", None)
    env["PYTHONPATH"] = os.pathsep.join([str(HERE), str(HERE.parent)])
    out = tmp_path / "profile.json"
    done = subprocess.run(
        [
            *(sys.executable, "-m", "pytest", "-q", "-p", "_duration_plugin"),
            *("-p", "no:cacheprovider", "--duration-report", "--duration-json", str(out)),
            *args,
            str(tmp_path),
        ],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=env,
    )
    return done, json.loads(out.read_text()) if out.is_file() else None


@pytest.mark.parametrize("workers", [(), ("-n", "2")], ids=["one-process", "xdist"])
def test_the_report_and_the_json_name_the_slow_ones_and_count_the_starts(tmp_path, workers):
    done, data = _session(tmp_path, *workers)
    assert done.returncode == 0, done.stdout + done.stderr
    assert data["tests"][0]["id"].endswith("test_slow.py::test_slowest"), data["tests"]
    assert data["files"][0]["file"].endswith("test_slow.py"), data["files"]
    total = data["files"][0]["seconds"]
    assert total >= 0.9 and 0.3 < data["setup_share"] < 0.9, data
    assert data["ddflow_starts"] == 2 and data["repo_fixtures"] == 2, data
    assert data["tests"][0]["ddflow_starts"] == 2, data["tests"][0]
    assert "test_slowest" in done.stdout and "ddflow starts: 2" in done.stdout, done.stdout


def test_a_budget_over_its_limit_is_said_and_fails_only_when_asked(tmp_path):
    budgets = "[tool.ddflow-tests]\nper_test_s = 0.2\nmax_starts = 1\n"
    done, data = _session(tmp_path, budgets=budgets)
    assert done.returncode == 0, done.stdout
    assert {o["budget"] for o in data["over_budget"]} == {"per_test_s", "max_starts"}, data
    assert "over budget" in done.stdout, done.stdout
    done, _ = _session(tmp_path, "--duration-enforce", budgets=budgets)
    assert done.returncode == 1, done.stdout


def test_without_the_option_the_plugin_does_nothing(tmp_path):
    (tmp_path / "test_other.py").write_text(OTHER)
    env = {**os.environ, "PYTHONPATH": str(HERE)}
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "_duration_plugin", str(tmp_path)],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=env,
    )
    assert done.returncode == 0 and "ddflow starts" not in done.stdout, done.stdout
