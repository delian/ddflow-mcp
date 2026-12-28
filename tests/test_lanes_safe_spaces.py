"""Lane-safe text keeps words separated at internal cleaning boundaries."""

from __future__ import annotations

from ddflow.services.lanes.safe import CHUNK, safe


def test_safe_preserves_a_space_at_a_chunk_boundary():
    """B-lanes-safe-joins-words-at-80: clean must not strip each chunk's edges."""
    text = f"{'a' * CHUNK} b"

    assert safe(text) == text
