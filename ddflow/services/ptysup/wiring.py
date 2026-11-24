"""The composition root of the pty supervisor: which adapters it runs on (RS-pty-ports).

`server`, `client`, `daemon` and `launch` are logic over ports (`Pty`, `Terminal`, `Detach`,
`Endpoint`, `Poller`); they take them as arguments and never name an adapter. This module is where
the defaults are chosen, so swapping a backend (a Windows pty, a TCP transport) is a change here, or
a caller passing its own port, and nothing else. The transport is looked up by name in the
`ENDPOINTS` registry (`DEFAULT_ENDPOINT`).
"""

from __future__ import annotations

from dataclasses import dataclass

from ...adapters.clock import DEFAULT as CLOCK
from ...adapters.clock import Clock
from ...adapters.duplex import ENDPOINTS, Endpoint
from ...adapters.poller import OsPoller, Poller
from ...adapters.pty import Detach, OsDetach, OsPty, OsTerminal, Pty, Terminal

#: The `ENDPOINTS` entry the supervisor and its clients use unless told otherwise.
DEFAULT_ENDPOINT = "unix"


def endpoint(name: str = DEFAULT_ENDPOINT) -> Endpoint:
    return ENDPOINTS[name]()


def pty() -> Pty:
    return OsPty()


def terminal(stdin: int = 0, stdout: int = 1) -> Terminal:
    return OsTerminal(stdin, stdout)


def detach() -> Detach:
    return OsDetach()


def poller() -> Poller:
    return OsPoller()


@dataclass(frozen=True)
class Ports:
    """Everything the daemon runs on: pass your own (a fake, another backend) to `daemon.serve`."""

    pty: Pty
    endpoint: Endpoint
    poller: Poller
    detach: Detach
    clock: Clock = CLOCK


def defaults() -> Ports:
    """The default adapters."""
    return Ports(pty(), endpoint(), poller(), detach())
