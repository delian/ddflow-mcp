"""Regression for Ba329e14025: the lease recovery code and its safe-pass tests stay small.

Measured with the project's own facility (`services.file_size.oversized`, the one the general
ratchet uses), narrowed to the recovery paths, so a split into a package is covered and the
two cannot disagree on discovery or size accounting. The ceiling is the stricter of the
configured `[quality].max_file_bytes` and the 30000 default, so a raised knob cannot hide an
oversized recovery module.
"""

from __future__ import annotations

from pathlib import Path

from ddflow.config import Config
from ddflow.services import file_size as FS

ROOT = Path(__file__).resolve().parent.parent
LIMIT = min(Config().quality.max_file_bytes or 30000, 30000)
LEASES = "ddflow/services/leases/"


def _is_recovery_source(rel: str) -> bool:
    return rel.startswith(LEASES + "recovery")


def _is_safe_pass_test(rel: str) -> bool:
    return rel.startswith("tests/test_recovery_safe_pass")


def test_recovery_sources_and_safe_pass_tests_are_under_the_size_limit():
    present = FS.oversized(ROOT, 1)  # every tracked .py file, with its size
    for kind, pick in (
        ("recovery source", _is_recovery_source),
        ("safe-pass tests", _is_safe_pass_test),
    ):
        assert any(pick(rel) for rel in present), (
            f"no {kind} file found: the guard would measure nothing"
        )
    over = {
        rel: n
        for rel, n in present.items()
        if n > LIMIT and (_is_recovery_source(rel) or _is_safe_pass_test(rel))
    }
    assert not over, f"over the {LIMIT}-byte limit: {over}"
