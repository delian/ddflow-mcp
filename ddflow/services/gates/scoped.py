"""A command gate that runs a suite takes a containment scope, like `ddflow ci run`
(Bgate-suite-no-scope).

Only `ci run` contained its suite in a transient systemd scope; the unit_tests gate and the
probes that measure whether a failure is the base's (gate runs of the same suite on a scratch
checkout) left whatever escaped the process group (`setsid`, a forkserver worker) alive. They use
the plan `[ci].suite_scope` already defines (`auto`, `required`, `off`) and the scope is stopped
when the run ends, through the `ScopeControl` port. A gate that is `ddflow ci run` itself is not
wrapped twice: it makes its own scopes.

Ports and adapters: no new port. This service module reuses the `ScopeControl` port
(`adapters/scopecontrol.py`, fake in `adapters/fakes/scopecontrol.py`, doc
`docs/ddflow/adapters/scopecontrol.md`) and the scope plan of `services/ci/suite_scope.py`; it is
the service layer (`applies`: which command; `contained`: plan, teardown). The control is a
parameter (None = the default adapter), the same shape as `ci/runner_stages.contained`.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ...adapters import scopecontrol as _sc
from ..ci import suite_scope as SS
from .suite_shape import _is_trivial, _runs_nested_ci

#: The gates whose command runs a project's tests; the others (a linter, a reviewer) run as before.
SCOPED_GATES = ("unit_tests", "ci", "regression_check")


class ScopeRefused(RuntimeError):
    """`[ci].suite_scope = required` and no scope can be made: the gate is not run uncontained."""


def applies(gdef: Any) -> bool:
    """Whether this gate's command takes a scope: one of the suite gates (`SCOPED_GATES`), unless
    its command is a no-op or itself a `ddflow ci run` (which makes its own scopes).

    The set is the gate ids the product defines for running a project's tests, not a guess from
    the command's words: a project's own differently-named suite gate is a follow-up knob
    (PC-gate-scope-knob), and until then it runs as before."""
    command = gdef.command
    if _runs_nested_ci(command) or _is_trivial(command):
        return False
    return gdef.id in SCOPED_GATES


@contextmanager
def contained(
    cfg: Any, gdef: Any, cwd: Path, control: _sc.ScopeControl | None = None
) -> Iterator[str]:
    """The unit name for this gate run ("" = the process-group watcher), its scope stopped after.
    Raises `ScopeRefused` where `required` cannot be met."""
    plan = SS.plan(
        cfg,
        owner=f"{gdef.id}-{hashlib.sha256(str(Path(cwd).resolve()).encode('utf-8', 'surrogateescape')).hexdigest()[:8]}",
    )
    if plan.refusal:
        raise ScopeRefused(plan.refusal)
    unit = plan.next_unit()
    try:
        yield unit
    finally:
        plan.release(unit, control)  # None = the default adapter, as the ci runner does
