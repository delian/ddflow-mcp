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

from ddflow.adapters.clock import DEFAULT as CLOCK
from ddflow.surfaces import startup
from ddflow.surfaces.cli import build_parser

CODE = Path(__file__).resolve().parents[1] / "ddflow"
LONG_AGO = time.time() - 3600


@pytest.fixture(scope="module")
def package(tmp_path_factory):
    """A copy of the package whose files were all written an hour ago."""
    top = tmp_path_factory.mktemp("installed")

    def old(source, target):
        shutil.copyfile(source, target)
        os.utime(target, (LONG_AGO, LONG_AGO))

    skip = shutil.ignore_patterns("__pycache__")
    shutil.copytree(CODE, top / "ddflow", ignore=skip, copy_function=old)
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


@pytest.mark.parametrize(
    ("exc", "ours"),
    [
        (SyntaxError("invalid syntax", ("/x/ddflow/surfaces/cli.py", 1, 1, "x x")), True),
        (SyntaxError("invalid syntax", ("/x/ddflow-plugins/broken.py", 1, 1, "x x")), False),
        (SyntaxError("invalid syntax"), False),
        (ImportError("no", name="ddflow.api"), True),
        (ImportError("no", name="ddflow_plugins"), False),
        (AttributeError("no", obj=startup), True),
        (AttributeError("no", obj=CLOCK), True),
        (AttributeError("no", obj=type(CLOCK)), True),
        (AttributeError("no", obj=json), False),
        (AttributeError("no", obj=[]), False),
        (AttributeError("no"), False),
        (TypeError("f() takes 0 positional arguments but 1 was given"), False),  # raised nowhere
    ],
)
def test_only_an_error_about_this_package_counts(exc, ours):
    assert startup._ours(exc, Path("/x/ddflow")) is ours


def test_the_answer_needs_no_other_module_of_the_package(package, torn, repo):
    """Any of them may be the torn one: no import of the package works once `main` may run."""
    torn(*AT_START)
    code = (
        "import sys\n"
        "from ddflow.surfaces import startup\n"
        "class Torn:\n"
        "    def find_spec(self, name, *_):\n"
        "        if name.split('.')[0] == 'ddflow':\n"
        "            raise ImportError(f'torn: {name}', name=name)\n"
        "import ddflow.adapters.clock\n"
        "loaded = [m for m in sys.modules if m.startswith('ddflow.')]\n"
        "keep = {'ddflow.surfaces', 'ddflow.surfaces.startup', 'ddflow.adapters', 'ddflow.adapters.clock'}\n"
        "for name in set(loaded) - keep: del sys.modules[name]\n"
        "sys.meta_path.insert(0, Torn())\n"
        "sys.argv = ['ddflow', 'status', '--json']\n"
        "sys.exit(startup.main())\n"
    )
    env = {**os.environ, "PYTHONPATH": str(package), "PYTHONDONTWRITEBYTECODE": "1"}
    got = subprocess.run(
        [sys.executable, "-P", "-c", code],
        cwd=repo, env=env, capture_output=True, text=True, timeout=120,
    )  # fmt: skip
    assert got.returncode == 2 and "Traceback" not in got.stderr, got.stderr
    why = json.loads(got.stdout)["refusal"]["reason"]
    assert "(ImportError: torn: ddflow.core)" in why, why


@pytest.mark.parametrize(
    ("line", "asked"),
    [
        ("status --json", True),
        ("--j status", True),
        ("status --", False),
        ("-- status --json", True),
        ("task -- list --json", True),
        ("job run -- tool --json", True),  # not ours, but nothing can tell: rather one too many
        ("status --job x", False),
    ],
)
def test_a_json_flag_anywhere_asks_for_a_body(line, asked):
    assert startup._wants_json(line.split()) is asked


@pytest.mark.parametrize("flag", ["--json", "--j"])
def test_so_does_one_that_asked_for_json(package, torn, repo, flag):
    torn(*AT_START)
    got = _run(package, repo, flag, "status")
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
