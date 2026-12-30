"""Which command lines run in a light start, without the whole of `ddflow.api` (B31990d1aa8).

`list`, `search` and `session list` only read, and the parser has loaded their own code. They run in
`light_act`. Every other command line, and one of these that needs more than that, goes on to
`cli.main` after `light_start.full()`.
"""

from __future__ import annotations

import argparse
from importlib import import_module
from typing import TYPE_CHECKING

from ..core import light_start
from .cli_parser import _needs_everything, _repo, parse
from .registry import parsed_path, used_aliases

if TYPE_CHECKING:  # what the test selector and a type checker read
    from . import light_act  # noqa: F401

#: Command paths as `registry.parsed_path` gives them.
LIGHT = frozenset({("list",), ("search",), ("session", "list")})


def run(typed: list[str], parser: argparse.ArgumentParser) -> int | None:
    """The exit code of a light command; None when the command line is to run as every other."""
    args = parse(parser, typed, typed)
    if (
        parsed_path(args) not in LIGHT
        or used_aliases(parser, args, typed)  # said once, by the run that answers
        or _needs_everything(args, _repo(args))
    ):
        return None
    try:
        return import_module("ddflow.surfaces.light_act").answered(args, typed, parser)
    except light_start.NeedsAll:
        return None
