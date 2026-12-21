"""Shipped stand-in for the `Previewer` port (`ddflow.services.pins_evidence`): a scripted
`Preview`, no scratch copy and no recipe run. The same conformance cases run against it and the
default `ScratchPreviewer` (tests/test_pins_request_evidence.py)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ...config import Config
from ...services.pins_evidence import FileDiff, Preview


class FakePreviewer:
    def __init__(self, diffs: tuple[FileDiff, ...] | list[FileDiff] = (), unavailable: str = ""):
        self.calls: list[str] = []
        self.result = Preview(tuple(diffs), unavailable)

    def preview(
        self,
        repo: Path,
        cfg: Config,
        *,
        only: str,
        recipes: list[Any] | None = None,
        tick: Any = None,
    ) -> Preview:
        self.calls.append(only)
        return self.result
