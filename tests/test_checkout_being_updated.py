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
    """`torn(module, name, now)`: that module without that name, written now or long ago."""
    kept = []

    def tear(module: str, name: str, now: bool = True) -> None:
        path = package / "ddflow" / module
        text = path.read_text(encoding="utf-8")
        kept.append((path, text))
        assert name in text
        path.write_text(text.replace(name, f"{name}_before"), encoding="utf-8")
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


def test_a_hook_keeps_its_exit_code(package, torn, repo):
    """Exit 2 of a hook means "block" to a harness: that is not this message's to decide."""
    torn(*AT_START)
    got = _run(package, repo, "hooks", "prompt")
    assert got.returncode == 1 and "Traceback" not in got.stderr
    assert "being updated" in got.stderr
