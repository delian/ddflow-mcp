"""The `Tmux` port: run one tmux command on a PRIVATE server socket (CP-backend-tmux).

Home of the `tmux` family. The port is `Tmux`, declared below; the fake is
`ddflow.adapters.fakes.tmux.FakeTmux`. One call, one shape: ``run(socket, args)`` answers a
`TmuxResult` (exit code, output, error text, and whether tmux could run at all). Every call
names a socket (`tmux -L <socket>`), so no call reaches a person's own tmux server, and a missing
binary is ``available=False``, never an exception and never a pass.

``scope`` is an argv prefix for the one command that may start the server (``new-session``): a
server started from a lane shell lives in the lane's cgroup and dies with it, so a site that
wants it to survive sets a scope command (R-restart-resilience-2026-11-21). The prefix is data,
not code of ours: ``[]`` (the default) runs tmux directly.
"""

from __future__ import annotations

import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from . import proc
from .ports import port

#: The commands that may start a server, and so take the scope prefix.
#: The exit code of a command that timed out (the shell convention), and of one that could not run.
TIMED_OUT, NOT_RUN = 124, 127
STARTERS = frozenset({"new-session", "start-server"})
#: What tmux says when the session (or its whole server) is not there: the one answer that means
#: "ended", as against a timeout or a failure to run, which prove nothing about the session.
GONE = ("can't find session", "no server running", "no sessions")
#: A connect failure that means "no server is listening" (a permission or path-length error does not).
NO_SERVER = ("no such file or directory", "connection refused")


@dataclass(frozen=True)
class TmuxResult:
    """How one tmux command ended. ``available`` is False when tmux could not run at all."""

    code: int
    out: str = ""
    err: str = ""
    available: bool = True

    @property
    def ok(self) -> bool:
        return self.available and self.code == 0

    @property
    def timed_out(self) -> bool:
        return self.available and self.code == TIMED_OUT

    @property
    def gone(self) -> bool:
        """tmux ran and said the session or server does not exist (not a timeout, not a failure)."""
        err = self.err.lower()
        if not (self.available and self.code == 1):
            return False
        if any(m in err for m in GONE):
            return True
        return "error connecting to" in err and any(m in err for m in NO_SERVER)


@port
@runtime_checkable
class Tmux(Protocol):
    """Run one tmux command on a private socket; the default adapter is `ddflow.adapters.tmux.TmuxCli`."""

    def run(self, socket: str, args: Sequence[str], *, timeout_s: float) -> TmuxResult: ...


class TmuxCli:
    """The default adapter: the ``tmux`` binary through `adapters.proc.capture`."""

    name = "tmux-cli"

    def __init__(self, binary: str = "tmux", scope: Sequence[str] = ()) -> None:
        self.binary = binary
        self.scope = tuple(scope)

    def run(self, socket: str, args: Sequence[str], *, timeout_s: float) -> TmuxResult:
        if not socket or not args:
            return TmuxResult(2, err="a socket name and a tmux command are required")
        if shutil.which(self.binary) is None:
            return TmuxResult(NOT_RUN, err=f"{self.binary!r} was not found", available=False)
        prefix = list(self.scope) if args[0] in STARTERS else []
        got = proc.capture([*prefix, self.binary, "-L", socket, *args], timeout=timeout_s)
        if got.timed_out:
            return TmuxResult(TIMED_OUT, err=f"tmux timed out after {timeout_s}s")
        if not got.ran:
            return TmuxResult(NOT_RUN, err=str(got.error), available=False)
        return TmuxResult(
            got.returncode if got.returncode is not None else 1, got.stdout, got.stderr
        )
