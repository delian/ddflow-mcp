"""The commands of an agent that ddflow refused: what one record of them is, and the ONE place that
keeps them (RP-closing-report-from-records).

`store` is that place. Where refusals are kept (the committed event log, or a file of this machine)
is the operator's to say, so nothing is wired yet and `store` answers `NotKept`: the closing report
then says that they were not recorded, never that there were none. To wire it, write a `Store`,
return it here, and call its `add` where a refusal is answered; no reader changes.

Ports and adapters: `Store` is a port of the services layer; its adapter comes with that answer."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol


@dataclass(frozen=True)
class Refusal:
    at: str  #: ISO time
    agent: str
    command: str  #: redacted by whoever adds it
    reason: str


class Store(Protocol):
    """Where refusals are kept. ``add`` is best effort: it never raises and never slows an answer
    down by more than one write. ``read`` gives them oldest first, None when none were ever kept
    here, which is not the same as an empty list."""

    def add(self, refusal: Refusal) -> None: ...

    def read(self) -> Sequence[Refusal] | None: ...


class NotKept(Store):
    """Nobody keeps them yet."""

    def add(self, refusal: Refusal) -> None:
        del refusal

    def read(self) -> Sequence[Refusal] | None:
        return None


def store(repo: Path, cfg: Any) -> Store:
    """The store of ``repo``: the one line to change when it is decided."""
    del repo, cfg
    return NotKept()
