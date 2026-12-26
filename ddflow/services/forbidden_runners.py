"""A command handed to one of ddflow's own runners, judged as the shell hook judges it (B61cda7a74a).

The pre-tool hook reads what an agent types into its shell. `ddflow job run T -- CMD`, `ci run
--command`, `bisect --cmd`, `perf run --cmd` and `lanes pty --cmd` run a command it does not read,
and an MCP call passes no shell hook at all, so an allow rule for `ddflow` allowed any command.
Each of these asks `refused` before it starts anything.

The operator's own shell is not judged, as it is not by the hook. The session switch
`DDFLOW_HOOKS_ALLOW` lifts nothing here: written before the command, it is this process's
environment, and an agent would lift the guard for itself. The operator runs the command instead.

Ports and adapters: a service; the judgement is `forbidden.check`'s, the environment is read through
the `Env` port, and no new port is introduced.
"""

from __future__ import annotations

from pathlib import Path

from ..adapters.env import DEFAULT as ENV
from ..config import Config
from ..infra.log import EventLog
from . import forbidden as FB
from .guard_runs import Attempt
from .identity import agent_marker

#: What the refusal's record calls the place it was made.
SOURCE = "runner"


def refused(
    command: str,
    cfg: Config,
    *,
    agent: str,
    cwd: str | Path,
    log: EventLog | None = None,
    runs_suites: bool = False,
) -> str:
    """Why ``agent`` may not have ``command`` run in ``cwd``, or "". ``runs_suites``: this runner
    may run the whole test suite (it holds a suite slot, or measures or orders tests), so the
    guard against a bare `pytest` does not apply. A refusal goes to ``log`` when there is one."""
    if not command.strip() or not agent_marker(agent):
        return ""
    env = {k: v for k, v in ENV.snapshot().items() if k != FB.ENV_ALLOW}
    if runs_suites:
        env[FB.ENV_ALLOW] = "pytest"
    found = None
    with Attempt() as looked:
        found = FB.check(command, cfg, cwd=cwd, env=env)
    if looked.error is not None:
        return (
            "ddflow refused to run this: whether the command is forbidden could not be checked "
            f"({type(looked.error).__name__}: {looked.error}). Try again; if it fails again, "
            "report it to the operator."
        )
    if found is None:
        return ""
    if log is not None:
        with Attempt():  # an unrecorded refusal is still a refusal
            FB.record(log, cfg, found, "", SOURCE)
    return found.message()
