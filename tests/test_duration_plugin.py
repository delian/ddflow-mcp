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
from _duration_plugin import _starts_ddflow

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
    (tmp_path / "ddflow").mkdir(exist_ok=True)
    (tmp_path / "ddflow" / "__init__.py").write_text("")
    (tmp_path / "ddflow" / "__main__.py").write_text("")
    (tmp_path / "test_slow.py").write_text(SLOW)
    (tmp_path / "test_other.py").write_text(OTHER)
    (tmp_path / "pyproject.toml").write_text(f"[tool.pytest.ini_options]\n{budgets}")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "TEST_BUDGET_"))}
    env.pop("TEST_DURATION_JSON", None)
    env["PYTHONPATH"] = os.pathsep.join([str(tmp_path), str(HERE)])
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
    assert total >= 0.9 and 0 < data["setup_share"] < 1, data
    setup = sum(t["setup"] for t in data["tests"])
    assert data["setup_share"] == pytest.approx(setup / data["test_seconds"], abs=0.01), data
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


def test_without_the_option_the_plugin_does_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTEST_ADDOPTS", "--duration-report")  # the outer run's, not ours
    (tmp_path / "test_other.py").write_text(OTHER)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env["PYTHONPATH"] = str(HERE)
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "_duration_plugin", str(tmp_path)],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env=env,
    )
    assert done.returncode == 0 and "ddflow starts" not in done.stdout, done.stdout


@pytest.mark.parametrize(
    "args,counted",
    [
        (["/usr/bin/python3", "-m", "ddflow", "list"], True),
        (["python", "-I", "-P", "-m", "ddflow"], True),
        (["python", "-W", "error", "-m", "ddflow"], False),
        (["python", "-", "-m", "ddflow"], False),
        (["python", "--bogus", "-m", "ddflow"], False),
        (["python", "--help-all", "-m", "ddflow"], False),
        (["python", "-cpass", "-m", "ddflow"], False),
        (["/usr/bin/python3-config", "-m", "ddflow"], False),
        (["/usr/bin/python3.12", "-m", "ddflow"], True),
        (["/x/.ddflow/local/bin/ddflow", "brief"], True),
        (["python", "-m", "pytest", "-m", "ddflow"], False),
        (["python", "-c", "pass", "-m", "ddflow"], False),
        (["python", "tool.py", "-m", "ddflow"], False),
        (["git", "-m", "ddflow"], False),
        ("python -m ddflow", False),
        (["python", "--check-hash-based-pycs", "always", "-m", "ddflow"], False),
        (["python", "--version", "-m", "ddflow"], False),
        (["python", "-V", "-m", "ddflow"], False),
        (["python", "-h", "-m", "ddflow"], False),
    ],
)
def test_only_a_ddflow_launch_is_counted(args, counted):
    assert _starts_ddflow(args) is counted, args


HOSTILE = """
import subprocess, sys
import pytest

@pytest.fixture
def repo():
    raise RuntimeError("no repo")

def test_a_launch_that_fails_is_no_start():
    with pytest.raises(FileNotFoundError):
        subprocess.Popen(["/no/such/python", "-m", "ddflow"])

def test_a_fixture_that_fails_is_not_built(repo):
    pass
"""


def test_what_did_not_happen_is_not_counted(tmp_path):
    (tmp_path / "test_hostile.py").write_text(HOSTILE)
    _, data = _session(tmp_path, "-k", "not_counted_never or no_start or not_built")
    assert data["ddflow_starts"] == 0 and data["repo_fixtures"] == 0, data


def test_only_the_controller_writes_the_report(tmp_path):
    """A worker writing the same file would leave its own part there."""
    spy = tmp_path / "spy.py"
    spy.write_text(
        "import pathlib\n"
        "real = pathlib.Path.write_text\n"
        "def write_text(self, *a, **k):\n"
        "    if self.name == 'profile.json':\n"
        "        with open(self.parent / 'writes', 'a') as fh: fh.write('w')\n"
        "    return real(self, *a, **k)\n"
        "pathlib.Path.write_text = write_text\n"
    )
    done, data = _session(tmp_path, "-n", "2", "-p", "spy")
    assert done.returncode == 0 and data["tests_run"] == 3, done.stdout + done.stderr
    assert (tmp_path / "writes").read_text() == "w"


def test_the_wall_time_covers_the_end_of_the_session(tmp_path):
    (tmp_path / "late.py").write_text(
        "import time\ndef pytest_sessionfinish():\n    time.sleep(1.5)\n"
    )
    _, data = _session(tmp_path, "-p", "late")
    assert data["wall_s"] >= 1.5, data["wall_s"]


SHARED = """
import pytest

@pytest.fixture(scope="session")
def repo():
    pass

def test_one(repo):
    pass

def test_two(repo):
    pass
"""


def test_a_fixture_served_from_the_cache_is_not_counted_as_built(tmp_path):
    (tmp_path / "test_shared.py").write_text(SHARED)
    _, data = _session(tmp_path, "-k", "test_one or test_two")
    assert data["repo_fixtures"] == 1, data


ODD = """
import subprocess, sys, threading

def test_another_program_under_that_name():
    subprocess.run(["ddflow"], executable=sys.executable, input=b"", check=False)
    subprocess.run("true", shell=True, check=True)

def test_starts_from_threads():
    def go():
        for _ in range(3):
            subprocess.run([sys.executable, "-m", "ddflow"], check=True)

    threads = [threading.Thread(target=go) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
"""


def test_another_executable_is_not_a_start_and_threads_lose_none(tmp_path):
    (tmp_path / "test_odd.py").write_text(ODD)
    done, data = _session(tmp_path, "-k", "under_that_name or from_threads")
    by_id = {t["id"].rsplit("::", 1)[1]: t["ddflow_starts"] for t in data["tests"]}
    assert by_id == {"test_another_program_under_that_name": 0, "test_starts_from_threads": 18}, (
        by_id
    )
