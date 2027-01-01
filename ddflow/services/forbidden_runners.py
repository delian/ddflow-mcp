"""A command handed to one of ddflow's own runners, judged as the shell hook judges it (B61cda7a74a).

The shell hook cannot see commands handed to `job run`, `ci run`, `bisect`, `perf run`, `lanes pty`
or MCP; each asks `refused` before starting, so an allow rule for `ddflow` allows no inner command.

The operator's shell is not judged. `DDFLOW_HOOKS_ALLOW`, written by the agent before this process,
lifts nothing here; the operator runs the command instead.

Ports and adapters: a service; the judgement is `forbidden.check`'s, the environment is read through
the `Env` port, and no new port is introduced.
"""

from __future__ import annotations

from pathlib import Path

from ..adapters.env import DEFAULT as ENV
from ..config import Config
from ..infra.log import EventLog
from . import forbidden as FB
from . import refusals as RF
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
    guard against a bare `pytest` does not apply. An unavailable refusal record is named."""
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
    with Attempt() as kept:  # an unrecorded refusal is still a refusal
        if log is not None:
            FB.record(log, cfg, found, "", SOURCE)
    return (
        RF.RUNNER_RECORDED + found.message()
        if log is not None and kept.error is None
        else "Guard record unavailable: " + found.message()
    )
