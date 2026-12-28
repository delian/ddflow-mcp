"""A product module named like a test (`pkg/adapters/test_runner.py`) is no test where the
project declares pytest's `testpaths` (B-product-module-counts-as-test-file)."""

from __future__ import annotations

from pathlib import Path

import pytest
from helpers import git

from ddflow.config import Config
from ddflow.services import red_proof as RP
from ddflow.services import testselect as TS
from ddflow.services.testrunner import pyproject as PP

DECLARED = '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n'
FILES = {
    "pkg/__init__.py": "",
    "pkg/adapters/__init__.py": "",
    "pkg/adapters/test_runner.py": "def run():\n    return 1\n",
    "pkg/plain.py": "X = 1\n",
    "pkg/templates/note.md": "a note\n",
    "tests/test_of_runner.py": "from pkg.adapters import test_runner\n",
    "tests/test_says_it.py": 'NAMES = "plain.py"\n',
    "tests/test_says_note.py": 'TEXT = "templates/note.md"\n',
}


def _project(tmp_path: Path, settings: str = DECLARED, **more: str) -> dict[str, str]:
    files = {**FILES, "pyproject.toml": settings, **more}
    for rel, text in files.items():
        at = tmp_path / rel
        at.parent.mkdir(parents=True, exist_ok=True)
        at.write_text(text, encoding="utf-8")
    return files


def _picked(tmp_path: Path, files: dict[str, str], changed: str) -> set[str]:
    sel = TS.select(
        tmp_path, "main", changed=[changed], listed=sorted(files), idents={}, membership=[], phrases={}
    )  # fmt: skip
    return {t.path for t in sel.tests}


def test_a_changed_product_module_named_like_a_test_selects_its_tests_not_itself(tmp_path):
    files = _project(tmp_path)
    picked = _picked(tmp_path, files, "pkg/adapters/test_runner.py")
    assert "tests/test_of_runner.py" in picked
    assert "pkg/adapters/test_runner.py" not in picked


def test_such_a_module_does_not_make_its_package_test_data(tmp_path):
    files = _project(tmp_path)
    assert "tests/test_says_it.py" not in _picked(tmp_path, files, "pkg/plain.py")


def test_a_data_file_inside_a_package_still_selects_the_test_that_names_it(tmp_path):
    files = _project(tmp_path)
    assert _picked(tmp_path, files, "pkg/templates/note.md") == {"tests/test_says_note.py"}


def test_a_package_data_file_is_routed_without_any_module_named_like_a_test(tmp_path):
    files = _project(tmp_path)
    del files["pkg/adapters/test_runner.py"]
    assert _picked(tmp_path, files, "pkg/templates/note.md") == {"tests/test_says_note.py"}


def test_so_is_it_when_the_repository_root_holds_an_init(tmp_path):
    files = _project(tmp_path, **{"__init__.py": ""})
    assert _picked(tmp_path, files, "pkg/templates/note.md") == {"tests/test_says_note.py"}


def test_a_glob_reaches_no_deeper_than_pytest_takes_it(tmp_path):
    declared = '[tool.pytest.ini_options]\ntestpaths = ["tests/*.py"]\n'
    files = _project(tmp_path, declared, **{"tests/helpers/test_fake.py": "X = 1\n"})
    assert "tests/helpers/test_fake.py" not in _picked(
        tmp_path, files, "tests/helpers/test_fake.py"
    )
    assert _picked(tmp_path, files, "tests/test_of_runner.py") >= {"tests/test_of_runner.py"}


def test_the_merge_proof_asks_for_its_tests_too(tmp_path):
    """It would run the product module as the change's own test and look for no other."""
    _project(tmp_path)
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "add", "-A")
    git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "a")
    (tmp_path / "pkg/adapters/test_runner.py").write_text("def run():\n    return 2\n")
    git(tmp_path, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qam", "b")
    chosen = RP._choose(Config(), tmp_path, "HEAD~1")
    assert chosen.own == () and "tests/test_of_runner.py" in chosen.covering, chosen


def test_without_declared_testpaths_a_colocated_python_test_is_still_a_test(tmp_path):
    files = _project(tmp_path, "", **{"pkg/test_near.py": "from pkg import plain\n"})
    assert "pkg/test_near.py" in _picked(tmp_path, files, "pkg/plain.py")


@pytest.mark.parametrize("name", ["web/button.test.ts", "srv/api_test.go"])
def test_colocated_tests_of_other_languages_stay_tests(tmp_path, name):
    files = _project(tmp_path, **{name: "x\n"})
    assert _picked(tmp_path, files, name) == {name}


@pytest.mark.parametrize(
    ("name", "text", "want"),
    [
        ("pyproject.toml", DECLARED, ("tests",)),
        ("pyproject.toml", '[tool.pytest.ini_options]\ntestpaths = "./tests/ pkg"\n', ("pkg", "tests")),
        ("pytest.ini", "[pytest]\ntestpaths = tests\n", ("tests",)),
        ("tox.ini", "[pytest]\ntestpaths =\n    tests\n    pkg\n", ("pkg", "tests")),
        ("setup.cfg", "[tool:pytest]\ntestpaths = te*\n", ("tests",)),
        # nothing declared, or nothing that narrows
        ("pyproject.toml", "[tool.other]\nx = 1\n", ()),
        ("pyproject.toml", '[tool.pytest.ini_options]\ntestpaths = [".", "tests"]\n', ()),
        ("pyproject.toml", "not toml [", ()),
        ("setup.cfg", "no section\n", ()),
        # pytest itself searches everywhere when no declared path exists
        ("pytest.ini", "[pytest]\ntestpaths = gone\n", ()),
        ("pytest.ini", "[pytest]\ntestpaths = ../other /abs\n", ()),
    ],
)  # fmt: skip
def test_the_declared_testpaths_are_read_as_pytest_reads_them(tmp_path, name, text, want):
    (tmp_path / "tests").mkdir()
    (tmp_path / "pkg").mkdir()
    (tmp_path / name).write_text(text, encoding="utf-8")
    assert PP.testpaths(tmp_path) == want


def test_pytest_ini_wins_over_pyproject_even_when_it_declares_nothing(tmp_path):
    (tmp_path / "tests").mkdir()
    (tmp_path / "pyproject.toml").write_text(DECLARED, encoding="utf-8")
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts = -q\n", encoding="utf-8")
    assert PP.testpaths(tmp_path) == ()


def test_this_repository_declares_its_testpaths():
    assert PP.testpaths(Path(__file__).resolve().parents[1]) == ("tests",)
