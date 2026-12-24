"""The `Confinement` port: run a command so the operating system limits what it can write, read
and connect to (B-codex-lane-unconfined-writes).

The default adapter wraps the command in ``adapters/confine_exec.py`` (Linux Landlock plus seccomp,
described there). It never runs a command less confined than the policy asks: a host that cannot
apply a part of it is a reason from ``problem`` and a non-zero exit from the wrapped command.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from . import http as HTTP
from . import proc as P
from .ports import port

#: The durable ddflow tree the wrapper is imported from: the launcher's, never the confined one.
_TREE = str(Path(__file__).resolve().parents[2])
#: The wrapper's bootstrap (no braces: a launch template would read them as placeholders).
BOOT = (
    f"import runpy, sys; sys.path.insert(0, {_TREE!r}); "
    "runpy.run_module('ddflow.adapters.confine_exec', run_name='__main__', alter_sys=True)"
)
PROBE_TIMEOUT_S = 60.0


@dataclass(frozen=True)
class Policy:
    """What a confined command may do; the fields are those of ``confine_exec``'s JSON."""

    write: tuple[str, ...]  #: folders written in full
    canary: str  #: a path outside them that must be impossible to create
    write_except: tuple[tuple[str, tuple[str, ...]], ...] = ()  #: (folder, more read only names)
    deny: tuple[str, ...] = ()  #: paths that cannot be read
    deny_hidden: tuple[str, ...] = ()  #: folders whose hidden entries cannot be read
    allow: tuple[str, ...] = ()  #: paths readable although under a denied one
    ports: tuple[int, ...] = ()  #: the TCP ports that can be connected to

    def data(self) -> dict:
        return asdict(self)


@port
@runtime_checkable
class Confinement(Protocol):
    """The default adapter is ``LandlockConfinement`` in ``ddflow.adapters.confine``."""

    def wrap(self, policy_file: Path, argv: Sequence[str]) -> tuple[str, ...]:
        """The argv that runs ``argv`` under the policy written in ``policy_file``."""
        ...

    def problem(self, policy_file: Path) -> str:
        """Why the policy cannot be applied on this host, tried in a child process; "" when it
        can. A trial that does not finish is a reason, never a pass."""
        ...


class LandlockConfinement:
    """Linux Landlock and seccomp, applied by ``confine_exec.py`` in the process it starts."""

    def wrap(self, policy_file: Path, argv: Sequence[str]) -> tuple[str, ...]:
        return (sys.executable, "-I", "-c", BOOT, str(policy_file), "--", *argv)

    def problem(self, policy_file: Path) -> str:
        trial = self.wrap(policy_file, (sys.executable, "-I", "-S", "-c", "pass"))
        got = P.capture(list(trial), timeout=PROBE_TIMEOUT_S)
        if got.ran and got.returncode == 0:
            return ""
        said = (got.stderr or "").strip()[-500:]
        return said or f"the confinement trial did not run: {got.error or got.returncode}"


def url_port(url: str) -> int:
    """The port a model endpoint URL connects to (the scheme's own when it names none)."""
    return HTTP.endpoint_address(url)[1]


DEFAULT: Confinement = LandlockConfinement()
