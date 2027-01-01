"""B-keep-local-last-write-other-filesystem: a limit the operator accepted (Q097a50cae8), so the guide says it."""

from __future__ import annotations

from pathlib import Path

GUIDE = Path(__file__).resolve().parents[1] / "docs/guide/parallelism.md"


def test_the_guide_names_the_write_that_sync_keep_local_can_lose():
    said = " ".join(GUIDE.read_text("utf-8").split())
    at = said.index("A rename needs one filesystem.")
    near = said[at : at + 1200]
    assert "`ddflow sync --keep-local`" in near and "another filesystem" in near
    assert "can lose what another program writes" in near
    assert "default" in near and "loses nothing" in near
