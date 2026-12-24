"""`FakeConfinement`: confines nothing; it records what it was asked and answers as told."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from ..confine import Confinement
from . import fake


@fake
class FakeConfinement(Confinement):
    def __init__(self, reason: str = "") -> None:
        self.reason = reason
        self.asked: list[Path] = []

    def wrap(self, policy_file: Path, argv: Sequence[str]) -> tuple[str, ...]:
        return ("fake-confine", str(policy_file), "--", *argv)

    def problem(self, policy_file: Path) -> str:
        self.asked.append(Path(policy_file))
        return self.reason
