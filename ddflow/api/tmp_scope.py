"""The temp scope of a command or a tool call (TMP-root, D-project-local-tmp-2026-11-23).

A command runs with the lane's project-local temp folder as the temporary directory: `fsio`, the
scratch trees of ci and gates and every child it starts follow (`services.tmproot.active`). Nothing
is made until a temporary path is asked for, an unadopted project (no `.ddflow/`) is left alone and a
project that cannot load runs the call as before. It never raises.
"""

from __future__ import annotations

import contextlib
import sys
from pathlib import Path

from ..adapters.env import DEFAULT as ENV
from ..config import Config
from ..services import tmproot as TR

#: The lane folder name of a caller that has no identity yet.
DEFAULT_LANE = "ddflow"
#: What a config, an identity or a folder that cannot be read raises: the call then runs as before.
_SOFT = (OSError, ValueError, LookupError, TypeError, AttributeError, RuntimeError)


@contextlib.contextmanager
def _active(repo: Path, cfg: Config, lane: str):
    """`TR.active`, except that a temp folder that cannot be made is SAID (one line on stderr) and the
    command runs without the scope: a read-only project must still answer."""
    stack = contextlib.ExitStack()
    try:
        stack.enter_context(TR.active(Path(repo), cfg, lane or DEFAULT_LANE))
    except (TR.TmpError, OSError) as e:
        sys.stderr.write(f"ddflow: {e}; running without the project temp folder\n")
        stack = contextlib.ExitStack()
    with stack:
        yield


def _scope(repo: Path, cfg: Config, lane: str):
    try:
        if not (Path(repo) / ".ddflow").is_dir() or TR.is_system(repo, cfg):
            return contextlib.nullcontext()
        return _active(repo, cfg, lane)
    except _SOFT:
        return contextlib.nullcontext()


def scope_of(ctx):
    """The scope for a CLI context (its repo, config and log), or nothing without one."""
    try:
        try:
            # A caller whose name would cost a log load it may never need has none yet.
            lane = "" if getattr(ctx, "unnamed", False) else str(ctx.log.agent_id)
        except _SOFT:  # the identity derives lazily and may fail: the lane is then unnamed
            lane = ""
        return _scope(ctx.repo, ctx.cfg, lane)
    except AttributeError:
        return contextlib.nullcontext()


def scope_for(repo: Path, agent: str = ""):
    """The scope for a caller that holds no config yet (the MCP server): ``agent`` names the lane."""
    try:
        cfg = Config.load(repo)
    except _SOFT:  # a project that cannot load runs the call as before
        return contextlib.nullcontext()
    return _scope(repo, cfg, agent or ENV.get("DDFLOW_AGENT", "") or "")
