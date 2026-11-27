"""The shipped fake of the `LifecycleAbandon` port: in-memory, no API or filesystem."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from . import fake


@fake
class FakeLifecycleAbandon:
    """Scripted outcomes plus the same mandatory deferred-disposal semantics."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.disposed: set[str] = set()

    def abandon(
        self,
        repo: Path,
        item: str,
        *,
        reason: str,
        agent: str = "",
        verified_state: Any | None = None,
    ) -> Any:
        """Return a predictable refusal/success without inspecting the repository."""
        self.calls.append(("abandon", item, reason, agent, verified_state))
        if item == "__missing_item__":
            return SimpleNamespace(
                kind="item.abandoned",
                data={"id": item},
                exit=1,
                reason="missing fixture item",
            )
        outcome = SimpleNamespace(kind="item.abandoned", data={"id": item}, exit=0, reason="")
        if verified_state is not None:

            def finish() -> None:
                self.disposed.add(item)

            verified_state._deferred_disposal = finish
        return outcome

    def dispose(self, outcome: Any, verified_state: Any | None) -> Any:
        """Match the real port, including loud failure on an absent/bad continuation."""
        self.calls.append(("dispose", outcome, verified_state))
        if outcome.exit != 0 or verified_state is None:
            return outcome
        finish = getattr(verified_state, "_deferred_disposal", None)
        if not callable(finish):
            raise RuntimeError("disposal continuation is missing or is not callable")
        finish()
        return outcome
