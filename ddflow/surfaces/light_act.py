"""Runs one light command (`light_run`), with what a reader relies on loaded.

What the rest of the api would add is registered when a module is imported. For a reader that is the
declared record kinds: without them `search` leaves their records out and does not say so.
`tests/test_light_start_guards.py` compares every registry of a light process with a whole one.

A light command never acts. What needs the whole api (`light_start.full`: a write to the event log, a
handler of another command, a name `ddflow.api` has not loaded) ends it before it has done anything,
and the command line starts over with everything loaded. What it has said by then, a warning, is held
back and dropped: the second run says it.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, TextIO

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


class _Held:
    """A stream whose words wait in ``said``, in order with the other stream's; every other attribute
    is the real one's."""

    def __init__(self, inner: TextIO, said: list[tuple[TextIO, str]]) -> None:
        self.inner, self.said = inner, said

    def write(self, text: str) -> int:
        self.said.append((self.inner, text))
        return len(text)

    def flush(self) -> None:
        """Nothing is on its way yet."""

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)


@contextmanager
def _held_back() -> Iterator[None]:
    """What is printed in the block comes out when it ends, unless `NeedsAll` ended it."""
    said: list[tuple[TextIO, str]] = []
    real = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = (_Held(stream, said) for stream in real)
    try:
        yield
    except light_start.NeedsAll:
        said.clear()
        raise
    finally:
        sys.stdout, sys.stderr = real
        for stream, text in said:
            stream.write(text)


def _answer(args: argparse.Namespace, typed: list[str], parser: argparse.ArgumentParser) -> int:
    with _held_back():
        return answer(parser, args, typed, _act, Notices())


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
        return run_quietly(lambda _: _answer(args, typed, parser), typed)
