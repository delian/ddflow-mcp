"""A deterministic `ApprovalSite`; no ambient environment or filesystem is consulted."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import fake

if TYPE_CHECKING:
    from ...config import Config


@fake
class FakeApprovalSite:
    """Copy the merged config knob, or override it with an explicit test result."""

    def __init__(self, result: bool | None = None) -> None:
        self.result = result

    def forbidden(
        self,
        cfg: Config,
        layers: Iterable[Path],
        load: Callable[[Path], dict[str, Any]],
    ) -> bool:
        """Honor explicit outcomes, plus caller-provided layers in their absence."""
        if self.result is not None:
            return self.result
        try:
            for path in layers:
                if load(path).get("approvals", {}).get("forbid_chat_for_t3") is True:
                    return True
        except (OSError, RuntimeError, ValueError):
            return True
        return cfg.approvals.forbid_chat_for_t3
