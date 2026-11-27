"""The `LifecycleAbandon` port: guarded abandonment and its deferred disposal.

One operation is deliberately two calls: `abandon` validates/settles inside the caller's
optimistic append transaction, while `dispose` runs its cleanup afterward. The default
module delegates to the existing lifecycle command in `ddflow.api.lifecycle.complete`.
It never imports that surface into recovery's service layer.
"""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from .ports import port


@port
@runtime_checkable
class LifecycleAbandon(Protocol):
    """Boundary between recovery service and lifecycle operation.

    Its single default adapter is the same module, `ddflow.adapters.lifecycle_abandon`.
    """

    def abandon(
        self,
        repo: Path,
        item: str,
        *,
        reason: str,
        agent: str = "",
        verified_state: Any | None = None,
    ) -> Any:
        """Settle an abandon through the existing lifecycle command."""
        ...

    def dispose(self, outcome: Any, verified_state: Any | None) -> Any:
        """Run the mandatory deferred cleanup after the append transaction has ended."""
        ...


def abandon(
    repo: Path,
    item: str,
    *,
    reason: str,
    agent: str = "",
    verified_state: Any | None = None,
) -> Any:
    """Delegate to the existing lifecycle command without changing its outcome shape."""
    client = importlib.import_module("ddflow.api.lifecycle.complete")
    return client.abandon(repo, item, reason=reason, agent=agent, verified_state=verified_state)


def dispose(outcome: Any, verified_state: Any | None) -> Any:
    """Invoke the guarded continuation created by that same `abandon` invocation.

    Ordinary abandonment withoutOrdinary abandonment without a supplied validated state has already run its disposal.
    A successful verified abandonment must supply the documented callback. Its absence is
    an interoperability failure, never permission to report completed cleanup.
    """
    if outcome.exit != 0 or verified_state is None:
        return outcome
    finish = getattr(verified_state, "_deferred_disposal", None)
    if not callable(finish):
        raise RuntimeError(
            "abandon settled without a disposal continuation; inspect before repeating"
        )
    finish()
    return outcome
