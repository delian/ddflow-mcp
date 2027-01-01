"""`ddflow` subcommands: the loop: next, claim, heartbeat, release, wait, approve, gate, complete, abandon, remove, block, unblock, merge.

Registered by `cli.build_parser`, in the order `ddflow --help` lists them. Every command is
generated from its declaration (`surfaces/declared/lifecycle.py`)."""

from __future__ import annotations

import argparse

from .. import cliexec
from ..commands import cmd_approve, cmd_wait
from ..declared.lifecycle import COMMANDS
from ..registry import add_commands

#: The CLI function of each declared command.
HANDLERS = {("wait",): cmd_wait, ("approve",): cmd_approve}


def register(s: argparse._SubParsersAction) -> None:
    """Add the lifecycle subcommands to `s`, the root `ddflow` subparsers."""
    add_commands(
        s,
        # `brief` is registered with the session verbs (`parsers/jobs.py`), where `--help` lists it.
        [c for c in COMMANDS if c.path != ("brief",)],
        groups={"gate": "run / record / inspect a gate"},
        handlers=HANDLERS,
        executor=cliexec.handler,
    )
