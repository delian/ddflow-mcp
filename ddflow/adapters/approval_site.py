"""Ambient configuration input for harness-chat tier restrictions (the ApprovalSite port).

The service owns the decision and its structured descriptors; this adapter owns the real
process environment and layer-file reads. Tests/embedding hosts inject the same small port
instead of the service consulting ambient OS state itself.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from .ports import port

if TYPE_CHECKING:
    from ..config import Config

_TRUE = ("1", "true", "yes", "on")


@port
@runtime_checkable
class ApprovalSite(Protocol):
    """Layer/environment input for a T3 chat restriction.

    Default: ddflow.adapters.approval_site.SystemApprovalSite; shared deterministic tests use
    ddflow.adapters.fakes.approval_site.FakeApprovalSite.
    """

    def forbidden(
        self,
        cfg: Config,
        layers: Iterable[Path],
        load: Callable[[Path], dict[str, Any]],
    ) -> bool:
        """Any supplied layer or environment answer forbids chat-opted T3 approval."""


def _layer_forbids(data: Any) -> bool:
    """Only a boolean layer value is interpretable; malformed evidence forbids."""
    if not isinstance(data, dict):
        return True
    if "approvals" not in data:
        return False
    approvals = data["approvals"]
    if not isinstance(approvals, dict):
        return True
    value = approvals.get("forbid_chat_for_t3", False)
    return value if isinstance(value, bool) else True


def _dangling_layer_link(path: Path) -> bool:
    """Dangling leaf and ancestor links differ from absent optional files."""
    for candidate in (path, *path.parents):
        try:
            if candidate.is_symlink() and not candidate.exists():
                return True
        except (OSError, ValueError):
            return True
    return False


class SystemApprovalSite:
    """The real process environment and configuration files."""

    def forbidden(
        self,
        cfg: Config,
        layers: Iterable[Path],
        load: Callable[[Path], dict[str, Any]],
    ) -> bool:
        """A tightening in ANY layer wins, including a layer that cannot be read."""
        if cfg.approvals.forbid_chat_for_t3:
            return True
        if os.environ.get("DDFLOW_APPROVALS_FORBID_CHAT_FOR_T3", "").strip().lower() in _TRUE:
            return True
        for path in layers:
            flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
            try:
                with os.fdopen(os.open(path, flags), "rb", closefd=True) as opened:
                    if not stat.S_ISREG(os.fstat(opened.fileno()).st_mode):
                        continue  # non-regular files are skipped without a blocking read
                data = load(path)
            except FileNotFoundError:
                if _dangling_layer_link(path):
                    return True
                continue  # an ordinary absent optional layer
            except (OSError, ValueError):
                return True  # an unreadable layer may be the one that forbids
            if _layer_forbids(data):
                return True
        return False


DEFAULT = SystemApprovalSite()
