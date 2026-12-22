"""The `ScopeControl` port: stop one transient systemd USER scope ddflow started (PC-scope-teardown).

A suite or job scope is a cgroup: stopping it ends every member, including a child that left the
process group (`setsid`). Only a unit NAME ddflow itself made is ever stopped: the name must start
with a ddflow prefix and hold only unit-name characters, so a caller can never point this at
someone else's service, and a name with a shell metacharacter never reaches `systemctl`. Which unit
to stop is the caller's decision (the plan that handed the name to a stage); this port only does it.
"""

from __future__ import annotations

import re
from typing import Protocol, runtime_checkable

from . import proc as _proc
from .ports import port

#: The prefixes of the scopes ddflow makes (`ddflow-ci-` suites, `ddflow-job-` detached jobs).
PREFIXES = ("ddflow-ci-", "ddflow-job-")
_NAME = re.compile(r"[A-Za-z0-9_.-]+")


def ours(unit: str) -> bool:
    """Whether ``unit`` is a ddflow-made scope name: a known prefix, only unit-name characters."""
    return (
        isinstance(unit, str)
        and unit.startswith(PREFIXES)
        and _NAME.fullmatch(unit) is not None
        and ".." not in unit
    )


@port
@runtime_checkable
class ScopeControl(Protocol):
    """Stop a transient user scope by name. Home: `ddflow.adapters.scopecontrol`
    (`SystemScopeControl`); fake `FakeScopeControl`. Single adapter; a second is a bug."""

    def stop(self, unit: str) -> bool:
        """Stop scope ``unit`` (its every process). True when the manager accepted the stop;
        False for a name that is not a ddflow scope, a scope already gone, or a host with no user
        manager. Never raises."""


class SystemScopeControl:
    """The default adapter: `systemctl --user stop <unit>.scope`. Stateless."""

    def stop(self, unit: str) -> bool:
        if not ours(unit):
            return False
        try:
            got = _proc.capture(
                ["systemctl", "--user", "stop", f"{unit}.scope"],
                timeout=_proc.TIMEOUTS["probe"],
            )
        except (OSError, _proc.SubprocessError):
            return False
        return bool(got.ran and got.returncode == 0)


#: The one stateless instance callers default to; a test passes `FakeScopeControl` instead.
DEFAULT = SystemScopeControl()
