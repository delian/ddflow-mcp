"""A command that starts while a merge writes ddflow's own files says so (B4094c8040f).

Each case runs a copy of the package in which one module lacks a name another one imports, as when
git has written the one and not yet the other. What tells it from a fault in the code is that files
of the package were written just now."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ddflow.surfaces import being_updated, startup
from ddflow.surfaces.cli import build_parser

CODE = Path(__file__).resolve().parents[1] / "ddflow"
LONG_AGO = time.time() - 3600


@pytest.fixture(scope="module")
def package(tmp_path_factory):
    """A copy of the package whose files were all written an hour ago."""
    top = tmp_path_factory.mktemp("installed")
    shutil.copytree(CODE, top / "ddflow", ignore=shutil.ignore_patterns("__pycache__"))
    for path in (top / "ddflow").rglob("*.py"):
        os.utime(path, (LONG_AGO, LONG_AGO))
    return top


@pytest.fixture
def torn(package):
    """`torn(module, name, now)`: that module without that name, or with ``put`` in its place,
    written now or long ago."""
    kept = []

    def tear(module: str, name: str, now: bool = True, put: str = "") -> None:
        path = package / "ddflow" / module
        text = path.read_text(encoding="utf-8")
        kept.append((path, text))
        assert name in text
        path.write_text(text.replace(name, put or f"{name}_before"), encoding="utf-8")
        if not now:
            os.utime(path, (LONG_AGO, LONG_AGO))

    yield tear
    for path, text in kept:
        path.write_text(text, encoding="utf-8")
        os.utime(path, (LONG_AGO, LONG_AGO))


def _run(package, repo, *words):
    env = {**os.environ, "PYTHONPATH": str(package), "PYTHONDONTWRITEBYTECODE": "1"}
    return subprocess.run(
        [sys.executable, "-P", "-m", "ddflow", *words],
        cwd=repo, env=env, capture_output=True, text=True, timeout=120,
    )  # fmt: skip


#: (module, name): met while the command line loads, and only once `next` is at work.
AT_START = ("surfaces/render.py", "refusal_body")
LATER = ("services/leases/contests.py", "surface_contests")


def test_the_copy_works_when_it_is_whole(package, repo):
    assert _run(package, repo, "init").returncode == 0
    assert _run(package, repo, "status").returncode in (0, 2)


def test_a_command_that_met_two_versions_says_so_and_is_no_failure(package, torn, repo):
    torn(*AT_START)
    got = _run(package, repo, "status")
    assert got.returncode == 2, got.stderr
    assert "Traceback" not in got.stderr
    assert "being updated" in got.stderr and "again" in got.stderr
    assert "refusal_body" in got.stderr, "the error itself stays readable"
    assert "surfaces/render.py" in got.stderr
    assert "part of its work" not in got.stderr, "it had not begun"


def test_one_that_was_at_work_already_says_that_too(package, torn, repo):
    assert _run(package, repo, "init").returncode == 0
    torn(*LATER)
    got = _run(package, repo, "next")
    assert got.returncode == 2 and "Traceback" not in got.stderr, got.stderr
    assert "being updated" in got.stderr and "part of its work" in got.stderr


def test_the_modules_the_start_itself_needs_may_be_torn_too(package, torn, repo):
    torn("adapters/clock.py", "wall_ns")  # a method that one of our classes lacks
    got = _run(package, repo, "status")
    assert got.returncode == 2 and "Traceback" not in got.stderr, got.stderr
    assert "being updated" in got.stderr


@pytest.mark.parametrize("now", [True, False])
def test_an_older_function_that_lacks_a_new_argument_is_two_versions_too(package, torn, repo, now):
    assert _run(package, repo, "init").returncode == 0
    torn(
        "services/leases/contests.py",
        "def surface_contests(",
        now=now,
        put="def surface_contests(*, new, ",
    )
    got = _run(package, repo, "next")
    assert ("Traceback" in got.stderr) == (not now), got.stderr
    assert got.returncode == (2 if now else 1)
    assert "surface_contests()" in got.stderr


@pytest.mark.parametrize("words", [["status", "--json"], ["--repo", ".", "hooks", "prompt"]])
@pytest.mark.parametrize("part", ["surfaces/being_updated.py", "mcpshim/stale.py"])
def test_the_answer_itself_may_be_torn(package, torn, repo, part, words):
    torn(*AT_START)
    torn(part, "def reason" if "being" in part else "def written_since")
    got = _run(package, repo, *words)
    assert "Traceback" not in got.stderr, got.stderr
    assert got.returncode == (1 if "hooks" in words else 2)
    assert "being updated" in got.stderr and "refusal_body" in got.stderr
    if "--json" in words:
        assert "being updated" in json.loads(got.stdout)["refusal"]["reason"]


@pytest.mark.parametrize("part", ["surfaces/being_updated.py", "mcpshim/stale.py"])
def test_a_lasting_fault_in_the_answer_hides_no_error(package, torn, repo, part):
    torn(*AT_START, now=False)
    torn(part, "def reason" if "being" in part else "def written_since", now=False)
    got = _run(package, repo, "status")
    assert got.returncode == 1 and "being updated" not in got.stderr
    last = got.stderr.strip().splitlines()[-1]
    assert last.startswith("ImportError") and "refusal_body" in last, "the command's own error"


def test_an_error_in_a_neighbour_of_the_package_is_not_ours(tmp_path):
    root = being_updated.stale.package_root()
    broken = SyntaxError("invalid syntax", (f"{root}-plugins/broken.py", 1, 1, "x x"))
    assert not being_updated._ours(broken)
    broken.filename = f"{root}/surfaces/cli.py"
    assert being_updated._ours(broken)


@pytest.mark.parametrize(
    ("line", "hook"),
    [
        ("hooks prompt", True),
        ("--json hooks prompt", True),
        ("--repo hooks hooks prompt", True),
        ("--rep hooks hooks prompt", True),
        ("--repo=hooks hooks prompt", True),
        ("--repo hooks status", False),
        ("--json --agent hooks status", False),
        ("--repo=x status hooks", False),
        ("-- hooks prompt", True),
        ("--json -- status hooks", False),
        ("recall hooks", False),
        ("--repo", False),
        ("", False),
    ],
)
def test_the_command_is_found_behind_the_global_options(line, hook):
    assert startup._is_hook(line.split()) is hook


def test_the_global_options_with_a_value_are_the_parsers():
    takes = [a for a in build_parser()._actions if a.option_strings and a.nargs is None]
    assert {name for a in takes for name in a.option_strings} == set(startup.WITH_VALUE)


def test_so_does_one_that_asked_for_json(package, torn, repo):
    torn(*AT_START)
    got = _run(package, repo, "status", "--json")
    said = json.loads(got.stdout)["refusal"]
    assert (got.returncode, said["exit"], said["outcome"]) == (2, 2, "nothing")
    assert "being updated" in said["reason"]


def test_the_same_error_in_code_nobody_is_writing_is_a_fault_as_before(package, torn, repo):
    torn(*AT_START, now=False)
    got = _run(package, repo, "status")
    assert got.returncode == 1 and "Traceback" in got.stderr


@pytest.mark.parametrize("before", [[], ["--json"], ["--repo", "."]])
def test_a_hook_keeps_its_exit_code(package, torn, repo, before):
    """Exit 2 of a hook means "block" to a harness: that is not this message's to decide."""
    torn(*AT_START)
    got = _run(package, repo, *before, "hooks", "prompt")
    assert got.returncode == 1 and "Traceback" not in got.stderr
    assert "being updated" in got.stderr
