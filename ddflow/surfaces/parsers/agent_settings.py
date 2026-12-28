"""`ddflow agent-settings`, generated from `surfaces/declared/agent_settings.py`."""

from __future__ import annotations

import argparse

from .. import cliexec
from ..declared import agent_settings as declared
from ..registry import add_commands


def register(s: argparse._SubParsersAction) -> None:
    """Add `agent-settings` to `s`, the root `ddflow` subparsers."""
    add_commands(s, declared.COMMANDS, executor=cliexec.handler)
