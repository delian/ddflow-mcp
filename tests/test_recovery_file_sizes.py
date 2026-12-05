"""Regression for Ba329e14025: the recovery module and its safe-pass tests stay under the size limit."""

from __future__ import annotations

from pathlib import Path

from ddflow.config import Config

ROOT = Path(__file__).resolve().parent.parent
LIMIT = Config().quality.max_file_bytes


def test_recovery_sources_and_safe_pass_tests_are_under_the_size_limit():
    files = sorted(
        list((ROOT / "ddflow/services/leases").glob("recovery*.py"))
        + list((ROOT / "tests").glob("test_recovery_safe_pass*.py"))
    )
    assert files, "recovery sources and safe-pass tests must exist"
    over = {str(p.relative_to(ROOT)): p.stat().st_size for p in files if p.stat().st_size > LIMIT}
    assert not over, f"over the {LIMIT}-byte limit: {over}"
