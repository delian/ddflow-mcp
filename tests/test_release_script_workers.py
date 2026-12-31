"""The test step of `scripts/release.sh` (B-release-check-starts-192-workers).

It ran `pytest -n auto`: one worker per core, beside whatever else the host was running, so tests
that pass on a calm host failed after an hour. It now takes ddflow's worker count and suite slot,
and runs what failed once more, alone. Nothing here runs `release.sh`: the step is exercised on a
stand-in project.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

from ddflow.services import suitelock as SL

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "release_tests.py"

#: Fails the first time it runs and passes after: what load does to a timed test.
FLAKY = """
import pathlib

def test_flaky():
    seen = pathlib.Path(__file__).with_name("seen")
    if not seen.exists():
        seen.write_text("x")
        raise AssertionError("first run only")
"""
REAL = "def test_broken():\n    raise AssertionError('always')\n"
GOOD = "def test_fine():\n    pass\n"


def _step():
    spec = importlib.util.spec_from_file_location("release_tests", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _project(tmp_path: Path, **files: str) -> Path:
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "tests").mkdir()
    for name, text in files.items():
        (tmp_path / "tests" / f"test_{name}.py").write_text(text)
    return tmp_path


def _run(repo: Path, capsys, *extra: str) -> tuple[int, str]:
    pytest_words = f"{sys.executable} -m pytest -q"
    code = _step().main(["--repo", str(repo), "--pytest", pytest_words, *extra])
    seen = capsys.readouterr()
    return code, seen.out + seen.err


def test_a_green_suite_passes_and_says_where_its_output_is(tmp_path, capsys):
    repo = _project(tmp_path, good=GOOD)

    code, said = _run(repo, capsys)

    assert code == 0, said
    log = next((repo / ".ddflow" / "local" / "release").glob("tests-*.log"))
    assert str(log) in said and "1 passed" in log.read_text()


def test_a_test_that_passes_alone_is_named_and_does_not_stop_the_release(tmp_path, capsys):
    repo = _project(tmp_path, flaky=FLAKY, good=GOOD)

    code, said = _run(repo, capsys)

    assert code == 0, said
    assert "passed when run alone (1)" in said and "tests/test_flaky.py::test_flaky" in said, said
    assert "failed again alone (0)" in said, said


def test_a_test_that_fails_again_alone_stops_the_release_with_both_lists(tmp_path, capsys):
    repo = _project(tmp_path, flaky=FLAKY, real=REAL)

    code, said = _run(repo, capsys)

    assert code == 1, said
    again = said.split("failed again alone (1)")[1]
    assert "tests/test_real.py::test_broken" in again, said
    assert "passed when run alone (1)" in said, said


@pytest.mark.parametrize(
    "files",
    [
        {"good": "import nothing_of_the_sort\n"},  # collection: it fails alone too
        {"good": "def test_a():\n    pass\nimport os\nos._exit(3)\n"},  # no record of what failed
    ],
)
def test_a_run_that_could_not_test_stops_the_release(tmp_path, capsys, files):
    code, said = _run(_project(tmp_path, **files), capsys)

    assert code == 1, said
    assert "not run again" in said or "failed again alone (1)" in said, said


def test_an_error_of_the_whole_run_is_not_retried_away(tmp_path, capsys):
    """A leaked process fails the run, not a test: running the failed tests alone would lose it."""
    repo = _project(tmp_path, flaky=FLAKY)
    (repo / "tests" / "conftest.py").write_text(
        "def pytest_sessionfinish(session):\n"
        "    session.config.pluginmanager.get_plugin('terminalreporter').write_line('ERROR: a process of the suite is still alive')\n"
    )

    code, said = _run(repo, capsys)

    assert code == 1 and "not run again" in said, said


#: Fails on the first run; the second cannot run it, in one way or another.
THEN = """
import pathlib
import pytest

seen = pathlib.Path(__file__).with_name("seen")
if seen.exists():
    {second}

def test_once():
    seen.write_text("x")
    raise AssertionError("first run only")
"""


@pytest.mark.parametrize(
    "second",
    ["raise ImportError('gone')", "pytest.skip('busy', allow_module_level=True)"],
)
def test_a_second_run_that_did_not_run_the_test_is_not_a_pass(tmp_path, capsys, second):
    code, said = _run(_project(tmp_path, once=THEN.format(second=second)), capsys)

    assert code == 1 and "settled nothing (1)" in said, said
    assert "passed when run alone" not in said, said


def test_an_error_line_a_failing_test_printed_does_not_stop_the_second_run(tmp_path, capsys):
    noisy = FLAKY.replace("        raise", "        print('ERROR: from the test')\n        raise")

    code, said = _run(_project(tmp_path, noisy=noisy), capsys)

    assert code == 0 and "passed when run alone (1)" in said, said


def test_too_many_failures_are_not_retried(tmp_path, capsys):
    repo = _project(tmp_path, real=REAL + REAL.replace("broken", "broken_too"))

    code, said = _run(repo, capsys, "--rerun-max", "1")

    assert code == 1 and "not run again" in said and "full test output:" in said, said


def test_a_busy_slot_is_not_a_run_and_names_no_output(tmp_path, capsys, monkeypatch):
    def busy(*_args, **_kwargs):
        raise SL.SuiteBusy({}, 1.0)

    monkeypatch.setattr(SL, "hold", busy)

    code, said = _run(_project(tmp_path, good=GOOD), capsys)

    assert code == 2 and "the tests did not run" in said and "full test output" not in said, said


def test_the_worker_count_is_ddflows_and_the_slot_is_held(tmp_path, capsys, monkeypatch):
    held = []
    real = SL.hold

    def holding(cfg, holder, **kw):
        held.append(holder)
        return real(cfg, holder, **kw)

    monkeypatch.setattr(SL, "hold", holding)
    monkeypatch.setenv("DDFLOW_CI_WORKERS", "3")
    repo = _project(tmp_path, good=GOOD)

    code, said = _run(repo, capsys)

    assert code == 0 and held == ["release check"], said
    assert "-n 3" in said and "-n auto" not in said, said


def test_release_sh_runs_the_suite_through_this_step_only():
    text = (ROOT / "scripts" / "release.sh").read_text("utf-8")

    assert "scripts/release_tests.py" in text
    assert "-n auto" not in text.split('say "tests"')[1].split('say "compatibility')[0]
