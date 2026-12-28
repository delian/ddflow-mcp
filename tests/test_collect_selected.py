"""A run that names many test files reads their folders once, and collects what it did before
(TS-collect-selected). Every comparison is with the same run without the plugin."""

from __future__ import annotations

import json
import os
import random
import sys
from pathlib import Path

import pytest

from ddflow.adapters import proc

GOVERNS = ("tests/_collect_selected.py", "conftest.py")
TESTS = Path(__file__).resolve().parent
PLUGIN = "_collect_selected"

#: What pytest did, for each of its processes: the files it looked at in a folder, the order in which
#: the test files were imported, and the tests it collected.
CONFTEST = """
import builtins, json, os
from pathlib import Path
collect_ignore = ["test_shy.py"]
looked, builtins.imported = [], []
def pytest_collect_file(file_path):
    looked.append(file_path.name)
def pytest_collection_finish(session):
    who = os.environ.get("PYTEST_XDIST_WORKER", "main")
    said = [len(looked), builtins.imported, [i.nodeid for i in session.items]]
    Path(f"did-{who}.json").write_text(json.dumps(said))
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
    """Fifteen files in three folders: a plain one in a plain one, and a package. The project itself
    ignores one of the files."""
    (tmp_path / "pytest.ini").write_text("[pytest]\ntestpaths = tests\n")
    for n in range(15):
        folder = tmp_path / "tests" / ("deep", "", "pack")[n % 3]
        folder.mkdir(parents=True, exist_ok=True)
        name = "test_shy.py" if n == 1 else f"test_{n:02}.py"
        folder.joinpath(name).write_text(
            "import builtins, pytest\nbuiltins.imported.append(__file__)\n"
            f"@pytest.mark.parametrize('v', range({n % 4 + 1}))\ndef test_b(v): pass\n"
            "class TestA:\n    def test_a(self): pass\n"
        )
    (tmp_path / "tests" / "pack" / "__init__.py").write_text("")
    (tmp_path / "tests" / "odd.py").write_text("def test_odd(): pass\n")
    (tmp_path / "tests" / "conftest.py").write_text(CONFTEST)
    return tmp_path


def _names(suite: Path) -> list[str]:
    found = sorted(p.relative_to(suite).as_posix() for p in (suite / "tests").rglob("test_*.py"))
    random.Random(3).shuffle(found)
    return found


def _did(suite: Path) -> dict[str, tuple[int, list[str], list[str]]]:
    """Of each process of the last run: files looked at, imports in order, tests in order."""
    out = {}
    for f in sorted(suite.glob("did-*.json")):
        out[f.stem] = tuple(json.loads(f.read_text()))
        f.unlink()
    return out


@pytest.mark.parametrize("workers", [(), ("-n", "2")], ids=["one process", "xdist"])
def test_each_process_collects_the_same_in_the_same_order_and_looks_once(suite, workers):
    names, did, codes = _names(suite), {}, []
    for plugin in (False, True):
        codes.append(_pytest(suite, *workers, *names, plugin=plugin).returncode)
        did[plugin] = _did(suite)
    assert codes == [0, 0]
    assert set(did[False]) == set(did[True]) and len(did[True]) == (2 if workers else 1)
    for who, (looked, imported, ids) in did[True].items():
        before, imported_before, ids_before = did[False][who]
        assert ids and ids == ids_before
        assert len(imported) == len(names) and imported == imported_before
        assert any("test_shy.py" in i for i in ids), "a name outweighs what the project ignores"
        # the plain folders once each: ten test files, odd.py, conftest.py; the package, which is
        # pytest's own, once for each of the five names in it, with its __init__.py
        assert looked == 12 + 5 * 6 < before


@pytest.mark.parametrize(
    "argv",
    [
        ("tests/test_04.py::TestA", "tests/test_07.py", "tests/test_10.py::test_b"),
        ("tests/test_07.py", "tests/deep", "tests/test_04.py"),
        ("tests/test_04.py", "tests/test_04.py", "tests/test_07.py"),
        ("--keep-duplicates", "tests/test_04.py", "tests/test_04.py", "tests/test_07.py"),
        ("tests/odd.py", "tests/test_04.py"),
        ("tests/test_04.py", "tests/no_such_file.py"),
        ("--ignore=tests/test_04.py", "tests/test_04.py", "tests/test_07.py"),
        ("--deselect=tests/test_04.py", "tests/test_04.py", "tests/test_07.py"),
        (),
    ],
    ids=[
        "node ids", "a folder", "a name twice", "kept twice", "a name of no pattern", "no file",
        "ignored", "deselected", "no name",
    ],
)  # fmt: skip
def test_other_arguments_mean_what_they_did(suite, argv):
    plain, quick = (_pytest(suite, "--collect-only", *argv, plugin=p) for p in (False, True))
    assert _ids(plain) or "no_such_file" in plain.stderr
    assert (quick.returncode, _ids(quick)) == (plain.returncode, _ids(plain))


def test_a_folder_another_plugin_ignores_is_collected_when_named(suite):
    (suite / "conftest.py").write_text(
        "def pytest_ignore_collect(collection_path):\n"
        "    return True if collection_path.name == 'deep' else None\n"
    )
    names = _names(suite)
    plain, quick = (_pytest(suite, "--collect-only", *names, plugin=p) for p in (False, True))
    assert "tests/deep/" in plain.stdout and _ids(quick) == _ids(plain)
    whole = [_ids(_pytest(suite, "--collect-only", plugin=p)) for p in (False, True)]
    assert whole[0] == whole[1] and not any("deep" in i for i in whole[0])


def test_a_file_that_does_not_import_is_an_error_as_before(suite):
    names = _names(suite)
    (suite / names[2]).write_text("import no_such_module\n")
    plain, quick = (_pytest(suite, *names, plugin=p) for p in (False, True))
    assert quick.returncode == plain.returncode != 0
    assert f"ERROR {names[2]}" in quick.stdout


def test_the_tree_shows_folders_as_before(suite):
    """`--collect-only` without `-q` prints the class of every node."""
    names = _names(suite)
    trees = [
        _pytest(suite, "-v", "--collect-only", *names, plugin=p).stdout.count("<Dir ")
        for p in (False, True)
    ]
    assert trees[0] == trees[1] > 0


def test_this_suites_own_files_are_collected_as_named():
    """Of the real tests: three folders, marks that deselect, the root conftest's plugins."""
    root = TESTS.parent
    files = sorted(p.relative_to(root).as_posix() for p in TESTS.glob("test_c*.py"))[::9]
    files += ["tests/perf/test_verb_counters.py", "tests/golden/test_golden_outputs.py"]
    files.reverse()
    plain, quick = (_pytest(root, "--collect-only", *files, plugin=p) for p in (False, True))
    assert len(_ids(plain)) > 100 and _ids(quick) == _ids(plain)
