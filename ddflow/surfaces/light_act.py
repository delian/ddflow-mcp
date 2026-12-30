"""Runs one light command (`light_run`), with what a reader relies on loaded.

What the rest of the api would add is registered when a module is imported. For a reader that is the
declared record kinds: without them `search` leaves their records out and does not say so.
`tests/test_light_start_guards.py` compares every registry of a light process with a whole one.

A light command never acts. What needs the whole api (`light_start.full`: a write to the event log, a
handler of another command, a name `ddflow.api` has not loaded) ends it before it has done anything,
and the command line starts over with everything loaded.
"""

from __future__ import annotations

import argparse

from ..api import records  # noqa: F401  (declares the packaged kinds)
from ..api.safeguards import install as declare_safeguard
from ..api.threads import cap_blas_threads
from ..api.tmp_scope import scope_of
from ..core import light_start
from . import oneshot
from .cli_parser import answer, approval_noted
from .cli_pipe import run_quietly
from .context import Ctx
from .registry import Notices, parsed_path


def _act(args: argparse.Namespace) -> int:
    """`cli._run` without what follows a write: the wave stamps and the controller registry."""
    oneshot.begin(parsed_path(args))
    ctx = Ctx(args)
    with scope_of(ctx):
        return int(args.fn(args, ctx))


def answered(args: argparse.Namespace, typed: list[str], parser: argparse.ArgumentParser) -> int:
    """The exit code of ``args``. Raises `light_start.NeedsAll` when it needs the whole api."""
    cap_blas_threads()
    declare_safeguard()
    with light_start.reading(), approval_noted(typed):
        return run_quietly(lambda _: answer(parser, args, typed, _act, Notices()), typed)
