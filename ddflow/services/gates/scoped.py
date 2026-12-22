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

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from ...adapters import scopecontrol as _sc
from .. import cmdrunner
from ..ci import suite_scope as SS
from .evidence import digest
from .suite_shape import _is_trivial, _runs_nested_ci


class ScopeRefused(RuntimeError):
    """`[ci].suite_scope = required` and no scope can be made: the gate is not run uncontained.
    The gate runner reports it as it does a busy suite: unavailable, with this reason."""

    waited_s = 0.0  # read where `SuiteBusy` is: no wait happened


def applies(gdef: Any, cfg: Any) -> bool:
    """Whether this gate's command takes a scope: its id is in `[ci].suite_scope_gates`, unless
    its command is a no-op or itself a `ddflow ci run` (which makes its own scopes)."""
    command = gdef.command
    if _runs_nested_ci(command) or _is_trivial(command):
        return False
    return gdef.id in cfg.ci.suite_scope_gates


def owner_of(gdef: Any, cwd: Path) -> str:
    """The scope owner label of a gate run: its id and a 64-bit digest (the evidence `digest`) of the cwd as given (the
    gate runner hands over the absolute checkout path). Nothing touches the filesystem and
    `ascii()` escapes any character, a lone surrogate included, and doubles a backslash, so this
    never raises. It is a label: the unit name itself is unique per run, so a digest collision
    cannot stop another run."""
    return f"{gdef.id}-{digest(ascii(str(cwd)))}"


@contextmanager
def contained(
    cfg: Any, gdef: Any, cwd: Path, control: _sc.ScopeControl | None = None
) -> Iterator[str]:
    """The unit name for this gate run ("" = the process-group watcher, also for a gate that
    takes no scope), its scope stopped after.
    Raises `ScopeRefused` where `required` cannot be met."""
    if not applies(gdef, cfg):
        yield ""
        return
    plan = SS.plan(
        cfg,
        owner=owner_of(gdef, cwd),
    )
    if plan.refusal:
        raise ScopeRefused(plan.refusal)
    unit = plan.next_unit()
    try:
        yield unit
    finally:
        plan.release(unit, control)  # None = the default adapter, as the ci runner does


def run_contained(cfg: Any, gdef: Any, cwd: Path, command: str, **kw: Any) -> Any:
    """Run the gate's command in its scope (when it takes one); the scope is stopped after."""
    with contained(cfg, gdef, cwd) as unit:
        return cmdrunner.CommandRunner().run(
            cmdrunner.Declared(command, f"gates.toml [gate.{gdef.id}]"),
            cwd=cwd,
            suite_scope=unit,
            **kw,
        )
