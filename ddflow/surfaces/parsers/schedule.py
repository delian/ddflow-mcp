"""`ddflow` subcommand: schedule (alias jobs). The parser itself lives with its handlers in
`surfaces/commands/schedule.py`; this module is the one line that mounts it, in the place
`ddflow --help` lists it.

Registered by `cli.build_parser`."""

from __future__ import annotations

import argparse

from ..commands.schedule import add_schedule_parser


def register(s: argparse._SubParsersAction) -> None:
    """Add `schedule` (and its alias `jobs`) to `s`, the root `ddflow` subparsers."""
    add_schedule_parser(s)
