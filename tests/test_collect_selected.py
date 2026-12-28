"""A run that names many test files collects them by one walk, and exactly what the names give."""

from __future__ import annotations

import os
import random
import re
import sys
from pathlib import Path

import pytest

from ddflow.adapters import proc

GOVERNS = ("tests/_collect_selected.py", "conftest.py")
TESTS = Path(__file__).resolve().parent
PLUGIN = "_collect_selected"

#: Counts what pytest does; its last lines are read by `_run`.
CONFTEST = """
import atexit, os
collect_ignore = ["test_shy.py"]
seen = []
def pytest_collect_file(file_path):
    seen.append(file_path.name)
def pytest_sessionfinish(session):
    with open("offered.txt", "a") as f:
        f.write(f"{len(seen)}\\n")
"""


def _pytest(cwd: Path, *argv: str, plugin: bool = True):
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(TESTS), str(TESTS.parent)])}
    env.pop("PYTEST_ADDOPTS", None)
    use = ["-p", PLUGIN if plugin else f"no:{PLUGIN}"]
    words = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *use, *argv]
    return proc.capture(words, timeout=None, cwd=cwd, env=env)


def _ids(got) -> list[str]:
    return [line for line in got.stdout.splitlines() if "::" in line]


@pytest.fixture
def suite(tmp_path):
    """Twelve files in two folders, one of them kept out by the project's own conftest."""
    (tmp_path / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n")
    for n in range(12):
        folder = tmp_path / "tests" / ("deep" if n % 3 == 0 else "")
        folder.mkdir(parents=True, exist_ok=True)
        name = "test_shy.py" if n == 1 else f"test_{n:02}.py"
        folder.joinpath(name).write_text(
            "import pytest\n"
            f"@pytest.mark.parametrize('v', range({n % 3 + 1}))\ndef test_b(v): pass\n"
            "class TestA:\n    def test_a(self): pass\n"
        )
    (tmp_path / "tests" / "conftest.py").write_text(CONFTEST)
    return tmp_path


def _names(suite: Path) -> list[str]:
    found = sorted(str(p.relative_to(suite)) for p in (suite / "tests").rglob("test_*.py"))
    random.Random(3).shuffle(found)
    return found


def _offered(suite: Path) -> int:
    """How many files pytest looked at in the last run."""
    return int((suite / "offered.txt").read_text().splitlines()[-1])


def test_the_same_tests_in_the_same_order_for_one_walk(suite):
    names = _names(suite)
    plain = _pytest(suite, "--collect-only", *names, plugin=False)
    walks = _offered(suite)
    quick = _pytest(suite, "--collect-only", *names)
    assert _ids(plain) and _ids(quick) == _ids(plain)
    assert "test_shy.py" in quick.stdout, "a name outweighs what the project ignores"
    assert _offered(suite) == len(names) < walks


def test_a_part_of_the_files_is_that_part(suite):
    names = _names(suite)[:5]
    got = _pytest(suite, "--collect-only", *names)
    assert {i.split("::")[0] for i in _ids(got)} == set(names)


@pytest.mark.parametrize("workers", [(), ("-n", "2")], ids=["one process", "xdist"])
def test_a_run_has_the_outcomes_of_the_names(suite, workers):
    names = _names(suite)
    (suite / names[0]).write_text("def test_red(): assert False\n")
    said = [
        re.findall(r"\d+ (?:passed|failed)", _pytest(suite, *workers, *names, plugin=p).stdout)
        for p in (False, True)
    ]
    assert said[0] and "1 failed" in said[0] and sorted(said[0][-2:]) == sorted(said[1][-2:])


@pytest.mark.parametrize(
    "argv",
    [
        ("tests/test_02.py::TestA", "tests/test_04.py"),
        ("tests/deep", "tests/test_04.py"),
        ("tests/test_04.py", "tests/test_04.py", "tests/test_02.py"),
        ("tests/odd.py", "tests/test_04.py"),
        ("tests/test_04.py",),
        ("tests/test_04.py", "tests/no_such_file.py"),
    ],
    ids=["a node id", "a folder", "a name twice", "a name of no pattern", "one file", "no file"],
)
def test_other_arguments_are_left_to_pytest(suite, argv):
    (suite / "tests" / "odd.py").write_text("def test_odd(): pass\n")
    plain, quick = (_pytest(suite, "--collect-only", *argv, plugin=p) for p in (False, True))
    assert (quick.returncode, _ids(quick)) == (plain.returncode, _ids(plain))


def test_a_file_that_does_not_import_is_an_error_as_before(suite):
    names = _names(suite)
    (suite / names[2]).write_text("import no_such_module\n")
    plain, quick = (_pytest(suite, *names, plugin=p) for p in (False, True))
    assert quick.returncode == plain.returncode != 0
    assert f"ERROR {names[2]}" in quick.stdout


#: A plugin of the project that takes a folder out; `{how}` is the kind of hook.
TAKES_OUT = """
import pytest
@pytest.hookimpl({how})
def pytest_ignore_collect(collection_path):
    {body}
"""


def test_a_folder_another_plugin_ignores_is_collected_when_named(suite):
    body = "return True if collection_path.name == 'deep' else None"
    (suite / "conftest.py").write_text(TAKES_OUT.format(how="tryfirst=True", body=body))
    names = _names(suite)
    plain, quick = (_pytest(suite, "--collect-only", *names, plugin=p) for p in (False, True))
    assert "deep/" in plain.stdout and _ids(quick) == _ids(plain)


def test_a_named_file_the_walk_does_not_come_to_ends_the_run(suite):
    """It cannot be told what a plugin does that has the last word itself: nothing is dropped
    unsaid."""
    body = "return (yield) or collection_path.name == 'deep'"
    (suite / "conftest.py").write_text(
        TAKES_OUT.format(how="wrapper=True, tryfirst=True", body=body)
    )
    names = _names(suite)
    got = _pytest(suite, *names)
    said = got.stdout + got.stderr
    assert got.returncode != 0 and "passed" not in said
    gone = said.partition("named, but not collected: ")[2]
    assert all(name in gone for name in names if "deep/" in name), said


def test_this_suites_own_files_are_collected_as_named():
    """Of the real tests: three folders, marks that deselect, the root conftest's plugins."""
    files = sorted(str(p.relative_to(TESTS.parent)) for p in TESTS.glob("test_c*.py"))[::9]
    files += ["tests/perf/test_verb_counters.py", "tests/golden/test_golden_outputs.py"]
    files.reverse()
    root = TESTS.parent
    plain, quick = (_pytest(root, "--collect-only", *files, plugin=p) for p in (False, True))
    assert len(_ids(plain)) > 100 and _ids(quick) == _ids(plain)
