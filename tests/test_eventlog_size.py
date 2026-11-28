"""The event log's modules stay under the file-size ratchet (B38f8caba1b)."""

from __future__ import annotations

from pathlib import Path

from ddflow.config import Config

ROOT = Path(__file__).resolve().parents[1]
#: The ratchet limit of tests/test_file_size_ratchet.py, read from the same place.
LIMIT = Config().quality.max_file_bytes


def test_the_event_log_modules_stay_under_the_unchanged_file_size_limit():
    found = sorted((ROOT / "ddflow" / "infra" / "log").glob("_eventlog*.py"))
    assert found, "the event log module moved: point this test at it"
    over = {p.name: p.stat().st_size for p in found if p.stat().st_size > LIMIT}
    assert not over, f"over {LIMIT} bytes, split by responsibility: {over}"
