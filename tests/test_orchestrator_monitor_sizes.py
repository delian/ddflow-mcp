"""Bd9241bef77: `test_orchestrator_monitor.py` and `test_stop_protocol.py` passed the 30k file-size ratchet
(r-small-files). Each was split by concern; every module of both groups stays under the limit, and no test was
lost in the split (the two groups still define every test they did before)."""

from __future__ import annotations

from pathlib import Path

from ddflow.config import Config

TESTS = Path(__file__).resolve().parent
LIMIT = Config().quality.max_file_bytes  # the r-small-files ratchet's limit
GROUPS = {"test_orchestrator_monitor": 64, "test_stop_protocol": 52}


def _modules(stem: str) -> list[Path]:
    return sorted([TESTS / f"{stem}.py", *TESTS.glob(f"{stem}_*.py")])


def test_every_split_module_is_under_the_file_size_limit():
    for stem in GROUPS:
        for path in _modules(stem):
            assert path.stat().st_size <= LIMIT, f"{path.name} is {path.stat().st_size} bytes"


def test_the_split_kept_every_test_function():
    for stem, count in GROUPS.items():
        defined = sum(
            line.startswith("def test_")
            for path in _modules(stem)
            for line in path.read_text().splitlines()
        )
        assert defined >= count, f"{stem}: {defined} tests, {count} before the split"
