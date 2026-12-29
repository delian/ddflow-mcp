"""B6abd7b8388: a test every selected ci runs does not start ddflow on the real repository.

There it reads the project's whole event log and local settings, so its time and its answer follow
whatever the lanes did last: one help page had a median of 43 s."""

from __future__ import annotations

import ast
import os
import re
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

#: It reads other tests' source, which no selection by import reaches.
ALWAYS = True

TESTS = Path(__file__).resolve().parent
DECLARED = re.compile(r"^ALWAYS\s*=\s*True\b", re.M)
#: What tests call the checkout they stand in.
CHECKOUT = {"ROOT", "REPO", "REPO_ROOT", "CHECKOUT"}


def _is_checkout(at: ast.expr) -> bool:
    """Does ``at`` come to the checkout itself, however it is spelled? It is worked out with the
    checkout's names, `Path` and `os.path` alone; what needs anything else is the test's own."""
    if not CHECKOUT & {n.id for n in ast.walk(at) if isinstance(n, ast.Name)}:
        return False
    known = {"__builtins__": {}, "str": str, "Path": Path, "os": NS(path=os.path, fspath=os.fspath)}
    known |= dict.fromkeys(CHECKOUT, TESTS.parent)
    try:
        value = eval(compile(ast.Expression(at), "<argument>", "eval"), known)  # noqa: S307
        return Path(value).resolve() == TESTS.parent
    except Exception:  # a name, a call or a type that is not a path of the checkout
        return False


def _offending(source: str) -> list[int]:
    """The lines on which a guard runs the command line on the checkout itself."""
    if not DECLARED.search(source):
        return []
    return [
        call.lineno
        for call in ast.walk(ast.parse(source))
        if isinstance(call, ast.Call)
        and re.match(r"run_cli", getattr(call.func, "id", getattr(call.func, "attr", "")))
        and call.args
        and _is_checkout(call.args[0])
    ]


def test_no_guard_runs_ddflow_on_the_real_repository():
    guards = {p.name: p.read_text("utf-8") for p in sorted(TESTS.glob("test_*.py"))}
    found = {name: hits for name, text in guards.items() if (hits := _offending(text))}
    assert not found, f"run these on a project of their own (the `repo` fixture): {found}"


@pytest.mark.parametrize(
    ("call", "caught"),
    [
        ('run_cli(ROOT, "help")', True),
        ('run_cli_here(\n        ROOT, "help")', True),
        ('run_cli(str(REPO_ROOT), "help")', True),
        ('run_cli(Path(ROOT), "help")', True),
        ('run_cli(os.path.join(ROOT), "help")', True),
        ('run_cli(ROOT.resolve(), "help")', True),
        ('helpers.run_cli(ROOT, "help")', True),
        ('run_cli(ROOT / "tests" / "fixture", "help")', False),
        ('run_cli(ROOT / ".", "help")', True),
        ('run_cli(str(Path(ROOT).resolve()), "help")', True),
        ('run_cli(os.path.join(ROOT, "."), "help")', True),
        ('run_cli(ROOT.joinpath("."), "help")', True),
        ('run_cli(ROOT / "tests" / "..", "help")', True),
        ('run_cli(f"{ROOT}", "help")', True),
        ('run_cli(ROOT.nothing, "help")', False),
        ('run_cli(os.path.dirname(ROOT), "help")', False),
        ('run_cli(Path(ROOT).parent, "help")', False),
        ('run_cli(project_of(ROOT), "help")', False),
        ('run_cli(Path(), "help")', False),
        ('run_cli(ROOT.joinpath("tests"), "help")', False),
        ('run_cli(ROOT.joinpath("tests", "fixture"), "help")', False),
        ('run_cli(os.path.join(ROOT, "tests"), "help")', False),
        ('run_cli(repo, "help")', False),
    ],
)
def test_the_scan_sees_the_call_however_it_is_written(call, caught):
    assert _offending(f"ALWAYS = True\n{call}\n") == ([2] if caught else [])
    assert not _offending(call), "a test that is no guard may look at the live project"
