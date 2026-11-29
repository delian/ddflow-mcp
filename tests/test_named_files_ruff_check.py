"""Bruffchk2files: files that `ruff check .` named on main stay lint-clean.

A lint error fails the ci static stage, which then skips the suite stage.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

NAMED = [
    "ddflow/services/enforce/driftchecks.py",
    "ddflow/surfaces/mcp_codeskew.py",
    "tests/test_wake_events.py",
]


@pytest.mark.parametrize("rel", NAMED)
def test_named_file_is_ruff_check_clean(rel):
    ruff = shutil.which("ruff")
    if ruff is None:
        pytest.skip("ruff is not installed")
    done = subprocess.run(
        [ruff, "check", rel],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
