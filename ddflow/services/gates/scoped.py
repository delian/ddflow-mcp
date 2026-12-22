"""A command gate that runs a suite takes a containment scope, like `ddflow ci run`
(Bgate-suite-no-scope).

Only `ci run` contained its suite in a transient systemd scope; the unit_tests gate and the
probes that measure whether a failure is the base's (gate runs of the same suite on a scratch
checkout) left whatever escaped the process group (`setsid`, a forkserver worker) alive. They use
the plan `[ci].suite_scope` already defines (`auto`, `required`, `off`) and the scope is stopped
when the run ends, through the `ScopeControl` port. A gate that is `ddflow ci run` itself is not
wrapped twice: it makes its own scopes.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ...adapters import scopecontrol as _sc
from ..ci import suite_scope as SS
from .suite_shape import _runs_nested_ci

#: The gates whose command runs a project's tests; the others (a linter, a reviewer) run as before.
SCOPED_GATES = ("unit_tests", "ci", "regression_check")

#: The control the scope is stopped through; a test swaps in the fake.
CONTROL: _sc.ScopeControl = _sc.DEFAULT


class ScopeRefused(RuntimeError):
    """`[ci].suite_scope = required` and no scope can be made: the gate is not run uncontained."""


def applies(gdef: Any) -> bool:
    """Whether this gate's command takes a scope: a suite-running gate that is not itself a ci run."""
    return gdef.id in SCOPED_GATES and not _runs_nested_ci(gdef.command)


@contextmanager
def contained(cfg: Any, gdef: Any, cwd: Path) -> Iterator[str]:
    """The unit name for this gate run ("" = the process-group watcher), its scope stopped after.
    Raises `ScopeRefused` where `required` cannot be met."""
    plan = SS.plan(cfg, owner=f"{gdef.id}-{Path(cwd).name}")
    if plan.refusal:
        raise ScopeRefused(plan.refusal)
    unit = plan.next_unit()
    try:
        yield unit
    finally:
        plan.release(unit, CONTROL)
