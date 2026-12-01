"""B623b692995: files that `ruff format --check .` named on main stay formatted.

An unformatted file fails the ci static stage, which then skips the suite stage.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

NAMED = [
    "ddflow/services/wake/events.py",
    "ddflow/surfaces/mcp_codeskew.py",
    "tests/test_ci_owner_watchdog.py",
    "tests/test_event_kind_discovery.py",
    "tests/test_mcp_stale_gate_decisions.py",
    "tests/test_adopt.py",
]


@pytest.mark.parametrize("rel", NAMED)
def test_named_file_is_ruff_formatted(rel):
    ruff = shutil.which("ruff")
    if ruff is None:
        pytest.skip("ruff is not installed")
    done = subprocess.run(
        [ruff, "format", "--check", rel],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr
