"""Whether this process is still only reading its command line (B31990d1aa8).

`ddflow --help`, `<command> --help`, a usage error and `help` end without running a command that acts,
and importing the whole of `ddflow.api` for them is two thirds of what they cost. So the console
script's entry point (`surfaces/startup.py`) begins LIGHT: `ddflow.api` then imports none of its
modules by itself. `full()` ends that and loads them all, in the order they have always loaded in.

A command that acts never runs light, and a few that only read do (`surfaces/light_run.py`). Modules of the api and below register guards when they are
imported (the append hook that refreshes the lease snapshot, the approval verifiers, the safeguard
kind, the schedule stages), and a guard that was never imported reports nothing. `surfaces.commands`
therefore calls `full()` before it runs any handler, and the event log before it writes. While a light
command reads, `full()` raises `NeedsAll` instead: the command has done nothing yet and starts over
with everything loaded. Only the entry point begins light: a process that
imports `ddflow.api` any other way (the MCP server, a script, a test) gets all of it, as before.

Standard library only: it is imported before anything else.
"""

from __future__ import annotations

import importlib
import sys
from collections.abc import Iterator
from contextlib import contextmanager

#: True from `begin` until `full`. Read by `ddflow/api/__init__.py`.
light = False
#: True while a light command runs (`reading`).
_reading = False


class NeedsAll(BaseException):
    """A light command came to something that needs the whole api. No `Exception`: nothing on the way
    may take it for a failure and go on."""


@contextmanager
def reading() -> Iterator[None]:
    """A light command runs in this block: `full()` ends it."""
    global _reading  # noqa: PLW0603
    _reading = True
    try:
        yield
    finally:
        _reading = False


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
    if _reading:
        raise NeedsAll
    light = False
    if api := sys.modules.get("ddflow.api"):
        importlib.reload(api)  # runs its `__init__` again, now with every import
