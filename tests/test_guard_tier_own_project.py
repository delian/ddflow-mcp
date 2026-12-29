"""B6abd7b8388: a test every selected ci runs does not start ddflow on the real repository.

There it reads the project's whole event log and local settings, so its time and its answer follow
whatever the lanes did last: one help page had a median of 43 s."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

#: It reads other tests' source, which no selection by import reaches.
ALWAYS = True

TESTS = Path(__file__).resolve().parent
#: A run of the command line whose project is a name for the checkout itself.
ON_ITSELF = re.compile(r"\brun_cli\w*\(\s*(?:str\()?(?:ROOT|REPO|REPO_ROOT|CHECKOUT)\b(?!\s*/)")


def _offending(source: str) -> list[str]:
    declared = re.search(r"^ALWAYS\s*=\s*True\b", source, re.M)
    return [m.group(0) for m in ON_ITSELF.finditer(source)] if declared else []


def test_no_guard_runs_ddflow_on_the_real_repository():
    guards = {p.name: p.read_text("utf-8") for p in sorted(TESTS.glob("test_*.py"))}
    del guards[Path(__file__).name]  # its examples below
    found = {name: hits for name, text in guards.items() if (hits := _offending(text))}
    assert not found, f"run these on a project of their own (the `repo` fixture): {found}"


@pytest.mark.parametrize(
    ("call", "caught"),
    [
        ('run_cli(ROOT, "help")', True),
        ('run_cli_here(\n        ROOT, "help")', True),
        ('run_cli(str(REPO_ROOT), "help")', True),
        ('run_cli(ROOT / "tests" / "fixture", "help")', False),
        ('run_cli(repo, "help")', False),
    ],
)
def test_the_scan_sees_the_call_however_it_is_written(call, caught):
    assert bool(_offending(f"ALWAYS = True\n{call}\n")) is caught
    assert not _offending(call), "a test that is no guard may look at the live project"
