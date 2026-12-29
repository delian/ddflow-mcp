"""B6abd7b8388: a test every selected ci runs does not start ddflow on the real repository.

There it reads the project's whole event log and local settings, so its time and its answer follow
whatever the lanes did last: one help page had a median of 43 s."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

#: It reads other tests' source, which no selection by import reaches.
ALWAYS = True

TESTS = Path(__file__).resolve().parent
DECLARED = re.compile(r"^ALWAYS\s*=\s*True\b", re.M)
#: What tests call the checkout they stand in.
CHECKOUT = {"ROOT", "REPO", "REPO_ROOT", "CHECKOUT"}


#: What gives the same directory back, as a function of the path or a method on it.
SAME_DIR = {
    "str",
    "Path",
    "fspath",
    "abspath",
    "realpath",
    "join",
    "resolve",
    "absolute",
    "as_posix",
}


def _is_checkout(at: ast.expr) -> bool:
    """Is ``at`` the checkout itself: its name, that name through `SAME_DIR`, or joined with "."?
    A path below or above it is another one."""
    while True:
        if isinstance(at, ast.BinOp) and isinstance(at.right, ast.Constant):
            if at.right.value not in (".", ""):
                return False
            at = at.left
        elif isinstance(at, ast.Call):
            name = getattr(at.func, "id", getattr(at.func, "attr", ""))
            if name not in SAME_DIR or len(at.args) > 1:
                return False
            if not at.args and not isinstance(at.func, ast.Attribute):
                return False
            at = at.args[0] if at.args else at.func.value
        else:
            return isinstance(at, ast.Name) and at.id in CHECKOUT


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
