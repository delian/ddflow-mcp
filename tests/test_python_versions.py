"""The Pythons ddflow supports are named in several files; they agree (PY-support-3.14).

And `scripts/ci/oldest-python`: local runs use the pinned Python only, so a cheap check keeps the
oldest one working. What it cannot run is never a pass."""

from __future__ import annotations

import importlib.util
import re
import tomllib
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]
VERSION = re.compile(r"\b3\.\d+\b")


def _supported() -> list[str]:
    named = [c.rpartition(" :: ")[2] for c in PROJECT["classifiers"] if "Python :: 3." in c]
    return sorted(named, key=lambda v: int(v.partition(".")[2]))


def _workflow() -> str:
    return (ROOT / ".github" / "workflows" / "ci.yml").read_text("utf-8")


def test_the_oldest_supported_python_is_the_one_the_package_requires():
    assert PROJECT["requires-python"] == f">={_supported()[0]}"
    minors = [int(v.partition(".")[2]) for v in _supported()]
    assert minors == list(range(minors[0], minors[-1] + 1)), "none in between is left out"


def test_github_tests_each_supported_python():
    (matrix,) = re.findall(r"^\s+python: \[(.*)\]$", _workflow(), re.M)
    assert VERSION.findall(matrix) == _supported()


def test_a_local_run_uses_the_newest_by_choice():
    assert (ROOT / ".python-version").read_text("utf-8").strip() == _supported()[-1]


def test_the_guide_names_the_supported_pythons():
    guide = (ROOT / "docs" / "guide" / "contributing.md").read_text("utf-8")
    (row,) = [line for line in guide.splitlines() if line.startswith("| **tests** |")]
    assert VERSION.findall(row) == _supported()
    (matrix,) = re.findall(r"each matrix Python \((.*?)\)", guide)
    assert VERSION.findall(matrix) == _supported()


# -- scripts/ci/oldest-python


@pytest.fixture
def check():
    loader = SourceFileLoader("oldest_python", str(ROOT / "scripts" / "ci" / "oldest-python"))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def _project(tmp_path: Path, requires: str = ">=3.11") -> Path:
    (tmp_path / "pyproject.toml").write_text(f'[project]\nrequires-python = "{requires}"\n')
    return tmp_path


def _answers(*codes: int | None):
    """A run of commands that end with ``codes``, and the commands."""
    asked: list[list[str]] = []

    def run(argv: list[str], _cwd: Path) -> tuple[int | None, str]:
        asked.append(argv)
        return codes[len(asked) - 1], f"said {len(asked)}"

    return run, asked


def test_the_version_is_the_one_the_project_requires(check, tmp_path, capsys):
    run, asked = _answers(0, 0, 0)
    assert check.main(_project(tmp_path, ">=3.12,<4"), run) == 0
    assert all("3.12" in argv for argv in asked) and len(asked) == 3
    assert all("--no-python-downloads" in argv for argv in asked), "nothing is fetched unasked"
    assert "3.12" in capsys.readouterr().out


@pytest.mark.parametrize(
    "codes", [(2,), (0, 1), (0, 0, None)], ids=["no such Python", "no environment", "cut off"]
)
def test_what_could_not_run_is_unavailable_never_a_pass(check, tmp_path, capsys, codes):
    run, _asked = _answers(*codes)
    assert check.main(_project(tmp_path), run) == 2
    said = capsys.readouterr().err
    assert "UNAVAILABLE" in said and "3.11" in said and f"said {len(codes)}" in said


def test_a_project_that_names_no_oldest_python_is_unavailable(check, tmp_path, capsys):
    run, asked = _answers()
    assert check.main(_project(tmp_path, "<4"), run) == 2 and not asked
    assert "UNAVAILABLE" in capsys.readouterr().err


def test_code_the_oldest_python_cannot_read_fails(check, tmp_path, capsys):
    run, _asked = _answers(0, 0, 1)
    assert check.main(_project(tmp_path), run) == 1
    said = capsys.readouterr().err
    assert "FAILED" in said and "said 3" in said


def test_a_uv_that_does_not_start_is_unavailable(check, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PATH", str(tmp_path))
    assert check.main(_project(tmp_path)) == 2
    assert "UNAVAILABLE" in capsys.readouterr().err


def test_every_file_is_read_and_no_bytecode_is_left(check, tmp_path):
    """The code the oldest Python runs, on a package with one broken file."""
    package = tmp_path / "ddflow"
    package.mkdir()
    (package / "good.py").write_text("x = 1\n")
    found = {"__name__": "check"}
    exec(check.CHECK, found)
    assert found["unreadable"](package) == []
    (package / "sub").mkdir()
    (package / "sub" / "bad.py").write_text("def f(:\n")
    (bad,) = found["unreadable"](package)
    assert "bad.py" in bad and not list(tmp_path.rglob("*.pyc"))


def test_the_push_runs_it():
    hooks = (ROOT / ".pre-commit-config.yaml").read_text("utf-8")
    (block,) = [b for b in hooks.split("      - id: ") if b.startswith("oldest-python\n")]
    assert "--no-python-downloads python scripts/ci/oldest-python" in block, "nor fetches its own"
    assert "\ndefault_stages: [pre-push]\n" in hooks and "stages:" not in block
