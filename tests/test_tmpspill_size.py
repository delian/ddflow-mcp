"""Spill directory sizing regression tests."""

import os
from pathlib import Path

from ddflow.services import tmpspill as TS


def test_a_subdirectory_enumeration_error_keeps_the_remaining_spill_size(tmp_path, monkeypatch):
    """Regression for B9a8a4d11dc: one vanished subtree must not zero its siblings."""
    d = tmp_path / "x-tool-output-dir"
    vanished = d / "vanished"
    vanished.mkdir(parents=True)
    (d / "keep").write_bytes(b"k" * 10)
    (vanished / "lost").write_bytes(b"g" * 3)
    real_scandir = os.scandir

    def scandir(path=".", *args, **kwargs):
        if isinstance(path, int):
            return real_scandir(path, *args, **kwargs)
        if Path(path) == vanished:
            raise FileNotFoundError(str(path))
        return real_scandir(path, *args, **kwargs)

    monkeypatch.setattr(os, "scandir", scandir)
    assert TS._size(d) == 10
