"""Whether this process is still only reading its command line (B31990d1aa8).

`ddflow --help`, `<command> --help`, a usage error and `help` end without running a command that acts,
and importing the whole of `ddflow.api` for them is two thirds of what they cost. So the console
script's entry point (`surfaces/startup.py`) begins LIGHT: `ddflow.api` then imports none of its
modules by itself. `full()` ends that and loads them all, in the order they have always loaded in.

A command that acts never runs light. Modules of the api and below register guards when they are
imported (the append hook that refreshes the lease snapshot, the approval verifiers, the safeguard
kind, the schedule stages), and a guard that was never imported reports nothing. `surfaces.commands`
therefore calls `full()` before it runs any handler. Only the entry point begins light: a process that
imports `ddflow.api` any other way (the MCP server, a script, a test) gets all of it, as before.

Standard library only: it is imported before anything else.
"""

from __future__ import annotations

import importlib
import sys

#: True from `begin` until `full`. Read by `ddflow/api/__init__.py`.
light = False


def begin() -> None:
    """From here on `ddflow.api` imports none of its modules by itself. No effect in a process that
    has it already."""
    global light  # noqa: PLW0603
    light = "ddflow.api" not in sys.modules


def full() -> None:
    """End a light start: load the whole of `ddflow.api`. Does nothing in any other process."""
    global light  # noqa: PLW0603
    if not light:
        return
    light = False
    if api := sys.modules.get("ddflow.api"):
        importlib.reload(api)  # runs its `__init__` again, now with every import
