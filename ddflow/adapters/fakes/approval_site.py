"""A deterministic `ApprovalSite`; no ambient environment or filesystem is consulted."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import fake

if TYPE_CHECKING:
    from ..approval_site import Config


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
        """Never inspect ambient state; an explicit result wins over the merged config."""
        if self.result is not None:
            return self.result
        return cfg.approvals.forbid_chat_for_t3
