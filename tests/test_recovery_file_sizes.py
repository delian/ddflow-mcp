"""Regression for Ba329e14025: the lease recovery code and its safe-pass tests stay under 30000 bytes.

The limit is the r-small-files default, fixed here so a raised `[quality].max_file_bytes`
cannot hide an oversized recovery module. A split into a package is measured too (recursive).
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIMIT = 30000


def _sources() -> dict[str, list[Path]]:
    leases = ROOT / "ddflow/services/leases"
    return {
        "recovery source": sorted(
            [*leases.glob("recovery*.py"), *leases.glob("recovery*/**/*.py")]
        ),
        "safe-pass tests": sorted((ROOT / "tests").glob("test_recovery_safe_pass*.py")),
    }


def test_recovery_sources_and_safe_pass_tests_are_under_the_size_limit():
    over: dict[str, int] = {}
    for kind, files in _sources().items():
        assert files, f"no {kind} file found: the guard would measure nothing"
        over.update(
            {str(p.relative_to(ROOT)): p.stat().st_size for p in files if p.stat().st_size > LIMIT}
        )
    assert not over, f"over the {LIMIT}-byte limit: {over}"
